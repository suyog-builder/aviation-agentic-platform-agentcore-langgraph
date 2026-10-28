"""MCP client for AgentCore Gateway.

AgentCore Gateway turns every backend (Lambda, OpenAPI, Smithy, other MCP servers) into one
MCP endpoint. The agent only knows one URL and one auth scheme.

*Acting as the user.* The caller's Cognito JWT is forwarded as the bearer token. The Gateway
validates it (inbound auth), evaluates AgentCore Policy (Cedar) with the user's claims, and
uses AgentCore Identity to exchange it for the downstream credential (outbound OAuth / API
key). The agent process never holds database passwords or partner client secrets.

Example: the controller asks to raise a work order. The ``Ticketing___create_work_order`` call
reaches the Gateway with the controller's token; Cedar checks ``role == "mx_controller"`` and
``context.input.priority != "AOG"`` unless the user is a duty manager; Identity then fetches
the ServiceNow OAuth token for that user from its token vault.
"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

from flightops_agent.config import AgentConfig


async def load_gateway_tools(gateway_url: str, bearer_token: str, cfg: AgentConfig) -> list[BaseTool]:
    """Discover tools from the Gateway for *this* user.

    The Gateway only lists tools the caller is allowed to see, so the tool list itself is
    already filtered by identity. A pilot does not even see ``Ticketing___create_work_order``.
    """
    connections: dict[str, Any] = {
        "gateway": {
            "transport": "streamable_http",
            "url": gateway_url,
            "headers": {"Authorization": f"Bearer {bearer_token}"},
            "timeout": 30,
        }
    }
    client = MultiServerMCPClient(connections, handle_tool_errors=True)
    tools = await client.get_tools()
    hidden = set()
    if not cfg.enable_browser_tool:
        hidden.add("Browser")
    if not cfg.enable_code_interpreter:
        hidden.add("CodeInterpreter")
    return [t for t in tools if t.name.split("___", 1)[0] not in hidden]
