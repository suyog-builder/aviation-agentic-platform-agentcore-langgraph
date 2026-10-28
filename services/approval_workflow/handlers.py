"""Approval workflow Lambdas (diagram step 11).

    Agent API --start--> Step Functions
                           NotifyApprover (waitForTaskToken)  -> Teams card with a link
                           ... approver opens the approval page (Cognito SSO) ...
    Approval page --POST /approvals/{id}--> decision_callback -> DynamoDB + SendTaskSuccess
                           NotifyRequester -> WebSocket "approval_decided"
    Client --resume--> Agent API -> AgentCore Runtime -> graph continues after interrupt()

Why a link to an authenticated page instead of Approve/Reject buttons on the Teams card?
The card is visible to everyone in the channel and button callbacks do not carry a verified
identity. The approval page is behind the same Cognito/Entra ID SSO, so the decision is
signed by a real, authorised person and the audit trail is clean.

Example card text: "VT-EXA - Create work order: Brake #3 worn to limit (priority AOG).
Requested by u-4821 (maintenance control BLR). Review: https://copilot.example-air.com/approvals/apr_9f2c..."
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any

import boto3
import httpx
from aws_lambda_powertools import Logger, Tracer
from aws_lambda_powertools.utilities import parameters

from flightops_agent.approvals import ApprovalError, ApprovalRepository

logger = Logger(service="approval-workflow")
tracer = Tracer(service="approval-workflow")

APPROVER_ROLES = {"duty_manager", "mx_controller"}
APPROVAL_PAGE_URL = os.environ.get("APPROVAL_PAGE_URL", "https://copilot.example-air.com/approvals")


@lru_cache(maxsize=1)
def _repo() -> ApprovalRepository:
    return ApprovalRepository(os.environ["APPROVALS_TABLE"], os.environ.get("AWS_REGION", "us-east-1"))


@lru_cache(maxsize=1)
def _sfn():
    return boto3.client("stepfunctions")


def teams_card(approval_id: str, summary: str, requested_by: str) -> dict[str, Any]:
    """Adaptive Card payload for a Teams Workflows (Power Automate) incoming webhook."""
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "type": "AdaptiveCard",
                    "version": "1.5",
                    "body": [
                        {
                            "type": "TextBlock",
                            "text": "Approval needed: Flight Ops Copilot",
                            "weight": "Bolder",
                        },
                        {"type": "TextBlock", "text": summary, "wrap": True},
                        {
                            "type": "FactSet",
                            "facts": [
                                {"title": "Requested by", "value": requested_by},
                                {"title": "Approval id", "value": approval_id},
                            ],
                        },
                    ],
                    "actions": [
                        {
                            "type": "Action.OpenUrl",
                            "title": "Review",
                            "url": f"{APPROVAL_PAGE_URL}/{approval_id}",
                        }
                    ],
                },
            }
        ],
    }


@logger.inject_lambda_context
@tracer.capture_lambda_handler
def notify_approver(event: dict[str, Any], _context: Any) -> None:
    """Step Functions waitForTaskToken task. Must return quickly; the wait is free."""
    repo = _repo()
    repo.attach_task_token(event["approval_id"], event["task_token"])
    rec = repo.get(event["approval_id"])
    if rec is None:
        raise ApprovalError("approval record missing")
    webhook = parameters.get_secret(os.environ["TEAMS_WEBHOOK_SECRET_ARN"], max_age=300)
    resp = httpx.post(
        str(webhook), json=teams_card(rec.approval_id, rec.summary, rec.requested_by), timeout=10
    )
    resp.raise_for_status()


def parse_groups(raw: Any) -> set[str]:
    """HTTP API JWT authorizers flatten array claims to a string like "[duty_manager mx_controller]"."""
    if raw is None:
        return set()
    if isinstance(raw, list):
        return {str(r) for r in raw}
    text = str(raw).strip()
    if text.startswith("[") and "," in text:
        try:
            return {str(r) for r in json.loads(text)}
        except json.JSONDecodeError:
            pass
    return {g.strip('"') for g in text.strip("[]").replace(",", " ").split() if g}


@logger.inject_lambda_context
@tracer.capture_lambda_handler
def decision_callback(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    """HTTP API route ``POST /approvals/{approval_id}`` with a native JWT authorizer.

    Body: ``{"approved": true, "comment": "Spare available in BLR stores"}``
    """
    claims = event["requestContext"]["authorizer"]["jwt"]["claims"]
    approver = claims["sub"]
    roles = parse_groups(claims.get("cognito:groups"))
    approval_id = event["pathParameters"]["approval_id"]
    body = json.loads(event.get("body") or "{}")

    repo = _repo()
    rec = repo.get(approval_id)
    if rec is None:
        return {"statusCode": 404, "body": json.dumps({"error": "not found"})}
    if claims.get("custom:tenant_id") != rec.tenant_id or not roles & APPROVER_ROLES:
        logger.warning("approval_forbidden", extra={"approver": approver, "approval_id": approval_id})
        return {"statusCode": 403, "body": json.dumps({"error": "not allowed to approve"})}

    try:
        decided = repo.decide(
            approval_id,
            approved=bool(body.get("approved")),
            approver=approver,
            comment=str(body.get("comment", "")),
        )
    except ApprovalError:
        return {"statusCode": 409, "body": json.dumps({"error": "already decided"})}

    if decided.task_token:
        _sfn().send_task_success(
            taskToken=decided.task_token,
            output=json.dumps({"approved": decided.status.value == "APPROVED", "approver": approver}),
        )
    logger.info("approval_decided", extra={"approval_id": approval_id, "status": decided.status.value})
    return {"statusCode": 200, "body": json.dumps({"status": decided.status.value})}


@logger.inject_lambda_context
def expire(event: dict[str, Any], _context: Any) -> None:
    _repo().expire(event["approval_id"])


@logger.inject_lambda_context
def notify_requester(event: dict[str, Any], _context: Any) -> None:
    rec = _repo().get(event["approval_id"])
    if rec is None or not rec.connection_id:
        return
    ws = boto3.client("apigatewaymanagementapi", endpoint_url=os.environ["WEBSOCKET_CALLBACK_URL"])
    message = {
        "type": "approval_decided",
        "approval_id": rec.approval_id,
        "session_id": rec.session_id,
        "status": rec.status.value,
    }
    try:
        ws.post_to_connection(ConnectionId=rec.connection_id, Data=json.dumps(message).encode())
    except ws.exceptions.GoneException:
        # User closed the app. The paused session is safe in AgentCore Memory; the client
        # sends "resume" with this approval_id next time it opens the conversation.
        logger.info("requester_offline", extra={"approval_id": rec.approval_id})
