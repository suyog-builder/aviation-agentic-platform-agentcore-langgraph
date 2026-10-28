"""AgentCore Runtime entrypoint (diagram step 3).

AgentCore Runtime runs this container in an isolated microVM *per session*, validates the
caller's JWT (inbound auth: Cognito discovery URL + allowed client ids), and forwards the
``Authorization`` header to us (``requestHeaderAllowlist``). We stream events back as
server-sent events, which the Agent API Lambda relays to the browser over WebSocket.

Request payloads:
    {"prompt": "Can VT-EXA dispatch with pack 1 inop?"}
    {"resume": {"approval_id": "apr_01JB..."}}

Streamed events (one JSON object each):
    {"type": "status", "step": "retrieve"}
    {"type": "approval_required", "actions": [...]}
    {"type": "answer_delta", "text": "..."}
    {"type": "citations", "items": [...]}
    {"type": "done", "usage": {...}, "validation": {...}}

Run locally:  python -m flightops_agent.runtime_app   (serves :8080 /invocations, /ping)
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any

from aws_lambda_powertools import Logger
from bedrock_agentcore.runtime import BedrockAgentCoreApp, RequestContext
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from flightops_agent.approvals import ApprovalError, ApprovalRepository
from flightops_agent.config import AgentConfig, Settings, get_settings, load_agent_config
from flightops_agent.context import AgentContext
from flightops_agent.graph import build_graph
from flightops_agent.guards import BedrockGuardrail
from flightops_agent.llm import build_models
from flightops_agent.retrieval import KnowledgeBaseRetriever
from flightops_agent.serde import make_serializer
from flightops_agent.state import UserContext
from flightops_agent.tools.code_interpreter import make_code_interpreter_tool
from flightops_agent.tools.gateway import load_gateway_tools

logger = Logger(service="flightops-copilot")
app = BedrockAgentCoreApp()

STREAM_CHUNK_CHARS = 160
NODE_STATUS = {
    "input_guard": "checking request",
    "router": "understanding request",
    "retrieve": "searching manuals and bulletins",
    "plan_act": "reasoning",
    "execute_tools": "querying systems",
    "validate": "verifying answer against sources",
}


# --------------------------------------------------------------------------------------
# Process-wide singletons (created once per microVM, reused across turns of the session)
# --------------------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _graph():
    from langgraph_checkpoint_aws import AgentCoreMemorySaver, AgentCoreMemoryStore

    s = get_settings()
    checkpointer = AgentCoreMemorySaver(s.memory_id, serde=make_serializer(), region_name=s.aws_region)
    store = AgentCoreMemoryStore(memory_id=s.memory_id, region_name=s.aws_region)
    return build_graph(checkpointer=checkpointer, store=store)


@lru_cache(maxsize=4)
def _models(settings: Settings, router_id: str, reasoning_id: str, fallback_id: str):
    cfg = AgentConfig(
        router_model_id=router_id, reasoning_model_id=reasoning_id, fallback_model_id=fallback_id
    )
    return build_models(settings, cfg)


@lru_cache(maxsize=1)
def _guardrail() -> BedrockGuardrail:
    s = get_settings()
    return BedrockGuardrail(s.guardrail_id, s.guardrail_version, s.aws_region)


@lru_cache(maxsize=1)
def _retriever() -> KnowledgeBaseRetriever:
    s = get_settings()
    return KnowledgeBaseRetriever(s.knowledge_base_id, s.aws_region, s.rerank_model_arn)


@lru_cache(maxsize=1)
def _approvals() -> ApprovalRepository:
    s = get_settings()
    return ApprovalRepository(s.approvals_table, s.aws_region)


# --------------------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------------------
def user_from_headers(headers: dict[str, str] | None) -> UserContext:
    """Build the user from the JWT that AgentCore Runtime has *already verified*.

    Signature, issuer, audience/client id and expiry are validated by the runtime's inbound
    JWT authorizer before our code runs, so here we only decode the claims.
    """
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    auth = headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise PermissionError("missing bearer token")
    token = auth.split(" ", 1)[1]
    payload_b64 = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    return UserContext(
        user_id=claims["sub"],
        tenant_id=claims.get("custom:tenant_id", "unknown"),
        roles=list(claims.get("cognito:groups", [])),
        station=claims.get("custom:station"),
        fleets=[f for f in claims.get("custom:fleets", "").split(",") if f],
        bearer_token=token,
    )


async def _context_for(user: UserContext) -> AgentContext:
    settings = get_settings()
    cfg = load_agent_config(settings)
    models = _models(settings, cfg.router_model_id, cfg.reasoning_model_id, cfg.fallback_model_id)
    tools = await load_gateway_tools(settings.gateway_mcp_url, user.bearer_token or "", cfg)
    if cfg.enable_code_interpreter:
        tools.append(make_code_interpreter_tool(settings.aws_region))
    return AgentContext(
        user=user,
        cfg=cfg,
        router_llm=models.router,
        small_llm=models.router,
        reasoning_llm=models.reasoning,
        fallback_llm=models.fallback,
        guardrail=_guardrail(),
        retriever=_retriever(),
        router_model_id=models.router_model_id,
        reasoning_model_id=models.reasoning_model_id,
        tools=tools,
    )


# --------------------------------------------------------------------------------------
# Streaming turn
# --------------------------------------------------------------------------------------
async def run_turn(
    graph: Any,
    payload: dict[str, Any],
    session_id: str,
    ctx: AgentContext,
    approvals: ApprovalRepository,
) -> AsyncIterator[dict]:
    """Shared by the AgentCore entrypoint and the tests.

    A resume never trusts a decision sent by the client; it is always read from the
    approvals table, which only the approval workflow can write.
    """
    config = {"configurable": {"thread_id": session_id, "actor_id": ctx.user.user_id}}

    if "resume" in payload:
        approval_id = str(payload["resume"].get("approval_id", ""))
        try:
            decision = await asyncio.to_thread(
                approvals.resolve_for_resume, approval_id, session_id=session_id, user_id=ctx.user.user_id
            )
        except ApprovalError as exc:
            yield {"type": "error", "message": str(exc)}
            return
        graph_input: Any = Command(resume=decision)
    else:
        prompt = str(payload.get("prompt", "")).strip()[:8000]
        if not prompt:
            yield {"type": "error", "message": "empty prompt"}
            return
        graph_input = {"messages": [HumanMessage(content=prompt)]}

    async for update in graph.astream(graph_input, config, context=ctx, stream_mode="updates"):
        for node, _ in update.items():
            if node == "__interrupt__":
                intr = update["__interrupt__"][0]
                yield {"type": "approval_required", "session_id": session_id, **intr.value}
                return
            if node in NODE_STATUS:
                yield {"type": "status", "step": node, "label": NODE_STATUS[node]}

    snapshot = await graph.aget_state(config)
    values = snapshot.values
    answer: str = values.get("final_answer", "")
    for i in range(0, len(answer), STREAM_CHUNK_CHARS):
        yield {"type": "answer_delta", "text": answer[i : i + STREAM_CHUNK_CHARS]}
    yield {
        "type": "citations",
        "items": [
            c.model_dump(include={"source_id", "title", "uri", "metadata"})
            for c in values.get("citations", [])
        ],
    }
    usage = values.get("usage")
    validation = values.get("validation")
    yield {
        "type": "done",
        "turn_id": values.get("turn_id"),
        "usage": usage.model_dump() if usage else {},
        "validation": validation.model_dump() if validation else {},
    }


@app.entrypoint
async def invoke(payload: dict[str, Any], context: RequestContext) -> AsyncIterator[dict]:
    try:
        user = user_from_headers(context.request_headers)
    except (PermissionError, KeyError, ValueError):
        yield {"type": "error", "message": "unauthorized"}
        return
    session_id = context.session_id or "local-session"
    logger.append_keys(session_id=session_id, user_id=user.user_id, tenant_id=user.tenant_id)
    ctx = await _context_for(user)
    async for event in run_turn(_graph(), payload, session_id, ctx, _approvals()):
        yield event


if __name__ == "__main__":
    app.run()
