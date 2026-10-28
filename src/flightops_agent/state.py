"""LangGraph state and per-request context.

Two kinds of data flow through the graph:

* ``AgentState`` is *checkpointed*: it is saved to AgentCore Memory after every node, so a
  session can pause for human approval (minutes or hours) and resume on a different
  microVM with the exact same state.
* ``UserContext`` is *request-scoped* and never checkpointed. It carries identity claims
  that came from the verified JWT. Keeping identity out of the checkpoint means a resumed
  session always re-uses the identity of whoever is calling now, not whoever started it.

Example: a maintenance controller at BLR asks "Can VT-EXA dispatch with the left pack
inoperative?". ``UserContext.roles = ["mx_controller"]``, ``UserContext.station = "BLR"``;
the state accumulates the retrieved MEL item, the tool results for the aircraft's open
defects, and finally the grounded answer with citations.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field


class Intent(StrEnum):
    KNOWLEDGE = "knowledge_question"  # answer from manuals / bulletins / SOPs
    DATA_LOOKUP = "data_lookup"  # read-only query against operational systems
    ACTION = "action_request"  # needs a write (raise a work order, defer a defect)
    SMALL_TALK = "small_talk"
    OUT_OF_SCOPE = "out_of_scope"


class ModelTier(StrEnum):
    SMALL = "small"
    LARGE = "large"


class UserContext(BaseModel):
    """Verified identity of the caller (from the Cognito JWT, re-validated by AgentCore)."""

    user_id: str
    tenant_id: str = Field(description="Airline / operator id. Used for data isolation filters.")
    roles: list[str] = Field(default_factory=list)
    station: str | None = Field(default=None, description="Home base IATA code, e.g. BLR")
    fleets: list[str] = Field(default_factory=list, description="Fleet types the user is rated on")
    bearer_token: str | None = Field(default=None, repr=False, exclude=True)

    def has_role(self, role: str) -> bool:
        return role in self.roles


class Citation(BaseModel):
    source_id: str
    title: str
    uri: str
    excerpt: str
    score: float
    metadata: dict[str, Any] = Field(default_factory=dict)


class PendingAction(BaseModel):
    """A write tool call that is waiting for a human decision."""

    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]
    summary: str
    risk: str = "medium"


class ApprovalDecision(BaseModel):
    approved: bool
    approver: str
    comment: str = ""


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    tool_steps: int = 0


class Validation(BaseModel):
    grounded: bool = True
    grounding_score: float | None = None
    citations_valid: bool = True
    within_budget: bool = True
    reasons: list[str] = Field(default_factory=list)


def _merge_usage(left: Usage | None, right: Usage | None) -> Usage:
    """Reducer: usage from every node is summed, never overwritten."""
    left = left or Usage()
    if right is None:
        return left
    return Usage(
        input_tokens=left.input_tokens + right.input_tokens,
        output_tokens=left.output_tokens + right.output_tokens,
        cost_usd=round(left.cost_usd + right.cost_usd, 6),
        tool_steps=left.tool_steps + right.tool_steps,
    )


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    turn_id: str
    question: str  # the latest user question, PII-masked
    long_term_facts: list[str]
    blocked: bool
    block_reason: str | None
    intent: Intent
    model_tier: ModelTier
    needs_retrieval: bool
    citations: list[Citation]
    pending_actions: list[PendingAction]
    approval: ApprovalDecision | None
    usage: Annotated[Usage, _merge_usage]
    turn_start_cost_usd: float
    turn_start_tool_steps: int
    validation: Validation
    final_answer: str
