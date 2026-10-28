# Design decisions, security, resilience, cost

## 1. Requirement

| Need | Target |
|---|---|
| Users | ~2,000 maintenance, engineering and flight-ops staff across 3 time zones |
| Load | ~40,000 turns/day, peak 15 turns/s during shift changes |
| Latency | first status < 1 s; simple answer < 6 s p95; tool-heavy answer < 30 s p95 |
| Safety | every write approved by a human; answers grounded and cited; no PII in models or logs |
| Availability | 99.9% in-region; regional failover RTO 1 h / RPO 15 min (targets, verify in a game day) |
| Audit | who asked, who approved, what was written, from which sources, kept 2 years |

## 2. Why this architecture

**AgentCore Runtime instead of ECS/Fargate or Lambda.**
Each session gets its own microVM, so one user's in-memory data can never leak into another's
process. Sessions can run long (multi-step tool use, waiting on approvals), JWT inbound auth is
built in, and there is no cluster, AMI or autoscaling policy to own. Lambda's 15-minute limit and
lack of session affinity make it a poor host for stateful agents; ECS works but means running
session routing and isolation yourself.

**LangGraph explicit graph instead of a free-form agent loop.**
Guarding, routing, validation and approval are *nodes*, not hopes in a prompt. Conditional edges
make the control flow reviewable in a pull request, loops are bounded in code, and `interrupt()` +
checkpointer gives durable pause/resume for approvals that take hours.

**AgentCore Gateway + Policy instead of tools coded into the agent.**
The agent sees one MCP endpoint. Backends are added as targets without redeploying the agent, the
agent never holds database or partner credentials (Identity brokers them), and Cedar policy
enforces permissions *outside the model*. A prompt-injected model can ask for anything; the Gateway
still says no.

**Two independent controls for writes.** `interrupt()` in the graph (good UX: user and approver see
exactly what will happen) **and** Cedar at the Gateway (hard guarantee). Either alone is weaker.

**Small model first.** The router and simple look-ups run on a Haiku-class model; only complex or
action turns use the large model. Cross-region inference profiles absorb regional throttling, and a
different-family fallback model covers a model outage.

## 3. Security

| Threat | Control | Where |
|---|---|---|
| Stolen or forged token | JWT verified at WebSocket authorizer, per message, by AgentCore Runtime, and by Gateway | `services/common/auth.py`, Runtime/Gateway authorizers |
| Session hijack by guessed id | session id prefixed with hash of the user id; checkpoints keyed by `actor_id` | `agent_api/handler.py::ensure_session` |
| Prompt injection (user or document) | heuristics + Guardrails prompt-attack filter; tools behind Cedar; writes need approval | `guards.py`, `tool_access.cedar` |
| Model invents facts | grounding check + citation integrity; ungrounded drafts replaced before display/storage | `nodes/act.py::validate` |
| Client forges an approval | resume reads decision from DynamoDB, checks session + requester; client payload ignored | `approvals.py::resolve_for_resume` |
| Self-approval of risky action | four-eyes rule for high-risk tools; approver role + tenant checked | `human_approval`, `decision_callback` |
| Double-click / retries create duplicates | conditional writes for decisions; Powertools idempotency for ticket creation | `approvals.py`, `ticketing_api` |
| SQL injection via tool args | Pydantic validation, parameterised SQL, read-only role, statement timeout | `maintenance_data_api` |
| Cross-tenant data access | KB metadata filter on `tenant_id`; one data API per operator cell; tenant never model-supplied | `retrieval.py`, `maintenance_data_api` |
| PII leakage | regex masking before storage and model calls; Guardrails PII anonymisation; no tokens in logs | `guards.py` |
| Malicious checkpoint content | allow-listed msgpack types only | `serde.py` |
| Network exfiltration | VPC endpoints; Code Interpreter in sandbox mode; Browser allow-list | deployment |
| Secrets exposure | Secrets Manager with rotation; AgentCore Identity token vault; nothing in env vars | Lambdas, Identity |

IAM: one role per Lambda with only its table/secret/state machine; the Runtime role can call Bedrock
(specific model ARNs and the guardrail), AgentCore Memory, the Knowledge Base, AppConfig and read the
approvals table, nothing else.

## 4. Failure scenarios and resiliency

