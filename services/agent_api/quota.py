"""Per-user daily request quota (DynamoDB atomic counter).

One conditional ``UpdateItem`` both increments and enforces the limit, so there is no race
between "check" and "increment" even with hundreds of concurrent Lambdas.

Key design: ``pk = USER#<sub>``, ``sk = DAY#2026-10-28``; items expire with TTL after 3 days.
Example: a line engineer at BOM using the copilot during a night shift gets 300 turns/day;
the 301st returns a friendly "daily limit reached" message instead of costing money.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.exceptions import ClientError


class QuotaExceeded(Exception):
    pass


class DailyQuota:
    def __init__(self, table_name: str, limit: int, resource: Any | None = None) -> None:
        self._table = (resource or boto3.resource("dynamodb")).Table(table_name)
        self._limit = limit

    def consume(self, user_id: str, tenant_id: str, *, cost: int = 1) -> int:
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        try:
            resp = self._table.update_item(
                Key={"pk": f"USER#{user_id}", "sk": f"DAY#{day}"},
                UpdateExpression="ADD used :c SET tenant_id = :t, expires_at = :e",
                ConditionExpression="attribute_not_exists(used) OR used <= :max",
                ExpressionAttributeValues={
                    ":c": cost,
                    ":t": tenant_id,
                    ":e": int(time.time()) + 3 * 86400,
                    ":max": self._limit - cost,
                },
                ReturnValues="UPDATED_NEW",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise QuotaExceeded(f"daily limit of {self._limit} requests reached") from exc
            raise
        return int(resp["Attributes"]["used"])
