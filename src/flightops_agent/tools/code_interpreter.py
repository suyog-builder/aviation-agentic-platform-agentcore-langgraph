"""AgentCore Code Interpreter as a LangChain tool (diagram: "Code Interpreter - sandboxed Python, no egress").

Used when the model must *compute* rather than recall: reliability statistics, trend lines,
unit conversions, date arithmetic on intervals. Running that arithmetic in a sandbox gives
exact results instead of LLM "mental maths", and the sandbox is created in SANDBOX network
mode so code cannot reach the internet or internal systems.

Example: after ``MaintenanceData___get_component_history`` returns 14 removal events for an
APU starter, the model calls ``CodeInterpreter___run_python`` with a pandas snippet that
computes Mean Time Between Unscheduled Removals (MTBUR) per tail and returns a small table.
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

MAX_OUTPUT_CHARS = 8000


class RunPython(BaseModel):
    code: str = Field(
        description="Self-contained Python 3 code. Print the final result. pandas/numpy available."
    )


def _collect(result: dict[str, Any]) -> str:
    parts: list[str] = []
    for event in result.get("stream", []):
        for item in (event.get("result") or {}).get("content", []):
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
    return "".join(parts)[:MAX_OUTPUT_CHARS] or "(no output)"


def make_code_interpreter_tool(region: str, identifier: str | None = None) -> StructuredTool:
    """One interpreter session per agent turn; sessions are stopped to avoid idle cost."""

    def _run(code: str) -> str:
        from bedrock_agentcore.tools.code_interpreter_client import code_session

        with code_session(region, identifier=identifier) as ci:
            return _collect(ci.execute_code(code, language="python", clear_context=True))

    async def _arun(code: str) -> str:
        return await asyncio.to_thread(_run, code)

    return StructuredTool.from_function(
        func=_run,
        coroutine=_arun,
        name="CodeInterpreter___run_python",
        description="Run Python in an isolated sandbox for exact calculations on data from other tools.",
        args_schema=RunPython,
    )
