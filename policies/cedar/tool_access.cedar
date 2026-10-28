// AgentCore Policy (Cedar) attached to the Flight Ops Copilot gateway.
//
// Evaluated by AgentCore Gateway on EVERY tool call, with the caller's verified JWT claims
// exposed as principal tags and the tool arguments as context.input. Default is deny:
// a tool call with no matching permit is refused, and any matching forbid wins.
//
// Replace the gateway ARN placeholder at deploy time (Terraform templatefile()).

// 1. Read tools: any authenticated operations user of a tenant.
permit (
  principal is AgentCore::OAuthUser,
  action in [
    AgentCore::Action::"MaintenanceData___get_aircraft_status",
    AgentCore::Action::"MaintenanceData___list_open_defects",
    AgentCore::Action::"MaintenanceData___get_mel_item",
    AgentCore::Action::"MaintenanceData___get_component_history",
    AgentCore::Action::"Ticketing___get_work_order",
    AgentCore::Action::"PartnerOps___get_parts_availability",
    AgentCore::Action::"Approvals___get_status"
  ],
  resource == AgentCore::Gateway::"${gateway_arn}"
)
when { principal.hasTag("tenant_id") };

// 2. Work orders: maintenance controllers and duty managers only.
permit (
  principal is AgentCore::OAuthUser,
  action in [
    AgentCore::Action::"Ticketing___create_work_order",
    AgentCore::Action::"Ticketing___add_work_order_note"
  ],
  resource == AgentCore::Gateway::"${gateway_arn}"
)
when {
  principal.hasTag("role") &&
  (principal.getTag("role") == "mx_controller" || principal.getTag("role") == "duty_manager")
};

// 3. AOG work orders ground an aircraft operationally: duty managers only.
forbid (
  principal is AgentCore::OAuthUser,
  action == AgentCore::Action::"Ticketing___create_work_order",
  resource == AgentCore::Gateway::"${gateway_arn}"
)
when { context.input.priority == "AOG" }
unless { principal.hasTag("role") && principal.getTag("role") == "duty_manager" };

// 4. Part reservations raise a purchase order: stores and duty managers, max 4 units per call.
permit (
  principal is AgentCore::OAuthUser,
  action == AgentCore::Action::"PartnerOps___reserve_part",
  resource == AgentCore::Gateway::"${gateway_arn}"
)
when {
  principal.hasTag("role") &&
  (principal.getTag("role") == "stores" || principal.getTag("role") == "duty_manager") &&
  context.input.quantity <= 4
};

// 5. Break-glass: suspended accounts are denied everything, whatever else matches.
forbid (
  principal is AgentCore::OAuthUser,
  action,
  resource
)
when { principal.hasTag("suspended") && principal.getTag("suspended") == "true" };
