"""Token and cost accounting.

Three caps protect the bill and the user experience:

* ``max_tool_steps``     - per turn. A runaway ReAct loop is the most common agent cost bug.
* ``max_turn_cost_usd``  - per turn. Stops one pathological question from costing dollars.
* ``max_session_tokens`` - per session. Long sessions get summarised or closed.

Per-user daily quotas are enforced earlier, in the Agent API (DynamoDB atomic counters),
so a single user cannot exhaust shared Bedrock throughput.
"""

from __future__ import annotations

from langchain_core.messages import AIMessage

from flightops_agent.config import AgentConfig
from flightops_agent.llm import cost_usd
from flightops_agent.state import AgentState, Usage


def usage_from(message: AIMessage, model_id: str) -> Usage:
    meta = message.usage_metadata or {}
    tin = int(meta.get("input_tokens", 0))
    tout = int(meta.get("output_tokens", 0))
    return Usage(input_tokens=tin, output_tokens=tout, cost_usd=cost_usd(model_id, tin, tout))


def turn_cost(state: AgentState) -> float:
    usage = state.get("usage") or Usage()
    return usage.cost_usd - state.get("turn_start_cost_usd", 0.0)


def turn_steps(state: AgentState) -> int:
    usage = state.get("usage") or Usage()
    return usage.tool_steps - state.get("turn_start_tool_steps", 0)


def over_budget(state: AgentState, cfg: AgentConfig) -> str | None:
    usage = state.get("usage") or Usage()
    if turn_cost(state) >= cfg.max_turn_cost_usd:
        return f"turn cost ${turn_cost(state):.3f} reached cap ${cfg.max_turn_cost_usd:.2f}"
    if usage.input_tokens + usage.output_tokens >= cfg.max_session_tokens:
        return "session token budget reached"
    return None
