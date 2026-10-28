"""Versioned prompts.

Prompts are code: they live in Git, are reviewed in pull requests, and are selected at
runtime by ``AgentConfig.prompt_version`` (AppConfig). Rolling back a bad prompt is an
AppConfig change, not a redeploy.
"""

from __future__ import annotations

from functools import lru_cache
from importlib import resources


@lru_cache(maxsize=32)
def load_prompt(name: str, version: str) -> str:
    return resources.files(__package__).joinpath(f"{name}_{version}.md").read_text(encoding="utf-8")
