"""Register the AgentCore and Bedrock resources this reference needs.

Ownership split (on purpose):
  * Terraform owns the long-lived base: VPC + endpoints, IAM roles, KMS, DynamoDB tables,
    Lambdas, API Gateway, Step Functions, Cognito, OpenSearch, S3, AppConfig, alarms.
  * This script registers AgentCore/Bedrock resources whose API surface moves faster than
    the Terraform provider: the guardrail, AgentCore Memory, and Gateway tool targets.
    It is idempotent (looks up by name first) and safe to run from CI on every release.

Usage:
    python deploy/provision_agentcore.py --region us-east-1 --env prd \\
        --gateway-id gw-abc123 \\
        --maintenance-lambda arn:aws:lambda:us-east-1:111122223333:function:flightops-maintenance-data \\
        --ticketing-lambda arn:aws:lambda:us-east-1:111122223333:function:flightops-ticketing \\
        --memory-role arn:aws:iam::111122223333:role/flightops-agentcore-memory
"""

from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path
from typing import Any

import boto3

HERE = Path(__file__).parent


def ensure_guardrail(bedrock: Any, env: str) -> tuple[str, str]:
    spec = json.loads((HERE / "guardrail/guardrail.json").read_text())
    name = f"{spec.pop('name')}-{env}"
    existing = next((g for g in bedrock.list_guardrails()["guardrails"] if g["name"] == name), None)
    if existing:
        gid = existing["id"]
        bedrock.update_guardrail(guardrailIdentifier=gid, name=name, **spec)
    else:
        gid = bedrock.create_guardrail(name=name, clientRequestToken=str(uuid.uuid4()), **spec)["guardrailId"]
    # Publish an immutable version; the runtime pins this version via FLIGHTOPS_GUARDRAIL_VERSION.
    version = bedrock.create_guardrail_version(guardrailIdentifier=gid, description="release")["version"]
    return gid, version


def ensure_memory(control: Any, env: str, role_arn: str) -> str:
    """Short-term events (conversation) + long-term strategies.

    * semantic: durable facts ("VT-EXA is based at BLR during C-check in Nov")
    * user preference: how the user wants answers ("cite AMM task numbers first")
    * summary: per-session summaries used when a session exceeds the token budget
    """
    name = f"flightops_copilot_{env}"
    for page in control.get_paginator("list_memories").paginate():
        for m in page.get("memories", []):
            if m["id"].startswith(name):
                return m["id"]
    resp = control.create_memory(
        name=name,
        description="Flight Ops Copilot conversation + long-term memory",
        eventExpiryDuration=90,  # days of raw conversation events kept
        memoryExecutionRoleArn=role_arn,
        memoryStrategies=[
            {"semanticMemoryStrategy": {"name": "facts", "namespaces": ["facts/{actorId}"]}},
            {
                "userPreferenceMemoryStrategy": {
                    "name": "preferences",
                    "namespaces": ["preferences/{actorId}"],
                }
            },
            {
                "summaryMemoryStrategy": {
                    "name": "summaries",
                    "namespaces": ["summaries/{actorId}/{sessionId}"],
                }
            },
        ],
        clientToken=str(uuid.uuid4()),
    )
    return resp["memory"]["id"]


def ensure_lambda_target(control: Any, gateway_id: str, name: str, lambda_arn: str) -> str:
    tools = json.loads((HERE / f"gateway_tools/{name}.json").read_text())
    config = {"mcp": {"lambda": {"lambdaArn": lambda_arn, "toolSchema": {"inlinePayload": tools}}}}
    creds = [{"credentialProviderType": "GATEWAY_IAM_ROLE"}]
    existing = next(
        (t for t in control.list_gateway_targets(gatewayIdentifier=gateway_id)["items"] if t["name"] == name),
        None,
    )
    if existing:
        control.update_gateway_target(
            gatewayIdentifier=gateway_id,
            targetId=existing["targetId"],
            name=name,
            targetConfiguration=config,
            credentialProviderConfigurations=creds,
        )
        return existing["targetId"]
    return control.create_gateway_target(
        gatewayIdentifier=gateway_id,
        name=name,
        description=f"{name} tools for Flight Ops Copilot",
        targetConfiguration=config,
        credentialProviderConfigurations=creds,
        clientToken=str(uuid.uuid4()),
    )["targetId"]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--env", choices=["dev", "uat", "prd"], required=True)
    p.add_argument("--gateway-id", required=True)
    p.add_argument("--maintenance-lambda", required=True)
    p.add_argument("--ticketing-lambda", required=True)
    p.add_argument("--memory-role", required=True)
    a = p.parse_args()

    bedrock = boto3.client("bedrock", region_name=a.region)
    control = boto3.client("bedrock-agentcore-control", region_name=a.region)

    gid, gver = ensure_guardrail(bedrock, a.env)
    memory_id = ensure_memory(control, a.env, a.memory_role)
    t1 = ensure_lambda_target(control, a.gateway_id, "MaintenanceData", a.maintenance_lambda)
    t2 = ensure_lambda_target(control, a.gateway_id, "Ticketing", a.ticketing_lambda)
    print(
        json.dumps(
            {
                "guardrail_id": gid,
                "guardrail_version": gver,
                "memory_id": memory_id,
                "targets": {"MaintenanceData": t1, "Ticketing": t2},
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
