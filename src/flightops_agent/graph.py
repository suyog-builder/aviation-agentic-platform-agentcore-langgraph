"""Wire the nodes into a LangGraph ``StateGraph``.

    START
      -> load_state -> input_guard --blocked--> respond -> END
                          |
                        router --out_of_scope--> respond
                          |  \\--needs_retrieval--> retrieve
                          |                           |
                          v                           v
                        plan_act <------------------- +
                          |  \\--read tools--> execute_tools --> plan_act
                          |  \\--write tools--> human_approval --> execute_tools
                          v
                        validate -> respond -> END

The graph is compiled once per process with a checkpointer (AgentCore Memory short-term)
and a store (AgentCore Memory long-term). Tests compile it with in-memory equivalents.
"""

from __future__ import annotations

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.base import BaseStore

from flightops_agent.context import AgentContext
from flightops_agent.nodes import (
    execute_tools,
    human_approval,
    input_guard,
    load_state,
    plan_act,
    respond,
    retrieve,
    route_after_plan,
    router,
    validate,
)
from flightops_agent.state import AgentState, Intent


def _after_guard(state: AgentState) -> str:
    return "respond" if state.get("blocked") else "router"


def _after_router(state: AgentState) -> str:
    if state.get("intent") is Intent.OUT_OF_SCOPE:
        return "respond"
    # Dashed path in the diagram: pure task / data requests skip retrieval.
    return "retrieve" if state.get("needs_retrieval") else "plan_act"


def build_graph(
    checkpointer: BaseCheckpointSaver | None = None,
    store: BaseStore | None = None,
) -> CompiledStateGraph:
    g = StateGraph(AgentState, context_schema=AgentContext)

    g.add_node("load_state", load_state)
    g.add_node("input_guard", input_guard)
    g.add_node("router", router)
    g.add_node("retrieve", retrieve)
    g.add_node("plan_act", plan_act)
    g.add_node("execute_tools", execute_tools)
    g.add_node("human_approval", human_approval, destinations=("execute_tools",))
    g.add_node("validate", validate)
    g.add_node("respond", respond)

    g.add_edge(START, "load_state")
    g.add_edge("load_state", "input_guard")
    g.add_conditional_edges("input_guard", _after_guard, ["respond", "router"])
    g.add_conditional_edges("router", _after_router, ["respond", "retrieve", "plan_act"])
    g.add_edge("retrieve", "plan_act")
    g.add_conditional_edges("plan_act", route_after_plan, ["execute_tools", "human_approval", "validate"])
    g.add_edge("execute_tools", "plan_act")
    g.add_edge("validate", "respond")
    g.add_edge("respond", END)

    return g.compile(checkpointer=checkpointer, store=store, name="flightops-copilot")
