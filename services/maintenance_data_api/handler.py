"""Maintenance data API - read-only AgentCore Gateway Lambda target (diagram step 10).

AgentCore Gateway invokes this Lambda with the tool *arguments* as the event and the tool
name in ``context.client_context.custom["bedrockAgentCoreToolName"]`` as
``<Target>___<tool>``. The input schema for each tool is registered on the Gateway target,
so the Gateway rejects malformed calls before they reach us; we validate again with
pydantic (defence in depth).

Systems of record live in PostgreSQL (in this reference: Azure Database for PostgreSQL
Flexible Server reached over a private link / site-to-site VPN). Controls:

* a dedicated **read-only** database role; the agent never holds DB credentials,
* credentials from Secrets Manager (rotated), cached for 5 minutes,
* parameterised SQL only, ``statement_timeout`` 5 s, hard row limits,
* tenant from deployment config (one data API per operator "cell"), never from the model.

Example call: ``MaintenanceData___list_open_defects({"aircraft_reg": "VT-EXA"})`` returns
open deferred defects with MEL reference and due date.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities import parameters
from pydantic import BaseModel, Field, ValidationError, field_validator

logger = Logger(service="maintenance-data-api")
tracer = Tracer(service="maintenance-data-api")
metrics = Metrics(namespace="FlightOpsCopilot", service="maintenance-data-api")

TENANT_ID = os.environ.get("TENANT_ID", "example-air")
DB_SECRET_ARN = os.environ.get("DB_SECRET_ARN", "")
MAX_ROWS = 50
REG_RE = re.compile(r"^[A-Z0-9]{1,2}-?[A-Z0-9]{2,5}$")


# --------------------------------------------------------------------------------------
# Tool input models
# --------------------------------------------------------------------------------------
class AircraftArgs(BaseModel):
    aircraft_reg: str = Field(min_length=3, max_length=10)

    @field_validator("aircraft_reg")
    @classmethod
    def _reg(cls, v: str) -> str:
        v = v.strip().upper()
        if not REG_RE.match(v):
            raise ValueError("invalid aircraft registration")
        return v


class MelArgs(BaseModel):
    fleet_type: str = Field(pattern=r"^[A-Z0-9]{3,5}$")
    item: str = Field(pattern=r"^\d{2}-\d{2}(-\d{2})?$", description="MEL item e.g. 21-51-01")


class ComponentArgs(BaseModel):
    part_number: str = Field(min_length=3, max_length=40)
    serial_number: str = Field(min_length=1, max_length=40)


# --------------------------------------------------------------------------------------
# SQL (parameterised, tenant-scoped)
# --------------------------------------------------------------------------------------
SQL: dict[str, str] = {
    "get_aircraft_status": """
        SELECT a.registration, a.fleet_type, a.msn, a.status, a.current_station,
               a.last_flight_at, a.total_flight_hours, a.total_cycles
          FROM aircraft a
         WHERE a.tenant_id = %(tenant)s AND a.registration = %(reg)s
    """,
    "list_open_defects": """
        SELECT d.defect_id, d.ata_chapter, d.description, d.mel_item, d.mel_category,
               d.raised_at, d.due_at, d.station
          FROM defect d
          JOIN aircraft a ON a.aircraft_id = d.aircraft_id
         WHERE a.tenant_id = %(tenant)s AND a.registration = %(reg)s AND d.status = 'OPEN'
         ORDER BY d.due_at NULLS LAST
         LIMIT %(limit)s
    """,
    "get_mel_item": """
        SELECT m.fleet_type, m.item, m.title, m.repair_category, m.installed, m.required,
               m.remarks, m.revision
          FROM mel_item m
         WHERE m.tenant_id = %(tenant)s AND m.fleet_type = %(fleet)s AND m.item = %(item)s
    """,
    "get_component_history": """
        SELECT c.part_number, c.serial_number, e.event_type, e.event_at, e.aircraft_reg,
               e.position, e.reason
          FROM component c
          JOIN component_event e ON e.component_id = c.component_id
         WHERE c.tenant_id = %(tenant)s AND c.part_number = %(pn)s AND c.serial_number = %(sn)s
         ORDER BY e.event_at DESC
         LIMIT %(limit)s
    """,
}


@lru_cache(maxsize=1)
def _pool():
    """Connection pool reused across warm invocations (min 0 so idle Lambdas hold nothing)."""
    from psycopg.conninfo import make_conninfo
    from psycopg_pool import ConnectionPool

    secret = parameters.get_secret(DB_SECRET_ARN, transform="json", max_age=300)
    conninfo = make_conninfo(
        host=secret["host"],
        port=secret.get("port", 5432),
        dbname=secret["dbname"],
        user=secret["username"],
        password=secret["password"],  # make_conninfo quotes special characters safely
        sslmode="verify-full",
        sslrootcert=os.environ.get("DB_CA_BUNDLE", "/opt/certs/db-ca.pem"),
        options="-c statement_timeout=5000 -c default_transaction_read_only=on",
        application_name="flightops-maintenance-data-api",
    )
    return ConnectionPool(conninfo, min_size=0, max_size=2, timeout=5, open=True)


def query(sql_name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    from psycopg.rows import dict_row

    with _pool().connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(SQL[sql_name], {"tenant": TENANT_ID, "limit": MAX_ROWS, **params})
        return list(cur.fetchall())


def _json_default(v: Any) -> Any:
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return str(v)


# --------------------------------------------------------------------------------------
# Tool dispatch
# --------------------------------------------------------------------------------------
def dispatch(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool == "get_aircraft_status":
        a = AircraftArgs.model_validate(args)
        rows = query(tool, {"reg": a.aircraft_reg})
        return {"aircraft": rows[0] if rows else None}
    if tool == "list_open_defects":
        a = AircraftArgs.model_validate(args)
        rows = query(tool, {"reg": a.aircraft_reg})
        return {"aircraft_reg": a.aircraft_reg, "open_defects": rows, "count": len(rows)}
    if tool == "get_mel_item":
        m = MelArgs.model_validate(args)
        rows = query(tool, {"fleet": m.fleet_type, "item": m.item})
        return {"mel_item": rows[0] if rows else None}
    if tool == "get_component_history":
        c = ComponentArgs.model_validate(args)
        rows = query(tool, {"pn": c.part_number, "sn": c.serial_number})
        return {"events": rows, "count": len(rows)}
    raise KeyError(tool)


def tool_name_from(context: Any) -> str:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    full = custom.get("bedrockAgentCoreToolName", "")
    return full.split("___", 1)[-1]


@logger.inject_lambda_context
@tracer.capture_lambda_handler
@metrics.log_metrics
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    tool = tool_name_from(context)
    logger.append_keys(tool=tool)
    try:
        result = dispatch(tool, event or {})
        metrics.add_metric(name="ToolSuccess", unit=MetricUnit.Count, value=1)
        # Round-trip through JSON so dates/decimals are serialisable for the Gateway.
        return json.loads(json.dumps(result, default=_json_default))
    except ValidationError as exc:
        return {"error": "invalid_arguments", "details": exc.errors(include_url=False, include_input=False)}
    except KeyError:
        return {"error": "unknown_tool", "tool": tool}
    except Exception:
        logger.exception("tool_failed")
        metrics.add_metric(name="ToolFailure", unit=MetricUnit.Count, value=1)
        return {"error": "temporarily_unavailable"}
