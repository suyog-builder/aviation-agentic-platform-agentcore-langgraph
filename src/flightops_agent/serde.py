"""Checkpoint serializer with an explicit allow-list.

LangGraph checkpoints are msgpack. Deserialising arbitrary classes from storage is a code
execution risk if the store is ever tampered with, so LangGraph is moving to block
unregistered types. We register exactly the state classes this graph persists - nothing
else can be revived from AgentCore Memory.
"""

from __future__ import annotations

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

_STATE_TYPES = (
    "Intent",
    "ModelTier",
    "Citation",
    "PendingAction",
    "ApprovalDecision",
    "Usage",
    "Validation",
)

ALLOWED_MSGPACK_MODULES = [("flightops_agent.state", name) for name in _STATE_TYPES]


def make_serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=ALLOWED_MSGPACK_MODULES)
