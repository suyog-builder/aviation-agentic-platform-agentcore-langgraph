"""Tests for the Lambdas around the agent: quotas, sessions, auth, data API, ticketing, approvals."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import boto3
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from moto import mock_aws

from flightops_agent.approvals import ApprovalRecord, ApprovalRepository
from services.agent_api import handler as agent_api
from services.agent_api.quota import DailyQuota, QuotaExceeded
from services.approval_workflow import handlers as approvals
from services.common import auth
from services.maintenance_data_api import handler as data_api
from services.ticketing_api import handler as ticketing


# ---------------------------------------------------------------- quota
@mock_aws
def test_daily_quota_is_enforced_atomically():
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName="q",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
    )
    q = DailyQuota("q", limit=3, resource=ddb)
    assert [q.consume("u-1", "example-air") for _ in range(3)] == [1, 2, 3]
    with pytest.raises(QuotaExceeded):
        q.consume("u-1", "example-air")
    assert q.consume("u-2", "example-air") == 1  # other users unaffected


# ---------------------------------------------------------------- sessions
def test_session_ids_are_bound_to_the_user():
    sid = agent_api.ensure_session("u-1", None)
    assert len(sid) >= 33 and agent_api.ensure_session("u-1", sid) == sid
    with pytest.raises(auth.AuthError):
        agent_api.ensure_session("u-2", sid)


# ---------------------------------------------------------------- JWT verification
@pytest.fixture
def signer(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        auth,
        "_jwks_client",
        lambda issuer: SimpleNamespace(
            get_signing_key_from_jwt=lambda token: SimpleNamespace(key=key.public_key())
        ),
    )
    iss = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_EXAMPLE"

    def make(**overrides):
        claims = {
            "sub": "u-1",
            "iss": iss,
            "token_use": "access",
            "client_id": "web",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            "custom:tenant_id": "example-air",
            "cognito:groups": ["mx_controller"],
            **overrides,
        }
        return jwt.encode(claims, key, algorithm="RS256")

    return make, iss


def test_valid_token(signer):
    make, iss = signer
    user = auth.verify_access_token(make(), issuer=iss, client_ids={"web"})
    assert user.roles == ("mx_controller",) and user.tenant_id == "example-air"


@pytest.mark.parametrize(
    "bad", [{"exp": int(time.time()) - 600}, {"client_id": "other-app"}, {"token_use": "id"}]
)
def test_invalid_tokens_rejected(signer, bad):
    make, iss = signer
    with pytest.raises(auth.AuthError):
        auth.verify_access_token(make(**bad), issuer=iss, client_ids={"web"})


# ---------------------------------------------------------------- maintenance data API
def ctx_for(tool: str):
    return SimpleNamespace(
        client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": tool}),
        function_name="fn",
        memory_limit_in_mb=512,
        invoked_function_arn="arn:aws:lambda:us-east-1:1:function:fn",
        aws_request_id="req-1",
    )


def test_data_api_lists_defects(monkeypatch):
    seen = {}

    def fake_query(name, params):
        seen.update(name=name, params=params)
        return [{"defect_id": "D-88213", "mel_item": "21-51-01", "due_at": "2026-11-02"}]

    monkeypatch.setattr(data_api, "query", fake_query)
    out = data_api.handler({"aircraft_reg": "vt-exa"}, ctx_for("MaintenanceData___list_open_defects"))
    assert out["count"] == 1 and seen["params"] == {"reg": "VT-EXA"}


def test_data_api_rejects_injected_sql_arguments():
    out = data_api.handler(
        {"aircraft_reg": "VT-EXA'; DROP TABLE defect;--"}, ctx_for("MaintenanceData___list_open_defects")
    )
    assert out["error"] == "invalid_arguments"


def test_data_api_unknown_tool():
    assert data_api.handler({}, ctx_for("MaintenanceData___delete_everything"))["error"] == "unknown_tool"


# ---------------------------------------------------------------- ticketing (idempotent writes)
@mock_aws
def test_create_work_order_is_idempotent(monkeypatch):
    boto3.client("dynamodb", region_name="us-east-1").create_table(
        TableName="flightops-idempotency",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
    )
    ticketing._idempotency.cache_clear()
    posts = []

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth_token.do":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 1800})
        posts.append(json.loads(request.content))
        return httpx.Response(201, json={"result": {"number": "WO0104233", "sys_id": "abc123"}})

    client = ticketing.ServiceNowClient(
        "https://example.service-now.com",
        "id",
        "secret",
        http=httpx.Client(transport=httpx.MockTransport(transport)),
    )
    args = {
        "aircraft_reg": "VT-EXA",
        "title": "Brake #3 worn to limit",
        "priority": "AOG",
        "ata_chapter": "32",
    }
    first = ticketing.create_work_order(args, client=client)
    second = ticketing.create_work_order(args, client=client)  # retry from Gateway / agent
    assert first == second and first["work_order_id"] == "WO0104233"
    assert len(posts) == 1 and posts[0]["priority"] == "1"


# ---------------------------------------------------------------- approval decision callback
@pytest.fixture
def approval_repo(monkeypatch):
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        ddb.create_table(
            TableName="a",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "approval_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "approval_id", "AttributeType": "S"}],
        )
        repo = ApprovalRepository("a", "us-east-1", resource=ddb)
        repo.create(
            ApprovalRecord(
                approval_id="apr-1",
                session_id="s",
                requested_by="u-4821",
                tenant_id="example-air",
                tool_call_ids=["w1"],
                summary="Create WO VT-EXA",
            )
        )
        repo.attach_task_token("apr-1", "token-123")
        sfn = MagicMock()
        monkeypatch.setattr(approvals, "_repo", lambda: repo)
        monkeypatch.setattr(approvals, "_sfn", lambda: sfn)
        yield repo, sfn


def callback_event(groups: str, tenant: str = "example-air", approved: bool = True):
    return {
        "requestContext": {
            "authorizer": {
                "jwt": {"claims": {"sub": "u-1093", "cognito:groups": groups, "custom:tenant_id": tenant}}
            }
        },
        "pathParameters": {"approval_id": "apr-1"},
        "body": json.dumps({"approved": approved, "comment": "Spare in BLR stores"}),
    }


def test_duty_manager_approves(approval_repo):
    repo, sfn = approval_repo
    resp = approvals.decision_callback(callback_event("[duty_manager]"), ctx_for("x"))
    assert resp["statusCode"] == 200
    sfn.send_task_success.assert_called_once()
    assert repo.get("apr-1").approver == "u-1093"
    # second click on the card
    assert approvals.decision_callback(callback_event("[duty_manager]"), ctx_for("x"))["statusCode"] == 409


def test_wrong_role_or_tenant_cannot_approve(approval_repo):
    _, sfn = approval_repo
    assert approvals.decision_callback(callback_event("[pilot]"), ctx_for("x"))["statusCode"] == 403
    assert (
        approvals.decision_callback(callback_event("[duty_manager]", tenant="other-air"), ctx_for("x"))[
            "statusCode"
        ]
        == 403
    )
    sfn.send_task_success.assert_not_called()


def test_parse_groups_formats():
    assert approvals.parse_groups("[duty_manager mx_controller]") == {"duty_manager", "mx_controller"}
    assert approvals.parse_groups(["pilot"]) == {"pilot"}
    assert approvals.parse_groups(None) == set()


def test_state_machine_definition_is_valid_json():
    from pathlib import Path

    asl = json.loads(
        (Path(__file__).parents[2] / "services/approval_workflow/state_machine.asl.json").read_text()
    )
    assert asl["StartAt"] == "NotifyApprover"
    assert asl["States"]["NotifyApprover"]["Resource"].endswith("waitForTaskToken")
