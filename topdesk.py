
from datetime import date, datetime
import json
import requests
import os
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse
from dotenv import load_dotenv
from requests.auth import HTTPBasicAuth


BASE_URL = "https://autopass.topdesk.net"

BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
ENV_FILES = [BASE_DIR / ".env", BASE_DIR.parent / ".env"]

for env_file in ENV_FILES:
    if env_file.is_file():
        load_dotenv(env_file)
        break

USERNAME = os.getenv("TOPDESK_USERNAME")
APP_PASSWORD = os.getenv("TOPDESK_APP_PASSWORD")

if not USERNAME or not APP_PASSWORD:
    missing_variables = [
        name
        for name, value in (
            ("TOPDESK_USERNAME", USERNAME),
            ("TOPDESK_APP_PASSWORD", APP_PASSWORD),
        )
        if not value
    ]
    raise ValueError(
        f"Variável(is) ausente(s): {', '.join(missing_variables)}. "
        "Defina-as no ambiente ou em um arquivo .env localizado em: "
        + ", ".join(str(path) for path in ENV_FILES)
    )

INCIDENTS_URL = f"{BASE_URL}/tas/api/incidents"
OPERATOR_GROUPS = ("N0 Command Center", "N1 Command Center")
PAGE_SIZE = 1000
OUTPUT_DIR = (
    Path.home()
    / "OneDrive - Delfia S.A"
    / "Dashboards"
    / "Base de dados"
    / "Autopass"
)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_FILE = OUTPUT_DIR / "topdesk_incidentes.json"
CHECKPOINT_FILE = OUTPUT_DIR / "topdesk_checkpoint.json"
ACTIONS_START_DATE = date(2026, 11, 1)


def fetch_all_pages(url, params=None, progress_callback=None):
    results = []
    start = 0
    page_number = 0

    while True:
        page_number += 1
        page_params = {"start": start, "pageSize": PAGE_SIZE}
        if params:
            page_params.update(params)

        response = requests.get(
            url,
            params=page_params,
            auth=HTTPBasicAuth(USERNAME, APP_PASSWORD),
            headers={"Accept": "application/json"},
            timeout=30,
        )

        if response.status_code == 204:
            if progress_callback:
                progress_callback(len(results), page_number)
            return results

        if response.status_code not in (200, 206):
            if response.status_code == 401:
                message = "Falha na autenticação. Verifique as credenciais."
            elif response.status_code == 403:
                message = "Autenticado, mas sem permissão para consultar."
            else:
                message = response.text[:1000]
            raise requests.HTTPError(
                f"Erro HTTP {response.status_code}: {message}",
                response=response,
            )

        page = response.json()
        if not isinstance(page, list):
            raise ValueError("A API retornou um formato inesperado.")

        results.extend(page)
        if progress_callback:
            progress_callback(len(results), page_number)
        if response.status_code == 200:
            return results
        if not page:
            raise ValueError(
                "A API retornou HTTP 206 sem resultados; "
                "a paginação não pode continuar."
            )
        start += len(page)


def show_progress(label, current, total, started_at, detail=""):
    percent = current / total if total else 1
    width = 24
    completed = int(width * percent)
    bar = "#" * completed + "-" * (width - completed)
    elapsed = int(time.monotonic() - started_at)
    elapsed_text = f"{elapsed // 60:02}:{elapsed % 60:02}"
    remaining = (
        int(elapsed * (total - current) / current)
        if current and current < total
        else 0
    )
    remaining_text = f"{remaining // 60:02}:{remaining % 60:02}"
    message = (
        f"\r{label} [{bar}] {current}/{total} ({percent:.0%}) "
        f"| decorrido {elapsed_text} | restante ~{remaining_text} | {detail}"
    )
    sys.stdout.write(message.ljust(120))
    sys.stdout.flush()


def show_page_progress(label, count, page_number):
    sys.stdout.write(
        f"\r{label}: {count} registros recebidos (página {page_number})".ljust(120)
    )
    sys.stdout.flush()


def flatten_record(record, prefix="action"):
    flattened = {}

    for key, value in record.items():
        field_name = f"{prefix}_{key}" if prefix else key
        if isinstance(value, dict):
            flattened.update(flatten_record(value, field_name))
        elif isinstance(value, list):
            flattened[field_name] = json.dumps(value, ensure_ascii=False)
        else:
            flattened[field_name] = value

    return flattened


