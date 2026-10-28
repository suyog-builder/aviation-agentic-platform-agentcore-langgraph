"""Run the real LangGraph graph locally, offline, on three aviation scenarios.

No AWS account or model access needed: Bedrock models, Guardrails, Knowledge Bases and the
Gateway tools are replaced with deterministic in-process doubles that return synthetic
data. Everything else - nodes, routing, checkpointing, interrupt/resume, validation - is
the production code.

    python -m examples.local_demo

Scenarios
  1. Knowledge: "Can VT-EXA dispatch with pack 1 inoperative?"  -> RAG + citation
  2. Data:      "List open defects on VT-EXA"                    -> read tool, no approval
  3. Action:    "Raise an AOG work order for VT-EXB brake 3"     -> pauses for approval,
                then resumes after a duty manager approves
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import boto3
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from moto import mock_aws

from flightops_agent.approvals import ApprovalRecord, ApprovalRepository
from flightops_agent.config import AgentConfig
from flightops_agent.context import AgentContext
from flightops_agent.graph import build_graph
from flightops_agent.guards import GuardrailResult
from flightops_agent.nodes.understand import RouteDecision
from flightops_agent.runtime_app import run_turn
from flightops_agent.serde import make_serializer
from flightops_agent.state import Citation, Intent, UserContext

# ------------------------------------------------------------------ synthetic data
DOCS = [
    Citation(
        source_id="S1",
        title="MEL A320neo 21-51-01 Air Conditioning Pack (synthetic)",
        uri="s3://example-docs/example-air/mel/a20n/21-51-01.pdf",
        excerpt="21-51-01 Air Conditioning Pack. Category C. Installed 2, required 1. One may be "
        "inoperative provided flight is conducted at or below FL310 and the (O) procedure is applied.",
        score=0.91,
        metadata={"doc_type": "MEL", "ata_chapter": "21", "revision": "47"},
    )
]
DEFECTS = {
    "VT-EXA": [{"defect_id": "D-88213", "ata": "21", "text": "Pack 1 inop", "mel": "21-51-01", "due": "+8d"}]
}


def tools() -> list[StructuredTool]:
    def list_open_defects(aircraft_reg: str) -> str:
        return json.dumps({"aircraft_reg": aircraft_reg, "open_defects": DEFECTS.get(aircraft_reg, [])})

    def create_work_order(aircraft_reg: str, title: str, priority: str) -> str:
        return json.dumps({"work_order_id": "WO0104233", "status": "OPEN", "priority": priority})

    return [
        StructuredTool.from_function(
            list_open_defects,
            name="MaintenanceData___list_open_defects",
            description="Open defects for an aircraft",
        ),
        StructuredTool.from_function(
            create_work_order, name="Ticketing___create_work_order", description="Create a work order"
        ),
    ]


# ------------------------------------------------------------------ offline doubles
class OfflineModel(BaseChatModel):
    """Plays the role of Claude on Bedrock with simple, deterministic rules."""

    tools_bound: bool = False

    @property
    def _llm_type(self) -> str:
        return "offline"

    def bind_tools(self, tools, **kwargs):  # type: ignore[override]
        return self.model_copy(update={"tools_bound": bool(tools)})

    def with_structured_output(self, schema, *, include_raw=False, **kwargs):  # type: ignore[override]
        def route(prompt: Any) -> dict[str, Any]:
            q = str(prompt).rsplit("Request:", 1)[-1].lower()  # classify the question, not the prompt
            if "raise" in q or "work order" in q:
                d = RouteDecision(intent=Intent.ACTION, needs_retrieval=False, complexity="complex")
            elif "defect" in q:
                d = RouteDecision(intent=Intent.DATA_LOOKUP, needs_retrieval=False, complexity="simple")
            else:
                d = RouteDecision(intent=Intent.KNOWLEDGE, needs_retrieval=True, complexity="simple")
            return {
                "parsed": d,
                "raw": AIMessage(
                    content="", usage_metadata={"input_tokens": 250, "output_tokens": 15, "total_tokens": 265}
                ),
            }

        return RunnableLambda(route)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        question = next(str(m.content) for m in reversed(messages) if isinstance(m, HumanMessage)).lower()
        tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
        if "defect" in question and not tool_msgs and self.tools_bound:
            msg = AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "t1",
                        "name": "MaintenanceData___list_open_defects",
                        "args": {"aircraft_reg": "VT-EXA"},
                    }
                ],
            )
        elif "work order" in question and not tool_msgs and self.tools_bound:
            msg = AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "w1",
                        "name": "Ticketing___create_work_order",
                        "args": {
                            "aircraft_reg": "VT-EXB",
                            "title": "Brake #3 wear pin flush - replace brake",
                            "priority": "AOG",
                        },
                    }
                ],
            )
        elif tool_msgs:
            msg = AIMessage(
                content=f"Done. System response: {tool_msgs[-1].content} [T:{tool_msgs[-1].name}]"
            )
        else:
            msg = AIMessage(
                content="One air conditioning pack may be inoperative (MEL 21-51-01, category C) "
                "provided the flight stays at or below FL310 and the (O) procedure is applied [S1]. "
                "Dispatch decision rests with certifying staff."
            )
        msg.usage_metadata = {"input_tokens": 1800, "output_tokens": 120, "total_tokens": 1920}
        return ChatResult(generations=[ChatGeneration(message=msg)])


class OfflineGuardrail:
    def check_input(self, text: str) -> GuardrailResult:
        return GuardrailResult(action="NONE", output_text=None)

    def check_output(self, answer: str, sources: list[str], query: str) -> GuardrailResult:
        return GuardrailResult(action="NONE", output_text=None, grounding_score=0.93)


class OfflineRetriever:
    def retrieve(self, query, user, **kwargs):
        return list(DOCS)


# ------------------------------------------------------------------ demo
def show(event: dict[str, Any]) -> None:
    if event["type"] == "answer_delta":
        print(event["text"], end="", flush=True)
    elif event["type"] == "done":
        print(
            f"\n  [done] cost=${event['usage']['cost_usd']:.4f} tool_steps={event['usage']['tool_steps']} "
            f"grounded={event['validation']['grounded']}"
        )
    elif event["type"] != "citations":
        print(f"  [{event['type']}] {event.get('label') or event.get('actions') or event.get('message', '')}")


async def main() -> None:
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        ddb.create_table(
            TableName="approvals",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "approval_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "approval_id", "AttributeType": "S"}],
        )
        approvals = ApprovalRepository("approvals", "us-east-1", resource=ddb)

        user = UserContext(
            user_id="u-4821", tenant_id="example-air", roles=["mx_controller"], station="BLR", fleets=["A20N"]
        )
        model = OfflineModel()
        ctx = AgentContext(
            user=user,
            cfg=AgentConfig(),
            router_llm=model,
            small_llm=model,
            reasoning_llm=model,
            guardrail=OfflineGuardrail(),
            retriever=OfflineRetriever(),
            router_model_id="haiku",
            reasoning_model_id="sonnet",
            tools=tools(),
        )
        graph = build_graph(InMemorySaver(serde=make_serializer()), InMemoryStore())

        for i, prompt in enumerate(
            ["Can VT-EXA dispatch with pack 1 inoperative?", "List open defects on VT-EXA"]
        ):
            print(f"\n=== Scenario {i + 1}: {prompt}")
            async for ev in run_turn(graph, {"prompt": prompt}, f"demo-session-{i}", ctx, approvals):
                show(ev)

        print("\n=== Scenario 3: Raise an AOG work order for VT-EXB brake 3")
        async for ev in run_turn(
            graph, {"prompt": "Raise an AOG work order for VT-EXB brake 3"}, "demo-3", ctx, approvals
        ):
            show(ev)
        print("  ... duty manager u-1093 approves in Teams ...")
        approvals.create(
            ApprovalRecord(
                approval_id="apr-demo",
                session_id="demo-3",
                requested_by=user.user_id,
                tenant_id=user.tenant_id,
                tool_call_ids=["w1"],
                summary="Create WO VT-EXB",
            )
        )
        approvals.decide("apr-demo", approved=True, approver="u-1093", comment="Spare brake in BOM stores")
        async for ev in run_turn(graph, {"resume": {"approval_id": "apr-demo"}}, "demo-3", ctx, approvals):
            show(ev)


if __name__ == "__main__":
    asyncio.run(main())
