# Operations runbook

## Signals

| Signal | Source | Alarm | First action |
|---|---|---|---|
| Turn error rate | Agent API `Turns` vs `{"type":"error"}` events (EMF + logs) | > 2% for 5 min | check Runtime logs for the failing node (`step` field) |
| p95 turn latency | AgentCore Runtime metrics, X-Ray / ADOT traces | > 30 s for 10 min | look at the slowest span: model, KB, or a tool |
| Bedrock throttles | CloudWatch `ThrottlingException` count | > 50 / 5 min | confirm cross-region profile in AppConfig; request quota increase |
| Ungrounded answers | log `answer_replaced` | > 5% of knowledge turns / hour | check KB ingestion freshness; check retrieval filters |
| Guardrail interventions | log `guardrail_intervened` | sudden spike | possible attack or a bad prompt release; review samples |
| Approvals pending | Step Functions executions running > 2 h | > 10 | page the MCC lead; check Teams webhook delivery |
| Quota rejections | `QuotaRejected` | spike | abuse or a client retry loop |
| Session cost | `SessionCostUSD` | p99 > $2 | inspect long sessions; tighten `max_session_tokens` |
| Tool failures | `ToolFailure` per target | > 5% | backend health; DB connection count; secret rotation |

All logs are structured JSON (Powertools) with `session_id`, `user_id`, `tenant_id`, `turn_id`.
User text is PII-masked before it is logged.

## Common actions (no redeploy)

| Situation | Action |
|---|---|
| Primary model degraded | AppConfig: set `reasoning_model_id` to the fallback; deploy with the *AllAtOnce* strategy |
| Bad prompt release | AppConfig: set `prompt_version` back (e.g. `v2`) |
| Cost spike | AppConfig: lower `max_tool_steps` / `max_turn_cost_usd` |
| Suspected abuse by one user | Cognito: add `suspended=true` claim (Cedar denies every tool) and disable the user |
| Partner API outage | Gateway: disable the `PartnerOps` target; agent will say the tool is unavailable |

## Release process

1. PR: lint, 55 tests (graph, Cedar, Lambdas), offline demo, container build.
2. Deploy to `dev`, run `examples/invoke_runtime.py` smoke prompts plus an evaluation set of ~200
   real (anonymised) questions with expected sources; block if grounded rate drops.
3. `uat` with the maintenance control pilot group for a week.
4. `prd`: new Runtime version behind the `DEFAULT` endpoint; AppConfig canary for config changes.
5. Roll back by pointing the endpoint to the previous Runtime version.