def parse_datetime(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def comparable_datetime(value):
    parsed = parse_datetime(value)
    if parsed is None:
        raise ValueError("Não foi possível interpretar um timestamp vazio.")
    return parsed.astimezone()


def incident_in_window(incidente, start, end):
    creation_date = incidente.get("creationDate")
    if not creation_date:
        raise ValueError(
            f"Incidente {incidente.get('number', incidente.get('id'))} "
            "não contém a data de criação."
        )
    created_at = comparable_datetime(creation_date)
    return start <= created_at <= end


def log_key(row):
    incident_number = row.get("Numero do incidente")
    if incident_number is None or not str(incident_number).strip():
        raise ValueError("Um registro não contém o número do incidente.")

    action_id = row.get("action_id")
    return (
        str(incident_number).strip(),
        str(action_id).strip() if action_id is not None else None,
    )


def load_existing_rows():
    if not OUTPUT_FILE.exists():
        return []

    with OUTPUT_FILE.open(encoding="utf-8") as arquivo:
        rows = json.load(arquivo)

    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(
            f"O arquivo existente {OUTPUT_FILE} não contém uma lista de registros."
        )

    unique_rows = []
    seen_keys = set()
    for row in rows:
        if not row.get("_time"):
            row["_time"] = row.get("Dia/hora da criação")
        if not row.get("_time"):
            raise ValueError(
                "Um registro existente não contém timestamp para preencher _time."
            )
        key = log_key(row)
        if key not in seen_keys:
            unique_rows.append(row)
            seen_keys.add(key)

    return unique_rows


def load_watermark(existing_rows, run_started_at):
    if CHECKPOINT_FILE.exists():
        with CHECKPOINT_FILE.open(encoding="utf-8") as arquivo:
            checkpoint = json.load(arquivo)
        last_successful_run = checkpoint.get("last_successful_run")
        if not last_successful_run:
            raise ValueError(
                f"O checkpoint {CHECKPOINT_FILE} não contém "
                "'last_successful_run'."
            )
        return comparable_datetime(last_successful_run)

    if existing_rows:
        return max(
            comparable_datetime(row["_time"])
            for row in existing_rows
        )

    return run_started_at


def write_json_atomic(path, value):
    temporary_file = path.with_suffix(".tmp")
    with temporary_file.open("w", encoding="utf-8") as arquivo:
        json.dump(value, arquivo, ensure_ascii=False, indent=2)
    temporary_file.replace(path)


def append_new_logs(existing_rows, new_rows):
    seen_keys = {log_key(row) for row in existing_rows}
    added_rows = 0

    for row in new_rows:
        row["_time"] = row.get("Dia/hora da criação")
        key = log_key(row)
        if key not in seen_keys:
            existing_rows.append(row)
            seen_keys.add(key)
            added_rows += 1

    return added_rows


def should_fetch_actions(incidente):
    creation_date = incidente.get("creationDate")
    if not creation_date:
        raise ValueError(
            f"Incidente {incidente.get('number', incidente.get('id'))} "
            "não contém a data de criação."
        )
    return parse_datetime(creation_date).date() >= ACTIONS_START_DATE


def incident_fields(incidente):
    creation_date = incidente.get("creationDate")
    resolution_date = incidente.get("completedDate") or incidente.get("closedDate")
    sla = incidente.get("sla") or {}
    sla_target_date = sla.get("targetDate") or incidente.get("targetDate")
    completed_in_sla = None

    if incidente.get("completed") and resolution_date and sla_target_date:
        completed_in_sla = (
            parse_datetime(resolution_date) <= parse_datetime(sla_target_date)
        )

    escalation_status = incidente.get("escalationStatus")
    if isinstance(escalation_status, bool):
        escalated = escalation_status
    elif isinstance(escalation_status, str):
        escalated = escalation_status.strip().lower() not in {
            "",
            "false",
            "no",
            "nao",
            "não",
            "none",
            "not escalated",
            "not_escalated",
        }
    else:
        escalated = bool(
            escalation_status
            or incidente.get("escalationOperator")
            or incidente.get("escalationReason")
        )

    return {
        "_time": creation_date,
        "Data criação": (
            parse_datetime(creation_date).date().isoformat()
            if creation_date
            else None
        ),
        "Numero do incidente": incidente.get("number"),
        "Dia/hora da criação": creation_date,
        "Data de resposta": incidente.get("responseDate"),
        "Respondido": incidente.get("responded"),
        "Grupo de operadores": (incidente.get("operatorGroup") or {}).get(
            "name"
        ),
        "Data de resolução": resolution_date,
        "Escalonado(a)": escalated,
        "Status": incidente.get("status"),
        "Data alvo do SLA": sla_target_date,
        "Concluído dentro do prazo (segundo o contrato de serviço)?": (
            completed_in_sla
        ),
        "Nivel de serviço SLA": sla.get("name"),
        "Categoria": (incidente.get("category") or {}).get("name"),
        "Subcategoria": (incidente.get("subcategory") or {}).get("name"),
        "Tipo de incidente": (incidente.get("callType") or {}).get("name"),
        "Breve descrição": incidente.get("briefDescription"),
        "Serviço": (incidente.get("object") or {}).get("name"),
        "Nome do solicitante": (incidente.get("caller") or {}).get(
            "dynamicName"
        ),
    }


def flatten_incidents(incidentes):
    rows = []
    for incidente in incidentes:
        base_fields = incident_fields(incidente)
        actions = incidente.get("actions")
        if not isinstance(actions, list):
            raise ValueError(
                f"As ações do incidente {incidente.get('number')} "
                "estão em formato inválido."
            )

        if actions:
            rows.extend(
                {**base_fields, **flatten_record(action)} for action in actions
            )
        else:
            rows.append(base_fields)

    fields = sorted({key for row in rows for key in row})
    for row in rows:
        for field in fields:
            row.setdefault(field, None)

    return rows


try:
    collection_started_at = time.monotonic()
    incidentes = []
    run_started_at = datetime.now().astimezone()
    registros_existentes = load_existing_rows()
    created_after = load_watermark(registros_existentes, run_started_at)
    if created_after > run_started_at:
        raise ValueError(
            "A última data salva está no futuro em relação à execução atual."
        )
    created_after_query = created_after.isoformat(timespec="milliseconds")
    run_started_query = run_started_at.isoformat(timespec="milliseconds")

    print(
        f"Coletando chamados criados entre {created_after_query} "
        f"e {run_started_query}..."
    )
    for grupo in OPERATOR_GROUPS:
        print(f"\nConsultando grupo: {grupo}")
        query = (
            f"operatorGroup.name=='{grupo}' and "
            f"creationDate>='{created_after_query}' and "
            f"creationDate<='{run_started_query}'"
        )
        chamados_grupo = fetch_all_pages(
            INCIDENTS_URL,
            {"query": query},
            progress_callback=lambda count, page: show_page_progress(
                f"Chamados {grupo}", count, page
            ),
        )
        print()
        chamados_grupo = [
            incidente
            for incidente in chamados_grupo
            if incident_in_window(incidente, created_after, run_started_at)
        ]
        incidentes.extend(chamados_grupo)
        print(f"Chamados válidos no grupo {grupo}: {len(chamados_grupo)}")

    base_host = urlparse(BASE_URL).netloc
    action_started_at = time.monotonic()
    total_actions = 0
    skipped_actions = 0
    print(f"\nConsultando ações de {len(incidentes)} chamados...")
    for index, incidente in enumerate(incidentes, start=1):
        if not should_fetch_actions(incidente):
            incidente["actions"] = []
            skipped_actions += 1
            show_progress(
                "Consultando ações",
                index,
                len(incidentes),
                action_started_at,
                f"Chamado {incidente.get('number')} | "
                "ações ignoradas (anterior a 01/11/2026)",
            )
            continue

        action_path = incidente.get("action")
        if not isinstance(action_path, str) or not action_path:
            raise ValueError(
                f"Incidente {incidente.get('number', incidente.get('id'))} "
                "não contém o caminho de actions."
            )

        action_url = urljoin(BASE_URL, action_path)
        parsed_action_url = urlparse(action_url)
        if (
            parsed_action_url.scheme != "https"
            or parsed_action_url.netloc != base_host
            or not parsed_action_url.path.startswith("/tas/api/incidents/id/")
            or not parsed_action_url.path.endswith("/actions")
        ):
            raise ValueError("A API retornou um caminho de actions inválido.")

        show_progress(
            "Consultando ações",
            index - 1,
            len(incidentes),
            action_started_at,
            f"Consultando chamado {incidente.get('number')}",
        )
        incidente["actions"] = fetch_all_pages(action_url)
        total_actions += len(incidente["actions"])
        show_progress(
            "Consultando ações",
            index,
            len(incidentes),
            action_started_at,
            f"Chamado {incidente.get('number')} | "
            f"{len(incidente['actions'])} ações",
        )
    print()

    incidentes_reduzidos = flatten_incidents(incidentes)
    linhas_adicionadas = append_new_logs(
        registros_existentes,
        incidentes_reduzidos,
    )
    write_json_atomic(OUTPUT_FILE, registros_existentes)
    write_json_atomic(
        CHECKPOINT_FILE,
        {"last_successful_run": run_started_at.isoformat()},
    )

    elapsed = int(time.monotonic() - collection_started_at)
    print("\nColeta concluída:")
    print(f"  Chamados: {len(incidentes)}")
    print(f"  Ações: {total_actions}")
    print(f"  Chamados anteriores a 01/11/2026 sem ações: {skipped_actions}")
    print(f"  Novas linhas adicionadas ao log: {linhas_adicionadas}")
    print(f"  Linhas acumuladas: {len(registros_existentes)}")
    print(
        "  Respondidos: "
        f"{sum(row.get('Respondido') is True for row in registros_existentes)}"
    )
    print(
        "  Não respondidos: "
        f"{sum(row.get('Respondido') is False for row in registros_existentes)}"
    )
    print(f"  Tempo total: {elapsed // 60:02}:{elapsed % 60:02}")
    print(f"  Arquivo salvo em: {OUTPUT_FILE}")
    print(f"  Checkpoint salvo em: {CHECKPOINT_FILE}")

except requests.RequestException as erro:
    print()
    print("Erro ao consultar incidentes:", erro)