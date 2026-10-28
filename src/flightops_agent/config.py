"""Configuration.

Two layers, on purpose:

1. ``Settings`` - static, per-deployment values read once from environment variables
   (ARNs, IDs, region). Changing them means a new deployment.
2. ``AgentConfig`` - hot configuration fetched from AWS AppConfig with a short cache.
   Model IDs, step limits, token budgets and feature flags live here so an on-call
   engineer can switch the reasoning model to the fallback, or lower a budget,
   without redeploying the runtime. AppConfig deployment strategies give canary +
   automatic rollback on a CloudWatch alarm.

Example (aviation): during a Bedrock throttling event in us-east-1 the on-call SRE flips
``reasoning_model_id`` to the cross-region inference profile in AppConfig; every runtime
session picks it up within ``appconfig_max_age_s`` seconds.
"""

from __future__ import annotations

import json
from functools import lru_cache

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Static settings, injected by the deployment (Terraform) as environment variables."""

    model_config = SettingsConfigDict(env_prefix="FLIGHTOPS_", extra="ignore")

    aws_region: str = "us-east-1"
    environment: str = Field(default="dev", pattern="^(dev|uat|prd)$")

    # AgentCore resources
    memory_id: str = "local-memory"
    gateway_mcp_url: str = "http://localhost:8081/mcp"

    # Bedrock resources
    knowledge_base_id: str = "LOCALKB"
    guardrail_id: str = "local-guardrail"
    guardrail_version: str = "DRAFT"
    rerank_model_arn: str = "arn:aws:bedrock:us-east-1::foundation-model/amazon.rerank-v1:0"

    # AppConfig coordinates (hot config). Empty application = use defaults (local dev / tests).
    appconfig_application: str = ""
    appconfig_environment: str = ""
    appconfig_profile: str = "agent-config"
    appconfig_max_age_s: int = 45

    # DynamoDB tables
    quota_table: str = "flightops-quotas"
    approvals_table: str = "flightops-approvals"


class AgentConfig(BaseModel):
    """Hot config. Defaults are safe production defaults; AppConfig overrides them."""

    router_model_id: str = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    reasoning_model_id: str = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    fallback_model_id: str = "us.amazon.nova-pro-v1:0"
    prompt_version: str = "v3"

    max_tool_steps: int = Field(default=8, ge=1, le=20)
    max_session_tokens: int = Field(default=200_000, ge=1_000)
    max_turn_cost_usd: float = Field(default=0.50, gt=0)
    retrieval_top_k: int = Field(default=20, ge=1, le=100)
    rerank_top_n: int = Field(default=6, ge=1, le=20)
    grounding_threshold: float = Field(default=0.75, ge=0, le=1)
    relevance_threshold: float = Field(default=0.6, ge=0, le=1)

    # Feature flags
    enable_browser_tool: bool = False
    enable_code_interpreter: bool = True
    enable_semantic_cache: bool = False


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def load_agent_config(settings: Settings | None = None) -> AgentConfig:
    """Fetch hot config from AppConfig (cached by Powertools), else return defaults.

    Powertools caches the configuration in-process for ``max_age`` seconds, so this is cheap
    to call on every turn and still honours AppConfig rollbacks quickly.
    """
    settings = settings or get_settings()
    if not settings.appconfig_application:
        return AgentConfig()

    from aws_lambda_powertools.utilities.parameters import get_app_config

    raw = get_app_config(
        name=settings.appconfig_profile,
        environment=settings.appconfig_environment,
        application=settings.appconfig_application,
        max_age=settings.appconfig_max_age_s,
    )
    payload = raw.decode() if isinstance(raw, bytes | bytearray) else raw
    data = json.loads(payload) if isinstance(payload, str) else payload
    return AgentConfig.model_validate(data)
