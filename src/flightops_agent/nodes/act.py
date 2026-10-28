"""Graph lane 2 - "act and answer" (diagram steps 8 to 12).

plan_act <-> execute_tools            (read tools, bounded loop)
plan_act  -> human_approval -> execute_tools   (write tools only)
plan_act  -> validate -> respond
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Logger
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage, trim_messages
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from flightops_agent.budget import over_budget, turn_steps, usage_from
from flightops_agent.context import AgentContext
from flightops_agent.prompts import load_prompt
from flightops_agent.state import (
    AgentState,
    ApprovalDecision,
    Citation,
    Intent,
    ModelTier,
    PendingAction,
    Usage,
    Validation,
)
from flightops_agent.tools.catalog import HIGH_RISK_TOOLS, is_write, summarize

logger = Logger(child=True)

TOOL_TIMEOUT_S = 25
HISTORY_TOKEN_BUDGET = 12_000
OUT_OF_SCOPE_REPLY = (
    "I can help with aircraft maintenance, MEL/CDL, technical documents, work orders and "
    "operational data. That request is outside what I'm set up to answer."
)
BLOCKED_REPLY = (
    "I can't process that request. If you believe this is a mistake, rephrase it without "
    "personal data or instructions aimed at the assistant, or contact the Ops Systems desk."
)
UNGROUNDED_REPLY = (
    "I couldn't verify an answer against the approved sources, so I won't guess. "
    "The closest documents I found are listed below; please check them or contact Technical Services."
)


def _format_sources(citations: list[Citation]) -> str:
    if not citations:
        return "(no documents retrieved)"
    return "\n\n".join(
        f"[{c.source_id}] {c.title} "
        f"({c.metadata.get('doc_type', 'doc')}, rev {c.metadata.get('revision', 'n/a')})\n{c.excerpt}"
        for c in citations
    )


def _history(state: AgentState) -> list[AnyMessage]:
    """Keep the model context bounded; the full history stays in AgentCore Memory."""
    return trim_messages(
        state.get("messages", []),
        max_tokens=HISTORY_TOKEN_BUDGET,
        strategy="last",
        token_counter="approximate",  # noqa: S106 - not a password
        start_on="human",
        include_system=False,
        allow_partial=False,
    )


# --------------------------------------------------------------------------------------
# Step 8 - Plan & act
# --------------------------------------------------------------------------------------
async def plan_act(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """One reasoning step. The model either answers or asks for tool calls.

    * Model choice comes from the router (small for simple turns, large otherwise).
    * Tools are bound only when the intent can use them; small talk never sees tools.
    * When the step or cost budget is used up, tools are removed and the model is told to
      answer with what it has. This makes the loop provably finite.
    """
    ctx = runtime.context
    cfg = ctx.cfg
    user = ctx.user
    system = load_prompt("system", cfg.prompt_version).format(
        tenant_id=user.tenant_id,
        user_id=user.user_id,
        roles=", ".join(user.roles) or "none",
        station=user.station or "n/a",
        fleets=", ".join(user.fleets) or "n/a",
        today=datetime.now(UTC).date().isoformat(),
        max_tool_steps=cfg.max_tool_steps,
        long_term_facts="\n".join(f"- {f}" for f in state.get("long_term_facts", [])) or "(none)",
        sources=_format_sources(state.get("citations", [])),
    )

    budget_note = over_budget(state, cfg)
    steps_left = cfg.max_tool_steps - turn_steps(state)
    allow_tools = (
        state.get("intent") not in (Intent.SMALL_TALK, Intent.OUT_OF_SCOPE)
        and steps_left > 0
        and budget_note is None
        and bool(ctx.tools)
    )
    if not allow_tools and state.get("intent") not in (Intent.SMALL_TALK,):
        system += "\nNo more tool calls are available for this turn. Answer with the information you have."

    large = state.get("model_tier") is ModelTier.LARGE
    model = ctx.reasoning_llm if large else ctx.small_llm
    model_id = ctx.reasoning_model_id if large else ctx.router_model_id
    runnable: Any = model.bind_tools(ctx.tools) if allow_tools else model
    if ctx.fallback_llm is not None:
        fb = ctx.fallback_llm.bind_tools(ctx.tools) if allow_tools else ctx.fallback_llm
        runnable = runnable.with_fallbacks([fb])

    ai: AIMessage = await runnable.ainvoke([SystemMessage(content=system), *_history(state)])
    return {"messages": [ai], "usage": usage_from(ai, model_id)}


def route_after_plan(state: AgentState) -> str:
    last = state["messages"][-1]
    calls = getattr(last, "tool_calls", None) or []
    if not calls:
        return "validate"
    if any(is_write(c["name"]) for c in calls):
        return "human_approval"
    return "execute_tools"


# --------------------------------------------------------------------------------------
# Step 10 - Execute tools (through AgentCore Gateway)
# --------------------------------------------------------------------------------------
async def execute_tools(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """Run the requested tool calls concurrently with a per-call timeout.

    Every call goes to AgentCore Gateway with the user's token; the Gateway applies
    AgentCore Policy (Cedar) and AgentCore Identity before the backend sees it. Tool errors
    are returned to the model as ToolMessages (status=error) so it can recover, instead of
    failing the whole turn.
    """
    ctx = runtime.context
    last: AIMessage = state["messages"][-1]  # type: ignore[assignment]
    rejected = {
        pa.tool_call_id
        for pa in state.get("pending_actions", [])
        if state.get("approval") is not None and not state["approval"].approved  # type: ignore[union-attr]
    }

    async def run_one(call: dict[str, Any]) -> ToolMessage:
        if call["id"] in rejected:
            return ToolMessage(
                content="Not executed: rejected by approver.", tool_call_id=call["id"], status="error"
            )
        tool = ctx.tool(call["name"])
        if tool is None:
            return ToolMessage(
                content=f"Unknown tool {call['name']}", tool_call_id=call["id"], status="error"
            )
        try:
            result = await asyncio.wait_for(tool.ainvoke(call), timeout=TOOL_TIMEOUT_S)
        except TimeoutError:
            return ToolMessage(content="Tool timed out", tool_call_id=call["id"], status="error")
        except Exception as exc:  # the model gets the error text and can try another approach
            logger.warning("tool_failed", extra={"tool": call["name"]}, exc_info=True)
            return ToolMessage(content=f"Tool error: {exc}", tool_call_id=call["id"], status="error")
        if isinstance(result, ToolMessage):
            return result
        return ToolMessage(content=str(result), tool_call_id=call["id"], name=call["name"])

    results = await asyncio.gather(*(run_one(c) for c in last.tool_calls))
    return {"messages": list(results), "usage": Usage(tool_steps=len(last.tool_calls)), "pending_actions": []}


# --------------------------------------------------------------------------------------
# Step 11 - Human approval
# --------------------------------------------------------------------------------------
async def human_approval(state: AgentState, runtime: Runtime[AgentContext]) -> Command:
    """Pause the graph before any write and wait for a human decision.

    ``interrupt()`` saves the full state to AgentCore Memory and ends this invocation. The
    runtime returns an ``approval_required`` event; the Agent API starts the approval
    workflow (Step Functions + Microsoft Teams card). When the approver clicks, the workflow
    re-invokes the runtime with ``Command(resume=decision)`` and execution continues *here*.

    Note: on resume LangGraph re-runs this node from the top, so everything before
    ``interrupt()`` must be deterministic and side-effect free (it is).

    Four-eyes rule: for high-risk tools (e.g. reserving a part, which raises a PO), the
    approver must be a different person from the requester.
    """
    last: AIMessage = state["messages"][-1]  # type: ignore[assignment]
    pending = [
        PendingAction(
            tool_call_id=c["id"],
            tool_name=c["name"],
            arguments=c["args"],
            summary=summarize(c["name"], c["args"]),
            risk="high" if c["name"] in HIGH_RISK_TOOLS else "medium",
        )
        for c in last.tool_calls
        if is_write(c["name"])
    ]

    raw = interrupt(
        {
            "type": "approval_required",
            "requested_by": runtime.context.user.user_id,
            "actions": [p.model_dump() for p in pending],
        }
    )
    decision = ApprovalDecision.model_validate(raw)

    if (
        decision.approved
        and any(p.risk == "high" for p in pending)
        and decision.approver == runtime.context.user.user_id
    ):
        decision = ApprovalDecision(
            approved=False, approver=decision.approver, comment="four-eyes rule: self-approval"
        )

    logger.info(
        "approval_decision",
        extra={
            "approved": decision.approved,
            "approver": decision.approver,
            "tools": [p.tool_name for p in pending],
        },
    )
    return Command(goto="execute_tools", update={"pending_actions": pending, "approval": decision})


# --------------------------------------------------------------------------------------
# Step 12a - Validate
# --------------------------------------------------------------------------------------
_CITE_RE = re.compile(r"\[(S\d+)\]")


async def validate(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """Check the draft answer before the user sees it.

    1. Citation integrity - every [Sx] in the answer must exist in the retrieved set.
    2. Grounding - Bedrock Guardrails contextual grounding score >= threshold when the
       answer was built from documents.
    3. Budget - record whether the turn stayed within cost caps (for alerting).

    If grounding fails the draft is *replaced* (same message id) with a safe reply, so the
    ungrounded text is never shown and never stored in conversation memory.
    """
    ctx = runtime.context
    cfg = ctx.cfg
    last = state["messages"][-1]
    answer = str(last.content) if isinstance(last.content, str) else _text_of(last.content)
    citations = state.get("citations", [])
    known = {c.source_id for c in citations}
    cited = set(_CITE_RE.findall(answer))

    v = Validation()
    if cited - known:
        v.citations_valid = False
        v.reasons.append(f"unknown citations {sorted(cited - known)}")

    if citations and state.get("intent") in (Intent.KNOWLEDGE, Intent.ACTION, Intent.DATA_LOOKUP):
        result = await asyncio.to_thread(
            ctx.guardrail.check_output, answer, [c.excerpt for c in citations], state["question"]
        )
        v.grounding_score = result.grounding_score
        if result.blocked or (
            result.grounding_score is not None and result.grounding_score < cfg.grounding_threshold
        ):
            v.grounded = False
            v.reasons.append(f"grounding {result.grounding_score}")
    elif state.get("needs_retrieval") and not citations:
        v.grounded = not cited  # citing sources that do not exist is never acceptable
        v.reasons.append("no sources retrieved")

    budget_note = over_budget(state, cfg)
    if budget_note:
        v.within_budget = False
        v.reasons.append(budget_note)

    final = answer
    updates: dict = {"validation": v}
    if not (v.grounded and v.citations_valid):
        final = UNGROUNDED_REPLY
        if citations:
            final += "\n\n" + "\n".join(f"- [{c.source_id}] {c.title}" for c in citations[:5])
        updates["messages"] = [AIMessage(content=final, id=last.id)]
        logger.warning("answer_replaced", extra={"reasons": v.reasons})
    updates["final_answer"] = final
    return updates


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return str(content)


# --------------------------------------------------------------------------------------
# Step 12b - Respond
# --------------------------------------------------------------------------------------
async def respond(state: AgentState) -> dict:
    """Produce the final answer for blocked / out-of-scope turns.

    For normal turns ``validate`` already set ``final_answer``; the runtime streams it with
    the citations and usage summary (see runtime_app.py).
    """
    if state.get("blocked"):
        return {"final_answer": BLOCKED_REPLY, "messages": [AIMessage(content=BLOCKED_REPLY)]}
    if state.get("intent") is Intent.OUT_OF_SCOPE:
        return {"final_answer": OUT_OF_SCOPE_REPLY, "messages": [AIMessage(content=OUT_OF_SCOPE_REPLY)]}
    return {}
