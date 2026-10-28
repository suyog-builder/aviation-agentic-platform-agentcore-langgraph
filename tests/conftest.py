"""Test doubles. The full graph runs with no AWS account and no model calls."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import boto3
import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from moto import mock_aws

from flightops_agent.approvals import ApprovalRepository
from flightops_agent.config import AgentConfig
from flightops_agent.context import AgentContext
from flightops_agent.graph import build_graph
from flightops_agent.guards import GuardrailResult
from flightops_agent.nodes.understand import RouteDecision
from flightops_agent.serde import make_serializer
from flightops_agent.state import Citation, Intent, UserContext

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")  # fail tests on unregistered types
os.environ.setdefault("POWERTOOLS_TRACE_DISABLED", "1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")


class ScriptedChat(BaseChatModel):
    """Returns scripted AIMessages. ``script`` gets (messages, tools_bound) and returns a message."""

    script: Callable[[list[BaseMessage], bool], AIMessage]
    tools_bound: bool = False
    calls: list[bool] = []  # noqa: RUF012 - pydantic field, copied per instance

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any):  # type: ignore[override]
        return self.model_copy(update={"tools_bound": bool(tools)})

    def _generate(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any
    ) -> ChatResult:
        self.calls.append(self.tools_bound)
        msg = self.script(messages, self.tools_bound)
        msg.usage_metadata = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}
        return ChatResult(generations=[ChatGeneration(message=msg)])


class ScriptedRouter(BaseChatModel):
    decision: RouteDecision | None = None
    fail: bool = False

    @property
    def _llm_type(self) -> str:
        return "scripted-router"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # pragma: no cover
        raise NotImplementedError

    def with_structured_output(self, schema, *, include_raw: bool = False, **kwargs):  # type: ignore[override]
        def _run(_: Any) -> dict[str, Any]:
            if self.fail:
                raise RuntimeError("router model throttled")
            raw = AIMessage(
                content="", usage_metadata={"input_tokens": 300, "output_tokens": 20, "total_tokens": 320}
            )
            return {"parsed": self.decision, "raw": raw, "parsing_error": None}

        return RunnableLambda(_run)


@dataclass
class FakeGuardrail:
    block_input: bool = False
    grounding_score: float = 0.92
    output_checks: int = 0

    def check_input(self, text: str) -> GuardrailResult:
        if self.block_input:
            return GuardrailResult(
                action="GUARDRAIL_INTERVENED", output_text=None, reasons=["content:PROMPT_ATTACK"]
            )
        return GuardrailResult(action="NONE", output_text=None)

    def check_output(self, answer: str, sources: list[str], query: str) -> GuardrailResult:
        self.output_checks += 1
        return GuardrailResult(action="NONE", output_text=None, grounding_score=self.grounding_score)


@dataclass
class FakeRetriever:
    citations: list[Citation] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)

    def retrieve(self, query, user, *, top_k=20, rerank_top_n=6, min_score=0.0, doc_types=None):
        self.queries.append(query)
        return list(self.citations)


MEL_CITATION = Citation(
    source_id="S1",
    title="MEL A320 ATA 21-51-01 Air Conditioning Pack",
    uri="s3://example-docs/example-air/mel/a320/21-51-01.pdf",
    excerpt="21-51-01 Air Conditioning Pack. Repair category C. One may be inoperative provided "
    "flight is conducted at or below FL310 and (O) procedure is followed.",
    score=0.91,
    metadata={"doc_type": "MEL", "ata_chapter": "21", "revision": "47"},
)


@dataclass
class ToolLog:
    calls: list[tuple[str, dict]] = field(default_factory=list)


def make_tools(log: ToolLog) -> list[StructuredTool]:
    def list_open_defects(aircraft_reg: str) -> str:
        log.calls.append(("MaintenanceData___list_open_defects", {"aircraft_reg": aircraft_reg}))
        return (
            '[{"defect_id":"D-88213","ata":"21-51",'
            '"text":"Pack 1 inop, MEL 21-51-01 applied","due":"2026-11-02"}]'
        )

    def create_work_order(aircraft_reg: str, title: str, priority: str) -> str:
        log.calls.append(("Ticketing___create_work_order", {"aircraft_reg": aircraft_reg, "title": title}))
        return '{"work_order_id":"WO-2026-104233","status":"OPEN"}'

    def reserve_part(part_number: str, quantity: int, station: str) -> str:
        log.calls.append(("PartnerOps___reserve_part", {"part_number": part_number}))
        return '{"reservation":"R-5531","eta_hours":6}'

    return [
        StructuredTool.from_function(
            list_open_defects,
            name="MaintenanceData___list_open_defects",
            description="List open defects for an aircraft registration",
        ),
        StructuredTool.from_function(
            create_work_order,
            name="Ticketing___create_work_order",
            description="Create a maintenance work order",
        ),
        StructuredTool.from_function(
            reserve_part, name="PartnerOps___reserve_part", description="Reserve a spare part at a station"
        ),
    ]


@pytest.fixture
def user() -> UserContext:
    return UserContext(
        user_id="u-4821",
        tenant_id="example-air",
        roles=["mx_controller"],
        station="BLR",
        fleets=["A20N"],
        bearer_token="test-token",
    )


@pytest.fixture
def graph():
    return build_graph(checkpointer=InMemorySaver(serde=make_serializer()), store=InMemoryStore())


@pytest.fixture
def approvals_table():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        ddb.create_table(
            TableName="flightops-approvals",
            KeySchema=[{"AttributeName": "approval_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "approval_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield ApprovalRepository("flightops-approvals", "us-east-1", resource=ddb)


def make_context(
    user: UserContext,
    script: Callable[[list[BaseMessage], bool], AIMessage],
    *,
    route: RouteDecision | None = None,
    router_fail: bool = False,
    guardrail: FakeGuardrail | None = None,
    retriever: FakeRetriever | None = None,
    tools: list[StructuredTool] | None = None,
    cfg: AgentConfig | None = None,
) -> AgentContext:
    llm = ScriptedChat(script=script, calls=[])
    return AgentContext(
        user=user,
        cfg=cfg or AgentConfig(),
        router_llm=ScriptedRouter(
            decision=route
            or RouteDecision(intent=Intent.KNOWLEDGE, needs_retrieval=True, complexity="simple"),
            fail=router_fail,
        ),
        small_llm=llm,
        reasoning_llm=llm,
        guardrail=guardrail or FakeGuardrail(),
        retriever=retriever or FakeRetriever(citations=[MEL_CITATION]),
        router_model_id="us.anthropic.claude-haiku-test",
        reasoning_model_id="us.anthropic.claude-sonnet-test",
        tools=tools or [],
    )
