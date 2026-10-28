"""Ticketing API - write tool behind AgentCore Gateway (diagram steps 10-11).

Creates and updates maintenance work orders in the ITSM / MRO ticketing system (ServiceNow
Table API in this reference). It is only reachable *after* a human approved the call in the
graph and AgentCore Policy allowed it at the Gateway.

Production concerns handled here:

* **Idempotency** - Lambda, the Gateway and the agent can all retry. Powertools
  idempotency stores a hash of the arguments in DynamoDB for 1 hour, so a retried
  ``create_work_order`` returns the *same* work order instead of creating a duplicate
  (duplicate AOG work orders cause real confusion on the hangar floor).
* **OAuth2 client credentials** for ServiceNow, token cached until 60 s before expiry.
* **Bounded retries** on 429/5xx with exponential backoff; 4xx are returned to the agent.

Example: ``Ticketing___create_work_order({"aircraft_reg":"VT-EXA","title":"Brake #3 worn to
limit - replace per AMM 32-42-27","priority":"AOG","ata_chapter":"32"})``
-> ``{"work_order_id":"WO0104233","status":"OPEN","url":"https://.../wm_order.do?sys_id=..."}``
"""

from __future__ import annotations

import os
import time
from functools import lru_cache
from typing import Any, ClassVar, Literal

import httpx
from aws_lambda_powertools import Logger, Tracer
from aws_lambda_powertools.utilities import parameters
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)
from pydantic import BaseModel, Field, ValidationError

logger = Logger(service="ticketing-api")
tracer = Tracer(service="ticketing-api")

SN_SECRET_ARN = os.environ.get("SERVICENOW_SECRET_ARN", "")
SN_TABLE = os.environ.get("SERVICENOW_TABLE", "wm_order")
IDEMPOTENCY_TABLE = os.environ.get("IDEMPOTENCY_TABLE", "flightops-idempotency")


class CreateWorkOrder(BaseModel):
    aircraft_reg: str = Field(pattern=r"^[A-Z0-9]{1,2}-?[A-Z0-9]{2,5}$")
    title: str = Field(min_length=5, max_length=160)
    priority: Literal["AOG", "URGENT", "ROUTINE"] = "ROUTINE"
    ata_chapter: str | None = Field(default=None, pattern=r"^\d{2}$")
    description: str = Field(default="", max_length=4000)
    station: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


class AddNote(BaseModel):
    work_order_id: str = Field(pattern=r"^WO\d{5,10}$")
    note: str = Field(min_length=1, max_length=4000)


class ServiceNowClient:
    PRIORITY: ClassVar[dict[str, str]] = {"AOG": "1", "URGENT": "2", "ROUTINE": "4"}

    def __init__(
        self, base_url: str, client_id: str, client_secret: str, http: httpx.Client | None = None
    ) -> None:
        self._base = base_url.rstrip("/")
        self._cid, self._secret = client_id, client_secret
        self._http = http or httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0))
        self._token: tuple[str, float] | None = None

    def _bearer(self) -> str:
        if self._token and self._token[1] > time.time() + 60:
            return self._token[0]
        r = self._http.post(
            f"{self._base}/oauth_token.do",
            data={"grant_type": "client_credentials", "client_id": self._cid, "client_secret": self._secret},
        )
        r.raise_for_status()
        body = r.json()
        self._token = (body["access_token"], time.time() + int(body.get("expires_in", 1800)))
        return self._token[0]

    def _request(self, method: str, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(4):
            r = self._http.request(
                method,
                f"{self._base}{path}",
                json=json_body,
                headers={"Authorization": f"Bearer {self._bearer()}", "Accept": "application/json"},
            )
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(min(0.5 * 2**attempt, 4))
                continue
            r.raise_for_status()
            return r.json()["result"]
        raise RuntimeError("unreachable")

    def create_work_order(self, wo: CreateWorkOrder) -> dict[str, Any]:
        result = self._request(
            "POST",
            f"/api/now/table/{SN_TABLE}",
            {
                "short_description": f"{wo.aircraft_reg}: {wo.title}",
                "description": wo.description,
                "priority": self.PRIORITY[wo.priority],
                "u_aircraft_registration": wo.aircraft_reg,
                "u_ata_chapter": wo.ata_chapter,
                "location": wo.station,
                "u_source": "flightops-copilot",
            },
        )
        return {
            "work_order_id": result["number"],
            "status": "OPEN",
            "url": f"{self._base}/{SN_TABLE}.do?sys_id={result['sys_id']}",
        }

    def add_note(self, note: AddNote) -> dict[str, Any]:
        found = self._http.get(
            f"{self._base}/api/now/table/{SN_TABLE}",
            params={
                "sysparm_query": f"number={note.work_order_id}",
                "sysparm_fields": "sys_id",
                "sysparm_limit": 1,
            },
            headers={"Authorization": f"Bearer {self._bearer()}", "Accept": "application/json"},
        )
        found.raise_for_status()
        rows = found.json()["result"]
        if not rows:
            return {"error": "work_order_not_found"}
        self._request("PATCH", f"/api/now/table/{SN_TABLE}/{rows[0]['sys_id']}", {"work_notes": note.note})
        return {"work_order_id": note.work_order_id, "note_added": True}


@lru_cache(maxsize=1)
def _client() -> ServiceNowClient:
    s = parameters.get_secret(SN_SECRET_ARN, transform="json", max_age=300)
    return ServiceNowClient(s["base_url"], s["client_id"], s["client_secret"])


@lru_cache(maxsize=1)
def _idempotency() -> tuple[DynamoDBPersistenceLayer, IdempotencyConfig]:
    return (
        DynamoDBPersistenceLayer(table_name=IDEMPOTENCY_TABLE),
        IdempotencyConfig(expires_after_seconds=3600, raise_on_no_idempotency_key=True),
    )


def create_work_order(args: dict[str, Any], client: ServiceNowClient | None = None) -> dict[str, Any]:
    wo = CreateWorkOrder.model_validate(args)
    store, cfg = _idempotency()

    @idempotent_function(data_keyword_argument="payload", persistence_store=store, config=cfg)
    def _create(payload: dict[str, Any]) -> dict[str, Any]:
        return (client or _client()).create_work_order(wo)

    return _create(payload=wo.model_dump())


@logger.inject_lambda_context
@tracer.capture_lambda_handler
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    tool = custom.get("bedrockAgentCoreToolName", "").split("___", 1)[-1]
    _idempotency()[1].register_lambda_context(context)
    try:
        if tool == "create_work_order":
            return create_work_order(event)
        if tool == "add_work_order_note":
            return _client().add_note(AddNote.model_validate(event))
        return {"error": "unknown_tool", "tool": tool}
    except ValidationError as exc:
        return {"error": "invalid_arguments", "details": exc.errors(include_url=False, include_input=False)}
    except httpx.HTTPStatusError as exc:
        logger.warning("servicenow_rejected", extra={"status": exc.response.status_code})
        return {"error": "ticketing_rejected", "status": exc.response.status_code}
