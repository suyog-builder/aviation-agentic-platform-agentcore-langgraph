"""Tool classification.

Every tool exposed by AgentCore Gateway is named ``<Target>___<tool>``. This module decides,
in code, which of them change state in a system of record. Those *write* tools never run
without a human decision (``interrupt()`` in the graph), and AgentCore Policy (Cedar)
enforces the same rule again at the Gateway, so a prompt-injected model cannot skip it.

Two independent controls for one rule is deliberate: the graph gives a good UX (the user
sees exactly what will be done), the Cedar policy gives the hard guarantee.
"""

from __future__ import annotations

from enum import StrEnum


class ToolKind(StrEnum):
    READ = "read"
    WRITE = "write"


# Explicit allow-list. Unknown tools are treated as WRITE (fail closed).
TOOL_KINDS: dict[str, ToolKind] = {
    # Maintenance data API (Lambda target, read-only DB role)
    "MaintenanceData___get_aircraft_status": ToolKind.READ,
    "MaintenanceData___list_open_defects": ToolKind.READ,
    "MaintenanceData___get_mel_item": ToolKind.READ,
    "MaintenanceData___get_component_history": ToolKind.READ,
    # Ticketing (ServiceNow / Jira) - writes
    "Ticketing___create_work_order": ToolKind.WRITE,
    "Ticketing___add_work_order_note": ToolKind.WRITE,
    "Ticketing___get_work_order": ToolKind.READ,
    # Partner API (OAuth2 via AgentCore Identity)
    "PartnerOps___get_parts_availability": ToolKind.READ,
    "PartnerOps___reserve_part": ToolKind.WRITE,
    # Approval workflow
    "Approvals___get_status": ToolKind.READ,
    # AgentCore built-in tools (sandboxed, no side effects on systems of record)
    "CodeInterpreter___run_python": ToolKind.READ,
}

# Short human summaries shown on the approval card.
WRITE_SUMMARIES: dict[str, str] = {
    "Ticketing___create_work_order": "Create work order {aircraft_reg}: {title} (priority {priority})",
    "Ticketing___add_work_order_note": "Add note to work order {work_order_id}",
    "PartnerOps___reserve_part": "Reserve {quantity} x {part_number} at {station}",
}

HIGH_RISK_TOOLS = {"PartnerOps___reserve_part"}  # costs money


def kind_of(tool_name: str) -> ToolKind:
    return TOOL_KINDS.get(tool_name, ToolKind.WRITE)


def is_write(tool_name: str) -> bool:
    return kind_of(tool_name) is ToolKind.WRITE


def summarize(tool_name: str, args: dict[str, object]) -> str:
    template = WRITE_SUMMARIES.get(tool_name)
    if not template:
        return f"Run {tool_name} with {sorted(args)}"
    try:
        return template.format(**args)
    except (KeyError, IndexError):
        return f"Run {tool_name} with {sorted(args)}"
