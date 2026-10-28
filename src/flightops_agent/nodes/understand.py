"""Graph lane 1 - "understand the request" (diagram steps 4 to 7).

load_state -> input_guard -> router -> (retrieve)

Each function is a LangGraph node: it receives the current state, returns only the keys it
changes, and LangGraph merges them and checkpoints the result to AgentCore Memory.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from aws_lambda_powertools import Logger
from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field

from flightops_agent.budget import usage_from
from flightops_agent.context import AgentContext
from flightops_agent.guards import injection_score, mask_pii
from flightops_agent.prompts import load_prompt
from flightops_agent.state import AgentState, Intent, ModelTier, Usage, Validation

logger = Logger(child=True)

INJECTION_BLOCK_THRESHOLD = 0.8


def _latest_human(state: AgentState) -> HumanMessage | None:
    for msg in reversed(state.get("messages", [])):
        if isinstance(msg, HumanMessage):
            return msg
    return None


# --------------------------------------------------------------------------------------
# Step 4 - Load state
# --------------------------------------------------------------------------------------
async def load_state(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """Start a new turn.

    By the time this node runs, the checkpointer has *already* restored the conversation
    (short-term memory) from AgentCore Memory for this ``thread_id`` + ``actor_id``. This
    node:
      * resets the per-turn fields so nothing leaks from the previous turn,
      * snapshots usage counters so per-turn budgets can be computed,
      * loads long-term facts (AgentCore Memory long-term records) relevant to the question.

    Example long-term fact: "User prefers answers referencing the A320 AMM, not the CMM."
    Failure mode: if long-term memory is slow or down, the turn continues without it.
    """
    human = _latest_human(state)
    question = str(human.content) if human else ""
    usage = state.get("usage") or Usage()

    facts: list[str] = []
    if runtime.store is not None and question:
        try:
            items = await runtime.store.asearch(
                ("facts", runtime.context.user.user_id), query=question, limit=5
            )
            facts = [str(i.value.get("content", i.value)) for i in items]
        except Exception:  # memory is an enhancement, never a hard dependency
            logger.warning("long_term_memory_unavailable", exc_info=True)

    return {
        "turn_id": str(uuid.uuid4()),
        "question": question,
        "long_term_facts": facts,
        "blocked": False,
        "block_reason": None,
        "citations": [],
        "pending_actions": [],
        "approval": None,
        "validation": Validation(),
        "final_answer": "",
        "turn_start_cost_usd": usage.cost_usd,
        "turn_start_tool_steps": usage.tool_steps,
    }


# --------------------------------------------------------------------------------------
# Step 5 - Input guard
# --------------------------------------------------------------------------------------
async def input_guard(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """Mask PII, score prompt injection, then ask Bedrock Guardrails.

    The masked text *replaces* the original message in state (same message id), so PII is
    never persisted to AgentCore Memory nor sent to the model.
    """
    human = _latest_human(state)
    if human is None:
        return {"blocked": True, "block_reason": "empty request"}

    masked = mask_pii(str(human.content))
    updates: dict = {"question": masked.text}
    if masked.found:
        updates["messages"] = [HumanMessage(content=masked.text, id=human.id)]
        logger.info("pii_masked", extra={"entities": masked.found})

    score = injection_score(masked.text)
    if score >= INJECTION_BLOCK_THRESHOLD:
        return {**updates, "blocked": True, "block_reason": "prompt_injection_heuristic"}

    verdict = await asyncio.to_thread(runtime.context.guardrail.check_input, masked.text)
    if verdict.blocked:
        return {**updates, "blocked": True, "block_reason": ",".join(verdict.reasons) or "guardrail"}
    return {**updates, "blocked": False}


# --------------------------------------------------------------------------------------
# Step 6 - Router
# --------------------------------------------------------------------------------------
class RouteDecision(BaseModel):
    intent: Intent
    needs_retrieval: bool = Field(description="True if manual/SOP text is needed")
    complexity: Literal["simple", "complex"]


_ACTION_WORDS = ("raise", "create", "open a", "reserve", "book", "defer", "update the wo", "add a note")
_DATA_WORDS = ("status", "open defect", "history", "availability", "where is", "how many", "work order")


def _rule_based_route(question: str) -> RouteDecision:
    """Deterministic fallback when the router model is unavailable."""
    q = question.lower()
    if any(w in q for w in _ACTION_WORDS):
        return RouteDecision(intent=Intent.ACTION, needs_retrieval=True, complexity="complex")
    if any(w in q for w in _DATA_WORDS):
        return RouteDecision(intent=Intent.DATA_LOOKUP, needs_retrieval=False, complexity="simple")
    return RouteDecision(intent=Intent.KNOWLEDGE, needs_retrieval=True, complexity="complex")


async def router(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """Classify intent with the *small* model and choose the model tier.

    Example decisions:
      "What does MEL 21-51-01 say about pack inop?"     -> knowledge, retrieval, simple -> SMALL
      "List open defects on VT-EXA"                      -> data_lookup, no retrieval     -> SMALL
      "Raise an AOG WO for VT-EXA brake 3 per AMM"       -> action, retrieval, complex    -> LARGE
    """
    ctx = runtime.context
    prompt = load_prompt("router", ctx.cfg.prompt_version).format(question=state["question"])
    usage = Usage()
    try:
        structured = ctx.router_llm.with_structured_output(RouteDecision, include_raw=True)
        out = await structured.ainvoke(prompt)
        decision = out["parsed"] or _rule_based_route(state["question"])
        if out.get("raw") is not None:
            usage = usage_from(out["raw"], ctx.router_model_id)
    except Exception:
        logger.warning("router_model_failed_using_rules", exc_info=True)
        decision = _rule_based_route(state["question"])

    tier = (
        ModelTier.LARGE
        if decision.complexity == "complex" or decision.intent is Intent.ACTION
        else ModelTier.SMALL
    )
    logger.info("routed", extra={"intent": decision.intent, "tier": tier, "rag": decision.needs_retrieval})
    return {
        "intent": decision.intent,
        "needs_retrieval": decision.needs_retrieval,
        "model_tier": tier,
        "usage": usage,
    }


# --------------------------------------------------------------------------------------
# Step 7 - Retrieve (RAG)
# --------------------------------------------------------------------------------------
async def retrieve(state: AgentState, runtime: Runtime[AgentContext]) -> dict:
    """Hybrid search + rerank in Bedrock Knowledge Bases, filtered to the user's tenant/fleets.

    Runs the blocking boto3 call in a worker thread so the event loop keeps serving the
    token stream of other sessions on the same microVM.
    """
    ctx = runtime.context
    try:
        citations = await asyncio.to_thread(
            ctx.retriever.retrieve,
            state["question"],
            ctx.user,
            top_k=ctx.cfg.retrieval_top_k,
            rerank_top_n=ctx.cfg.rerank_top_n,
        )
    except Exception:
        logger.exception("retrieval_failed")
        citations = []  # the answer will say sources were unavailable; validate() enforces it
    return {"citations": citations}