| Failure | Effect | Behaviour |
|---|---|---|
| Bedrock throttling in us-east-1 | slower calls | adaptive retries (4 attempts), cross-region inference profile reroutes |
| Primary model outage | errors | `with_fallbacks` to different model family; AppConfig flip in < 1 min |
| Router model fails | none visible | deterministic rule router, biased to retrieval + large model |
| Knowledge Base down | no sources | answer refuses to give uncited technical data; lists nothing; alarm |
| Guardrails down | turn fails closed | user sees retry message; alarm (safety > availability) |
| Long-term memory down | less personal answers | skipped with warning |
| Tool backend slow | tool timeout 25 s | model gets error ToolMessage and explains or tries another tool |
| Approver never responds | session paused | 4 h timeout -> EXPIRED -> treated as rejected |
| User closes tab during approval | none | state in AgentCore Memory; client resumes later with approval id |
| Agent API Lambda cold start | +300-800 ms | provisioned concurrency on the `ask` route at shift peaks |
| Duplicate tool call after retry | none | idempotency key on ticket creation returns the original WO |

## 5. Disaster recovery

- **Pattern:** warm standby in us-west-2, deployed from the same Terraform with a region variable.
  Lambdas, API Gateway, Step Functions, Runtime and Gateway exist and are healthy but idle.
- **Data:** DynamoDB global tables (quotas, approvals, idempotency); S3 CRR for the document lake;
  Knowledge Base rebuilt in the standby by the ingestion pipeline (vector index is derived data, not
  replicated); Secrets Manager replica secrets; AppConfig deployed to both regions.
- **Failover:** Route 53 health check on the regional API endpoint fails over DNS. Cognito user pool
  is regional, so use a second pool federated with the same Entra ID app (users simply re-sign in).
- **Known gap:** AgentCore Memory is regional. Open conversations and paused approvals lose context
  on failover. Pending approvals stay in the DynamoDB global table, so the audit trail survives,
  and the requester re-asks in a new session.
- **RTO 1 h / RPO 15 min are targets.** Prove them with a quarterly game day: block us-east-1 Bedrock
  endpoints with an SCP in a test account and measure.

## 6. Scalability

- AgentCore Runtime scales sessions horizontally (microVM per session); no capacity planning beyond
  service quotas.
- Bedrock is the real limit: request on-demand quota increases for tokens/min per model; use
  cross-region profiles; consider provisioned throughput only when sustained load is predictable.
- API Gateway WebSocket: default 500 new connections/s per account per region; plenty here.
- DynamoDB on-demand; the quota table is keyed by user/day, so no hot partitions.
- Gateway Lambda targets: reserved concurrency per target so a slow backend cannot starve the others,
  and a DB connection cap (`max_size=2` per Lambda, plus PgBouncer if needed).

## 7. Cost model (estimate)

**Assumptions** (state yours and re-run): 40,000 turns/day; 60% simple turns on the small model,
40% complex turns averaging 2 large-model calls; prices are on-demand list prices used in `llm.py`
(Haiku-class $1 / $5, Sonnet-class $3 / $15 per million input/output tokens). Check the Bedrock
pricing page for your region and date.

| Item | Per turn | Per day | Per month |
|---|---|---|---|
| Router (600 in / 30 out, small) | $0.00075 | $30 | ~$900 |
| Simple answer (4k in / 400 out, small), 60% | $0.006 | $144 | ~$4,300 |
| Complex answer (2 x 8k in / 600 out, large), 40% | $0.066 | $1,056 | ~$31,700 |
| **Models total** | | **~$1,230** | **~$37,000** |

Guardrails, Knowledge Base queries, AgentCore Runtime/Memory/Gateway, OpenSearch Serverless and
Lambda are additional; price them in the AWS Pricing Calculator for your volumes.

**Biggest levers, in order:**
1. **Prompt caching** for the static system prompt and tool schemas (large share of input tokens).
2. **Raise the small-model share**: tune the router on real traffic; every 10% of turns moved saves ~$7k/month here.
3. **Semantic cache** for repeated knowledge questions (MEL/AMM look-ups repeat a lot across shifts).
4. **Fewer retrieved tokens**: rerank to 4-6 chunks, ~500-token chunks.
5. **Hard caps** already in place: 8 tool steps, $0.50/turn, 200k tokens/session, 300 turns/user/day.

## 8. Trade-offs

| Choice | Benefit | Cost |
|---|---|---|
| Stream answer only after validation | never show unverified technical data | +1-2 s to first word |
| Fail closed when Guardrails is down | no unguarded answers | lower availability |
| Human approval for all writes | safety, audit | slower actions; approvers need to be on shift |
| Tenant-per-cell data APIs | strong isolation, simple SQL | more deployments to run |
| AgentCore managed services | less to operate | regional service limits, newer APIs, less portability |
| No Memory replication | simpler | open sessions lost on regional failover |

## 9. What to avoid

- Letting the model supply tenant ids, user ids or approval decisions as tool arguments.
- Raw token streaming for technical answers.
- Unbounded ReAct loops; always cap steps *and* cost.
- One giant "do everything" tool. Small, typed tools with clear read/write classification.
- Storing tokens or PII in checkpoints or logs.
- Treating prompt instructions ("never write without confirmation") as a security control.
