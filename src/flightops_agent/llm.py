"""Bedrock model factory.

Design decisions:

* **Small model first.** The router runs on a small, cheap model (Claude Haiku class).
  Only requests that need multi-step reasoning or tool use go to the large model.
  In production this alone cut model spend by roughly half for an ops copilot where
  ~60% of turns are simple look-ups ("What is the MEL category for item 21-51-01?").
* **Cross-region inference profiles** (``us.`` / ``global.`` prefixed model IDs) let Bedrock
  route to another region when the local one is saturated, which removes most
  ``ThrottlingException`` noise without code.
* **Fallback model.** If the primary model is unavailable, ``with_fallbacks`` retries the
  same prompt on a different model family so the user still gets an answer.
* **Adaptive client retries** with a bounded attempt count; never infinite retries inside
  an interactive request.
"""

from __future__ import annotations

from dataclasses import dataclass

from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from langchain_core.language_models import BaseChatModel

from flightops_agent.config import AgentConfig, Settings

# USD per 1M tokens (input, output). Used for budget enforcement only; keep in AppConfig
# in production and refresh from the Bedrock pricing page. Values are examples.
PRICE_PER_MTOK: dict[str, tuple[float, float]] = {
    "haiku": (1.00, 5.00),
    "sonnet": (3.00, 15.00),
    "nova-pro": (0.80, 3.20),
}


def price_for(model_id: str) -> tuple[float, float]:
    for key, price in PRICE_PER_MTOK.items():
        if key in model_id:
            return price
    return PRICE_PER_MTOK["sonnet"]  # unknown model: assume the expensive one


def cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = price_for(model_id)
    return round(input_tokens / 1e6 * pin + output_tokens / 1e6 * pout, 6)


_BOTO_CONFIG = Config(
    retries={"mode": "adaptive", "max_attempts": 4},
    connect_timeout=5,
    read_timeout=120,
    tcp_keepalive=True,
)


def _chat(model_id: str, settings: Settings, *, max_tokens: int, temperature: float) -> ChatBedrockConverse:
    return ChatBedrockConverse(
        model=model_id,
        region_name=settings.aws_region,
        max_tokens=max_tokens,
        temperature=temperature,
        config=_BOTO_CONFIG,
    )


@dataclass(frozen=True)
class ModelSet:
    router: BaseChatModel
    reasoning: BaseChatModel
    fallback: BaseChatModel | None
    router_model_id: str
    reasoning_model_id: str


def build_models(settings: Settings, cfg: AgentConfig) -> ModelSet:
    """Create the router and reasoning models with a cross-family fallback."""
    router = _chat(cfg.router_model_id, settings, max_tokens=512, temperature=0.0)
    primary = _chat(cfg.reasoning_model_id, settings, max_tokens=4096, temperature=0.1)
    fallback = _chat(cfg.fallback_model_id, settings, max_tokens=4096, temperature=0.1)
    # Fallback is attached in nodes/plan_act.py *after* bind_tools(), because a
    # RunnableWithFallbacks no longer exposes bind_tools().
    return ModelSet(
        router=router,
        reasoning=primary,
        fallback=fallback,
        router_model_id=cfg.router_model_id,
        reasoning_model_id=cfg.reasoning_model_id,
    )
