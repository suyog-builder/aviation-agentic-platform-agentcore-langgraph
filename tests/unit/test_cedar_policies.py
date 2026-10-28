"""Evaluate the gateway Cedar policies locally with the Cedar engine (cedarpy).

These tests are the safety net for policy changes: a pull request that accidentally lets a
pilot raise an AOG work order fails CI before it reaches AgentCore Policy.
"""

from __future__ import annotations

from pathlib import Path

import pytest

cedarpy = pytest.importorskip("cedarpy")

GATEWAY = "arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/flightops-gw"
POLICIES = (
    (Path(__file__).parents[2] / "policies/cedar/tool_access.cedar")
    .read_text()
    .replace("${gateway_arn}", GATEWAY)
)


def decide(role: str | None, tool: str, tool_input: dict | None = None, *, suspended: bool = False) -> bool:
    tags = {"tenant_id": "example-air"}
    if role:
        tags["role"] = role
    if suspended:
        tags["suspended"] = "true"
    entities = [
        {"uid": {"type": "AgentCore::OAuthUser", "id": "u-4821"}, "attrs": {}, "parents": [], "tags": tags},
        {"uid": {"type": "AgentCore::Gateway", "id": GATEWAY}, "attrs": {}, "parents": []},
    ]
    request = {
        "principal": 'AgentCore::OAuthUser::"u-4821"',
        "action": f'AgentCore::Action::"{tool}"',
        "resource": f'AgentCore::Gateway::"{GATEWAY}"',
        "context": {"input": tool_input or {}},
    }
    result = cedarpy.is_authorized(request, POLICIES, entities)
    return result.decision == cedarpy.Decision.Allow


def test_policies_parse():
    assert cedarpy.format_policies(POLICIES)


@pytest.mark.parametrize("role", ["pilot", "mx_controller", "duty_manager"])
def test_any_user_can_read(role):
    assert decide(role, "MaintenanceData___list_open_defects", {"aircraft_reg": "VT-EXA"})


def test_pilot_cannot_create_work_order():
    assert not decide("pilot", "Ticketing___create_work_order", {"priority": "ROUTINE"})


def test_controller_can_create_routine_work_order():
    assert decide("mx_controller", "Ticketing___create_work_order", {"priority": "ROUTINE"})


def test_controller_cannot_create_aog_work_order():
    assert not decide("mx_controller", "Ticketing___create_work_order", {"priority": "AOG"})


def test_duty_manager_can_create_aog_work_order():
    assert decide("duty_manager", "Ticketing___create_work_order", {"priority": "AOG"})


def test_part_reservation_quantity_cap():
    assert decide("stores", "PartnerOps___reserve_part", {"quantity": 2})
    assert not decide("stores", "PartnerOps___reserve_part", {"quantity": 10})
    assert not decide("mx_controller", "PartnerOps___reserve_part", {"quantity": 1})


def test_unknown_tool_is_denied_by_default():
    assert not decide("duty_manager", "Ticketing___delete_work_order", {})


def test_suspended_user_is_denied_everything():
    assert not decide("duty_manager", "MaintenanceData___list_open_defects", {}, suspended=True)
