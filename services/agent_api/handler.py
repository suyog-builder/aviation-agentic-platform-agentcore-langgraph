"""Agent API - WebSocket Lambda in front of AgentCore Runtime (diagram steps 2, 3, 12).

Routes:
  $connect     authorize (Lambda REQUEST authorizer below) and accept the sub-protocol
  ask          {"action":"ask","token":"<jwt>","session_id":"...","prompt":"..."}
  resume       {"action":"resume","token":"<jwt>","session_id":"...","approval_id":"apr_..."}
  $disconnect  nothing to clean up (stateless)

For each message it:
  1. re-verifies the JWT (tokens rotate during long sessions),
  2. enforces the per-user daily quota (DynamoDB),
  3. checks the session id belongs to this user,
  4. calls AgentCore Runtime over HTTPS *with the user's bearer token* (the runtime is
     configured for JWT inbound auth, so SigV4 SDK calls are not used),
  5. relays streamed events to the browser with ``post_to_connection``,
  6. on ``approval_required`` creates the approval record and starts the approval workflow.

Example exchange (a maintenance controller at BLR):
  -> {"action":"ask","prompt":"Raise an AOG WO for VT-EXA brake 3", ...}
  <- {"type":"status","label":"searching manuals and bulletins"}
  <- {"type":"approval_required","approval_id":"apr_9f2c...","actions":[{"summary":"Create work order ..."}]}
  ... duty manager approves in Teams ...
  <- {"type":"approval_decided","approval_id":"apr_9f2c...","approved":true}   (from the workflow)
  -> {"action":"resume","approval_id":"apr_9f2c...", ...}
  <- {"type":"answer_delta","text":"Work order WO-2026-104233 created ..."}
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from functools import lru_cache
from typing import Any
from urllib.parse import quote

import boto3
import httpx
from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from botocore.config import Config

from flightops_agent.approvals import ApprovalRecord, ApprovalRepository
from services.agent_api.quota import DailyQuota, QuotaExceeded
from services.common.auth import AuthError, verify_access_token

logger = Logger(service="agent-api")
tracer = Tracer(service="agent-api")
metrics = Metrics(namespace="FlightOpsCopilot", service="agent-api")

REGION = os.environ.get("AWS_REGION", "us-east-1")
RUNTIME_ARN = os.environ.get("AGENT_RUNTIME_ARN", "")
RUNTIME_QUALIFIER = os.environ.get("AGENT_RUNTIME_QUALIFIER", "DEFAULT")
APPROVAL_STATE_MACHINE_ARN = os.environ.get("APPROVAL_STATE_MACHINE_ARN", "")
DAILY_LIMIT = int(os.environ.get("DAILY_TURN_LIMIT", "300"))
MAX_PROMPT_CHARS = 8000


@lru_cache(maxsize=1)
def _quota() -> DailyQuota:
    return DailyQuota(os.environ["QUOTA_TABLE"], DAILY_LIMIT)


@lru_cache(maxsize=1)
def _approvals() -> ApprovalRepository:
    return ApprovalRepository(os.environ["APPROVALS_TABLE"], REGION)


@lru_cache(maxsize=1)
def _sfn():
    return boto3.client("stepfunctions", config=Config(retries={"mode": "standard", "max_attempts": 3}))


@lru_cache(maxsize=1)
def _http() -> httpx.Client:
    # Long read timeout: a turn with tool calls can take a minute. Connection reuse across
    # warm invocations saves ~100 ms TLS setup per turn.
    return httpx.Client(timeout=httpx.Timeout(connect=5, read=180, write=10, pool=5), http2=False)


# --------------------------------------------------------------------------------------
# Session ownership
# --------------------------------------------------------------------------------------
def session_prefix(user_id: str) -> str:
    return "s-" + hashlib.sha256(user_id.encode()).hexdigest()[:16]


def ensure_session(user_id: str, session_id: str | None) -> str:
    """AgentCore needs >= 33 chars. Prefixing with a user hash means a user can never route
    their request into another user's microVM by guessing a session id."""
    prefix = session_prefix(user_id)
    if not session_id:
        return f"{prefix}-{uuid.uuid4().hex}"
    if not session_id.startswith(prefix + "-") or len(session_id) < 33 or len(session_id) > 100:
        raise AuthError("session does not belong to caller")
    return session_id


# --------------------------------------------------------------------------------------
# AgentCore Runtime client (SSE)
# --------------------------------------------------------------------------------------
def runtime_url() -> str:
    return (
        f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/"
        f"{quote(RUNTIME_ARN, safe='')}/invocations?qualifier={RUNTIME_QUALIFIER}"
    )


def stream_runtime(token: str, session_id: str, payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id,
    }
    with _http().stream("POST", runtime_url(), headers=headers, json=payload) as resp:
        if resp.status_code >= 400:
            resp.read()
            logger.error("runtime_error", extra={"status": resp.status_code, "body": resp.text[:500]})
            yield {"type": "error", "message": "The assistant is unavailable, please retry."}
            return
        for line in resp.iter_lines():
            if line.startswith("data:"):
                data = line[5:].strip()
                if data:
                    yield json.loads(data)


