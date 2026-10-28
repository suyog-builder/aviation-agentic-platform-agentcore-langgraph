"""Approval records (DynamoDB) - the single source of truth for human decisions.

Flow:
  1. The graph hits ``interrupt()``; the runtime streams ``approval_required``.
  2. The Agent API writes a PENDING record and starts the Step Functions approval workflow.
  3. The approver acts on the Teams card; the workflow's callback Lambda writes
     APPROVED/REJECTED + approver identity (conditional write: only from PENDING).
  4. The client sends ``{"resume": {"approval_id": ...}}``. The runtime does NOT trust a
     decision sent by the client: it reads the record here and checks that it belongs to
     the same session and requester, and matches the tool calls that were paused.

Example record:
    {"approval_id": "apr_01J...", "session_id": "sess-7f3...", "requested_by": "u-4821",
     "status": "APPROVED", "approver": "u-1093", "tool_call_ids": ["tooluse_ab12"],
     "summary": "Create work order VT-EXA: Brake #3 worn to limit (priority AOG)"}
"""

from __future__ import annotations

import contextlib
import time
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import boto3
from boto3.dynamodb.conditions import Attr
from pydantic import BaseModel, Field

APPROVAL_TTL_S = 7 * 24 * 3600


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class ApprovalRecord(BaseModel):
    approval_id: str
    session_id: str
    requested_by: str
    tenant_id: str
    tool_call_ids: list[str]
    summary: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    approver: str | None = None
    comment: str = ""
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    decided_at: str | None = None
    connection_id: str | None = None  # WebSocket connection to notify when decided
    task_token: str | None = Field(default=None, repr=False)  # Step Functions callback token
    ttl: int = Field(default_factory=lambda: int(time.time()) + APPROVAL_TTL_S)


class ApprovalError(Exception):
    pass


class ApprovalRepository:
    def __init__(self, table_name: str, region: str, resource: Any | None = None) -> None:
        self._table = (resource or boto3.resource("dynamodb", region_name=region)).Table(table_name)

    def create(self, record: ApprovalRecord) -> None:
        self._table.put_item(
            Item=record.model_dump(mode="json"),
            ConditionExpression=Attr("approval_id").not_exists(),  # idempotent create
        )

    def attach_task_token(self, approval_id: str, task_token: str) -> None:
        self._table.update_item(
            Key={"approval_id": approval_id},
            UpdateExpression="SET task_token = :t",
            ConditionExpression=Attr("status").eq(ApprovalStatus.PENDING.value),
            ExpressionAttributeValues={":t": task_token},
        )

    def expire(self, approval_id: str) -> None:
        with contextlib.suppress(self._table.meta.client.exceptions.ConditionalCheckFailedException):
            # already decided -> nothing to expire
            self._table.update_item(
                Key={"approval_id": approval_id},
                UpdateExpression="SET #s = :e",
                ConditionExpression=Attr("status").eq(ApprovalStatus.PENDING.value),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":e": ApprovalStatus.EXPIRED.value},
            )

    def get(self, approval_id: str) -> ApprovalRecord | None:
        item = self._table.get_item(Key={"approval_id": approval_id}, ConsistentRead=True).get("Item")
        return ApprovalRecord.model_validate(item) if item else None

    def decide(self, approval_id: str, *, approved: bool, approver: str, comment: str = "") -> ApprovalRecord:
        """Record a decision exactly once. A second click on the Teams card is rejected."""
        status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        try:
            resp = self._table.update_item(
                Key={"approval_id": approval_id},
                UpdateExpression="SET #s = :s, approver = :a, #c = :c, decided_at = :t",
                ConditionExpression=Attr("status").eq(ApprovalStatus.PENDING.value),
                ExpressionAttributeNames={"#s": "status", "#c": "comment"},
                ExpressionAttributeValues={
                    ":s": status.value,
                    ":a": approver,
                    ":c": comment[:1000],
                    ":t": datetime.now(UTC).isoformat(),
                },
                ReturnValues="ALL_NEW",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException as exc:
            raise ApprovalError(f"approval {approval_id} is not pending") from exc
        return ApprovalRecord.model_validate(resp["Attributes"])

    def resolve_for_resume(self, approval_id: str, *, session_id: str, user_id: str) -> dict[str, Any]:
        rec = self.get(approval_id)
        if rec is None:
            raise ApprovalError("unknown approval")
        if rec.session_id != session_id or rec.requested_by != user_id:
            raise ApprovalError("approval does not belong to this session")
        if rec.status is ApprovalStatus.PENDING:
            raise ApprovalError("approval still pending")
        if rec.status is ApprovalStatus.EXPIRED:
            return {"approved": False, "approver": "system", "comment": "approval expired"}
        return {
            "approved": rec.status is ApprovalStatus.APPROVED,
            "approver": rec.approver or "unknown",
            "comment": rec.comment,
        }
