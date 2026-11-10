
from datetime import datetime, timedelta
import json
import requests
import os
import sys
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
OUTPUT_FILE = BASE_DIR / "topdesk_incidentes.json"


def fetch_all_pages(url, params=None):
    results = []
    start = 0

    while True:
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
        if response.status_code == 200:
            return results
        if not page:
            raise ValueError(
                "A API retornou HTTP 206 sem resultados; "
                "a paginação não pode continuar."
            )
        start += len(page)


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
        "Data criação": (
            parse_datetime(creation_date).date().isoformat()
            if creation_date
            else None
        ),
        "Numero do incidente": incidente.get("number"),
        "Dia/hora da criação": creation_date,
        "Data de resposta": incidente.get("responseDate"),
        "Respondido": incidente.get("responded"),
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
    incidentes = []
    now = datetime.now().astimezone()
    cutoff = now - timedelta(days=93)
    created_after = cutoff.isoformat(timespec="milliseconds")

    for grupo in OPERATOR_GROUPS:
        query = (
            f"operatorGroup.name=='{grupo}' and "
            f"creationDate>='{created_after}'"
        )
        incidentes.extend(
            incidente
            for incidente in fetch_all_pages(INCIDENTS_URL, {"query": query})
            if incidente.get("creationDate")
            and parse_datetime(incidente["creationDate"]) >= cutoff
        )

    base_host = urlparse(BASE_URL).netloc
    for incidente in incidentes:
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

        incidente["actions"] = fetch_all_pages(action_url)

    incidentes_reduzidos = flatten_incidents(incidentes)

    with OUTPUT_FILE.open("w", encoding="utf-8") as arquivo:
        json.dump(incidentes_reduzidos, arquivo, ensure_ascii=False, indent=2)

    print(f"\nIncidentes encontrados: {len(incidentes)}")
    print(f"Ações exportadas: {len(incidentes_reduzidos)}")
    print(f"Arquivo salvo em: {OUTPUT_FILE}")

except requests.RequestException as erro:
    print("Erro ao consultar incidentes:", erro)