# --------------------------------------------------------------------------------------
# WebSocket helpers
# --------------------------------------------------------------------------------------
def _ws_client(event: dict[str, Any]):
    rc = event["requestContext"]
    return boto3.client("apigatewaymanagementapi", endpoint_url=f"https://{rc['domainName']}/{rc['stage']}")


def _send(client: Any, connection_id: str, message: dict[str, Any]) -> bool:
    try:
        client.post_to_connection(ConnectionId=connection_id, Data=json.dumps(message).encode())
        return True
    except client.exceptions.GoneException:
        logger.info("client_disconnected", extra={"connection_id": connection_id})
        return False


def start_approval(
    event_: dict[str, Any], *, user_id: str, tenant_id: str, session_id: str, connection_id: str
) -> str:
    approval_id = f"apr_{uuid.uuid4().hex}"
    actions = event_.get("actions", [])
    _approvals().create(
        ApprovalRecord(
            approval_id=approval_id,
            session_id=session_id,
            requested_by=user_id,
            tenant_id=tenant_id,
            tool_call_ids=[a["tool_call_id"] for a in actions],
            summary="; ".join(a["summary"] for a in actions)[:1000],
            connection_id=connection_id,
        )
    )
    _sfn().start_execution(
        stateMachineArn=APPROVAL_STATE_MACHINE_ARN,
        name=approval_id,  # execution name = idempotency key
        input=json.dumps({"approval_id": approval_id, "tenant_id": tenant_id, "actions": actions}),
    )
    metrics.add_metric(name="ApprovalsRequested", unit=MetricUnit.Count, value=1)
    return approval_id


# --------------------------------------------------------------------------------------
# Lambda entry points
# --------------------------------------------------------------------------------------
def authorizer(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    """WebSocket $connect REQUEST authorizer.

    Browsers cannot set Authorization headers on WebSocket upgrades, so the token travels in
    ``Sec-WebSocket-Protocol: bearer, <jwt>`` (not the query string, which ends up in logs).
    """
    proto = (event.get("headers") or {}).get("Sec-WebSocket-Protocol", "")
    parts = [p.strip() for p in proto.split(",")]
    effect, ctx = "Deny", {}
    if len(parts) == 2 and parts[0] == "bearer":
        try:
            user = verify_access_token(parts[1])
            effect, ctx = "Allow", {"user_id": user.user_id, "tenant_id": user.tenant_id}
        except AuthError:
            logger.info("connect_denied")
    return {
        "principalId": ctx.get("user_id", "anonymous"),
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{"Action": "execute-api:Invoke", "Effect": effect, "Resource": event["methodArn"]}],
        },
        "context": ctx,
    }


@logger.inject_lambda_context(correlation_id_path="requestContext.requestId")
@tracer.capture_lambda_handler
@metrics.log_metrics
def handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    route = event["requestContext"]["routeKey"]
    if route == "$connect":
        return {"statusCode": 200, "headers": {"Sec-WebSocket-Protocol": "bearer"}}
    if route == "$disconnect":
        return {"statusCode": 200}

    connection_id = event["requestContext"]["connectionId"]
    ws = _ws_client(event)
    try:
        body = json.loads(event.get("body") or "{}")
        user = verify_access_token(body.get("token", ""))
        session_id = ensure_session(user.user_id, body.get("session_id"))
    except (AuthError, json.JSONDecodeError) as exc:
        _send(ws, connection_id, {"type": "error", "message": "unauthorized"})
        logger.info("message_denied", extra={"reason": str(exc)})
        return {"statusCode": 401}

    logger.append_keys(user_id=user.user_id, tenant_id=user.tenant_id, session_id=session_id)

    if route == "ask":
        prompt = str(body.get("prompt", ""))[:MAX_PROMPT_CHARS]
        try:
            _quota().consume(user.user_id, user.tenant_id)
        except QuotaExceeded as exc:
            metrics.add_metric(name="QuotaRejected", unit=MetricUnit.Count, value=1)
            _send(ws, connection_id, {"type": "error", "message": str(exc)})
            return {"statusCode": 429}
        payload: dict[str, Any] = {"prompt": prompt}
    elif route == "resume":
        payload = {"resume": {"approval_id": str(body.get("approval_id", ""))}}
    else:
        return {"statusCode": 400}

    _send(ws, connection_id, {"type": "session", "session_id": session_id})
    metrics.add_metric(name="Turns", unit=MetricUnit.Count, value=1)

    for ev in stream_runtime(user.token, session_id, payload):
        if ev.get("type") == "approval_required":
            ev["approval_id"] = start_approval(
                ev,
                user_id=user.user_id,
                tenant_id=user.tenant_id,
                session_id=session_id,
                connection_id=connection_id,
            )
        if not _send(ws, connection_id, ev):
            break  # user closed the tab; the runtime keeps state, nothing is lost
        if ev.get("type") == "done":
            metrics.add_metric(
                name="SessionCostUSD", unit=MetricUnit.NoUnit, value=ev["usage"].get("cost_usd", 0)
            )
    return {"statusCode": 200}
