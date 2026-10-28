"""Per-request dependencies, passed to every node through LangGraph ``Runtime.context``.

The compiled graph is built once per runtime process (cheap to reuse, holds the
checkpointer and store). Everything that depends on *who is calling* - the user's
identity and the tools discovered with the user's token - is injected per request here.

The ``Protocol`` ports make every external dependency replaceable in tests, so the whole
graph runs in CI with no AWS account (see tests/).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from flightops_agent.config import AgentConfig
from flightops_agent.guards import GuardrailResult
from flightops_agent.state import Citation, UserContext


class GuardrailPort(Protocol):
    def check_input(self, text: str) -> GuardrailResult: ...

    def check_output(self, answer: str, sources: list[str], query: str) -> GuardrailResult: ...


class RetrieverPort(Protocol):
    def retrieve(
        self,
        query: str,
        user: UserContext,
        *,
        top_k: int = 20,
        rerank_top_n: int = 6,
        min_score: float = 0.0,
        doc_types: list[str] | None = None,
    ) -> list[Citation]: ...


@dataclass
class AgentContext:
    user: UserContext
    cfg: AgentConfig
    router_llm: BaseChatModel
    reasoning_llm: BaseChatModel
    small_llm: BaseChatModel
    guardrail: GuardrailPort
    retriever: RetrieverPort
    router_model_id: str
    reasoning_model_id: str
    fallback_llm: BaseChatModel | None = None
    tools: list[BaseTool] = field(default_factory=list)

    def tool(self, name: str) -> BaseTool | None:
        return next((t for t in self.tools if t.name == name), None)
