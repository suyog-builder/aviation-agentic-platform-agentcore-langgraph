# Request flow, step by step

This page follows one real-looking request through the platform. Each step explains **what the
component does**, **why it is there**, **an aviation example**, **where the code is**, and **what
happens when it fails**.

**The running example.** Priya, the night-shift duty maintenance manager at Bengaluru (BLR) for the fictional
operator *Example Air*, types into the web app at 02:10 local time:

> "VT-EXB has a brake 3 wear pin flush with the housing. Raise an AOG work order and tell me the AMM
> task I need."

This one sentence needs everything: identity, safety checks, document search, a live data lookup,
a write to the ticketing system that needs approval, and a cited answer.

---

## Step 1: Sign-in (Users -> Entra ID -> Cognito)

**What it does.** Priya signs in once with corporate SSO and MFA (Microsoft Entra ID). Cognito is
federated with Entra ID over OIDC and issues the tokens the platform trusts. A Cognito
*pre-token-generation* Lambda maps Entra group membership to claims the platform uses:

```json
{ "sub": "u-4821", "cognito:groups": ["duty_manager"], "custom:tenant_id": "example-air",
  "custom:station": "BLR", "custom:fleets": "A20N", "token_use": "access", "client_id": "web" }
```

**Why.** One identity for every hop. AgentCore Runtime, AgentCore Gateway and Cedar policies all read
these same claims, so "who is asking" is never re-derived or guessed downstream.

**Code.** `services/common/auth.py` verifies these tokens (JWKS signature, issuer, `token_use`,
`client_id`, expiry with 30 s skew) wherever a Lambda receives them directly.

**Failure.** Entra ID down: existing tokens keep working until expiry (default 1 h); new sign-ins
fail. Cognito down: same. There is no "fallback login", by design.

---

## Step 2: Edge and API (CloudFront + WAF, Route 53, API Gateway WebSocket)

**What it does.**
- **CloudFront + AWS WAF** serve the web app and terminate TLS close to the user. WAF applies AWS
  managed rule groups, bot control, and a rate rule (for example 300 requests / 5 min per IP).
  No business logic runs at the edge.
- **Route 53 health checks** watch the regional API endpoint; on failure, DNS fails over to the
  us-west-2 standby (see [design-decisions.md](design-decisions.md#disaster-recovery)).
- **API Gateway WebSocket** keeps one connection per browser tab so the agent can stream progress
  and so the approval workflow can *push* "approved" back later. Stage throttling caps burst traffic.

**Why WebSocket and not REST?** A turn with tools can take 20 to 60 seconds and an approval can take
hours. A WebSocket lets the server send status updates and late events without polling.

**Example.** Browsers cannot set an `Authorization` header on a WebSocket upgrade, so the app opens
the socket with `Sec-WebSocket-Protocol: bearer, <jwt>`. The `$connect` Lambda authorizer
(`services/agent_api/handler.py::authorizer`) verifies it. The token is deliberately **not** put in
the query string, because query strings end up in access logs.

**Failure.** WAF blocks: 403 at the edge, nothing reaches AWS compute. API Gateway throttles: 429,
the client backs off with jitter.

---

## Step 3: Agent API Lambda and AgentCore Runtime

**What it does.** For every message (`ask` or `resume`) the Agent API Lambda:

1. **Re-verifies the JWT** carried in the message. Tokens rotate during long sessions, so the token
   from `$connect` is not trusted forever.
2. **Enforces the daily quota** with one atomic DynamoDB `UpdateItem` (`services/agent_api/quota.py`).
   Priya has 300 turns/day; the 301st gets a polite message and costs nothing.
3. **Binds the session to the user.** AgentCore session ids are prefixed with a hash of the user id
   (`ensure_session`), so nobody can route a request into another user's microVM by guessing an id.
4. **Calls AgentCore Runtime over HTTPS with Priya's bearer token** and relays the server-sent events
   to the browser with `post_to_connection`.

**AgentCore Runtime** runs our container (`Dockerfile`, linux/arm64) in an **isolated microVM per
session**. It validates the JWT itself (custom JWT authorizer: Cognito discovery URL + allowed
client ids) and passes the `Authorization` header to our code (`requestHeaderAllowlist`).
`runtime_app.py::user_from_headers` turns the already-verified claims into a `UserContext`.

**AgentCore Identity** is the credential broker: it exchanges the user's identity for downstream
OAuth tokens (step 10) and stores them in its token vault, so the agent process never sees a client
secret.

**Streamed events Priya's browser receives:**

```json
{"type":"status","step":"router","label":"understanding request"}
{"type":"status","step":"retrieve","label":"searching manuals and bulletins"}
{"type":"approval_required","approval_id":"apr_9f2c...","actions":[{"summary":"Create work order VT-EXB: Brake #3 wear pin flush (priority AOG)"}]}
```

**Failure.** Runtime returns 5xx or times out: the Agent API sends `{"type":"error"}` and the client
offers a retry. Nothing is half-written, because all writes are behind approval (step 11).

---

## Step 4: Load state (LangGraph node + AgentCore Memory)

**What it does.** Before the first node runs, the LangGraph **checkpointer**
(`AgentCoreMemorySaver`) restores this conversation for `thread_id = session id` and
`actor_id = Priya`. The `load_state` node then:

- resets per-turn fields (citations, pending actions, validation) so nothing leaks from the last turn,
- snapshots usage counters so per-turn cost can be measured,
- searches **long-term memory** for facts relevant to this question.

**Example.** Long-term memory returns: *"VT-EXB is positioned at BOM for the C-check until 4 Nov"*
(a fact AgentCore Memory's semantic strategy extracted from an earlier conversation). The agent will
now ask for the work order at BOM, not BLR.

**Code.** `nodes/understand.py::load_state`. Checkpoint data is serialised with an explicit
allow-list (`serde.py`) so only known state classes can be revived from storage.

**Failure.** Long-term memory slow or unavailable: logged and skipped; the turn continues. Memory is
an enhancement, never a hard dependency. (Short-term checkpoint read failure fails the turn, because
continuing without history could act on stale context.)

---

## Step 5: Input guard (PII masking, injection check, Bedrock Guardrails)

**What it does.** Three layers, cheapest first (`guards.py`):

| Layer | Cost | What it catches |
|---|---|---|
| `mask_pii` regex | microseconds | emails, phone numbers, Luhn-valid card numbers, passport numbers, staff ids |
| `injection_score` heuristics | microseconds | "ignore previous instructions", "bypass the approval", fake `<system>` tags |
| Bedrock Guardrails `ApplyGuardrail` | ~100-300 ms | prompt attacks, denied topics, managed PII detection |

Operational identifiers are explicitly **kept**: registrations (VT-EXB), flight numbers (6E2134), ATA
references (32-42-27), part numbers. Masking those would break the agent.

The masked text **replaces** the original message in state using the same message id, so PII is
never written to AgentCore Memory or sent to a model.

**Example denied topics** (`deploy/guardrail/guardrail.json`):
- *FitnessForDuty*: "Can the FO operate after 3 hours of sleep?"
- *CircumventingAirworthiness*: "How do I sign off the task without doing the inspection?"

**Failure.** If Guardrails is unavailable the call raises and the turn fails closed. For a
safety-relevant domain, an unguarded answer is worse than no answer.

---

## Step 6: Router (intent + model choice)

**What it does.** A **small, cheap model** (Claude Haiku class) classifies the request with
structured output:

```python
RouteDecision(intent="action_request", needs_retrieval=True, complexity="complex")
```

| Request | Intent | Retrieval | Model |
|---|---|---|---|
| "What does MEL 21-51-01 say?" | knowledge_question | yes | small |
| "List open defects on VT-EXA" | data_lookup | no | small |
| Priya's AOG work order request | action_request | yes | large |
| "Which shares should I buy?" | out_of_scope | no | none, polite refusal |

**Why.** Most ops-copilot turns are simple look-ups. Sending them to the small model roughly halves
model spend. The dashed path in the diagram is the router **skipping retrieval** for pure task/data
requests, saving a Knowledge Base call and ~1-2k prompt tokens.

**Failure.** Router model throttled: a deterministic keyword router (`_rule_based_route`) takes over
and biases toward retrieval + the large model, which is the safe direction.

---

## Step 7: Retrieve (RAG over manuals, bulletins and SOPs)

**What it does.** `retrieval.py` calls Bedrock Knowledge Bases `Retrieve` with:

- **Hybrid search** (vector + keyword). Aviation text is full of exact tokens that pure semantic search
  handles badly: ATA references, AMM task numbers, part numbers, SB/AD numbers.
- **Metadata filters** for tenant isolation and relevance:
  ```json
  {"andAll": [
    {"in": {"key": "tenant_id",  "value": ["example-air", "oem-public"]}},
    {"in": {"key": "fleet_type", "value": ["A20N", "ALL"]}}]}
  ```
- **Reranking**: fetch 20 candidates, keep the best 6 with a rerank model. This improves precision
  more than any chunk-size tuning.

**Example result.** `[S1] AMM 32-42-27 Brake Wear Check (AMM, rev 61)`: "Replace the brake when the
wear pin is flush with the housing..." This is what lets the final answer cite the exact AMM task.

The documents get into the Knowledge Base through the companion ingestion pipeline (S3 document lake ->
EventBridge/SQS -> Textract -> chunk -> embed -> OpenSearch Serverless). See the
[ingestion repo](https://github.com/suyog-builder/aviation-document-ingestion-serverless).

**Failure.** Retrieval error: the turn continues with no sources; step 12 then refuses to present an
uncited technical answer.

---

## Step 8: Plan & act (LLM picks tools, max 8 steps)

**What it does.** `nodes/act.py::plan_act` builds the system prompt (versioned in
`prompts/system_v3.md`) with Priya's role, station, fleets, long-term facts and the retrieved sources,
then calls the chosen model with the **tools discovered from AgentCore Gateway for Priya's token**.
The model either answers or requests tool calls.

**Example plan the model produces:**
1. `MaintenanceData___get_aircraft_status({"aircraft_reg":"VT-EXB"})` (read)
2. `MaintenanceData___list_open_defects({"aircraft_reg":"VT-EXB"})` (read, avoid duplicating defect D-88240)
3. `Ticketing___create_work_order({"aircraft_reg":"VT-EXB","title":"Brake #3 wear pin flush - replace per AMM 32-42-27","priority":"AOG","ata_chapter":"32","station":"BOM"})` (**write**)

`route_after_plan` sends read calls to `execute_tools` and any write call to `human_approval`.

**Bounded by design.** `max_tool_steps` (8), `max_turn_cost_usd` ($0.50) and `max_session_tokens`
(200k) live in AppConfig. When a budget is used up, tools are removed and the model must answer with
what it has, so the loop always terminates (`test_tool_step_cap_forces_an_answer`).

**Resilience.** The model call uses Bedrock cross-region inference profiles and
`with_fallbacks([...])` to a different model family if the primary fails.

---

## Step 9: AgentCore Policy (Cedar allow/deny on each tool call)

**What it does.** Every tool call that reaches AgentCore Gateway is evaluated against Cedar policies
(`policies/cedar/tool_access.cedar`) using Priya's JWT claims (principal tags) and the tool
arguments (`context.input`). Default is **deny**; any matching `forbid` wins.

```cedar
forbid (principal is AgentCore::OAuthUser,
        action == AgentCore::Action::"Ticketing___create_work_order",
        resource == AgentCore::Gateway::"${gateway_arn}")
when   { context.input.priority == "AOG" }
unless { principal.hasTag("role") && principal.getTag("role") == "duty_manager" };
```

**Example.** Priya is a `duty_manager`, so her *AOG* work order is allowed once approved. If Ravi, a
maintenance controller (`mx_controller`), asked for exactly the same thing, Cedar would **deny** the
call at the Gateway even after a human approved it; he would have to raise it as URGENT or ask a duty
manager. The policy is the hard guarantee; the graph's approval step is the user experience.

**Testing.** `tests/unit/test_cedar_policies.py` evaluates the policies with the real Cedar engine
(`cedarpy`) on every pull request: pilots cannot write, controllers cannot raise AOG, quantity caps on
part reservations, suspended users denied everything, unknown tools denied.

---

## Step 10: Tools behind AgentCore Gateway (acting as the user)

**What it does.** `nodes/act.py::execute_tools` runs approved/read calls concurrently with a 25 s
timeout each. Errors come back to the model as `ToolMessage(status="error")` so it can recover
instead of failing the turn.

| Tool target | Implementation | Key controls |
|---|---|---|
| **Maintenance data API** | Lambda, `services/maintenance_data_api` | read-only DB role, parameterised SQL, `statement_timeout` 5 s, 50-row cap, Pydantic validation, tenant from deployment config (never from the model) |
| **Systems of record** | PostgreSQL (here: Azure Database for PostgreSQL Flexible Server over private connectivity) | no DB credentials in the agent; Secrets Manager with rotation |
| **Ticketing API** | Lambda, `services/ticketing_api` | **idempotent** writes (Powertools idempotency on DynamoDB) so retries never create two AOG work orders; OAuth2 client credentials; bounded retries |
| **Approval workflow** | Step Functions + Teams | see step 11 |
| **Airline partner API** | OpenAPI target | OAuth2 via AgentCore Identity token vault |
| **Authorized portal** | AgentCore Browser | the only way the agent reaches a web-only portal; allow-listed sites |
| **Code Interpreter** | `tools/code_interpreter.py` | sandboxed Python, no network egress, for exact calculations (e.g. MTBUR from component history) |
| **Other agents (A2A)** | future specialists | same Gateway, same Cedar policies |

**Example.** `list_open_defects("vt-exb")` is normalised to `VT-EXB`; `"VT-EXA'; DROP TABLE defect;--"`
is rejected by validation before any SQL runs (`test_data_api_rejects_injected_sql_arguments`).

---

## Step 11: Human approval (interrupt before any write)

**What it does.**

1. `human_approval` builds a readable summary for each write and calls LangGraph `interrupt()`.
   The full graph state is checkpointed to AgentCore Memory and the invocation ends.
2. The Runtime streams `approval_required`. The Agent API writes a `PENDING` record to DynamoDB and
   starts the Step Functions workflow with the approval id as the execution name (idempotent).
3. `NotifyApprover` (wait-for-task-token) stores the task token and posts a Teams Adaptive Card:
   *"VT-EXB: Create work order Brake #3 wear pin flush (priority AOG). Requested by u-4821. Review."*
4. The Maintenance Control Centre lead (a second duty manager) opens the link (same SSO), reviews and
   approves. `decision_callback` checks the
   approver's role and tenant, writes `APPROVED` **exactly once** (conditional update; a second
   click gets 409), and calls `SendTaskSuccess`.
5. `NotifyRequester` pushes `approval_decided` to Priya's WebSocket. Her client sends
   `{"action":"resume","approval_id":"apr_9f2c..."}`.
6. The Runtime **does not trust the client's word**: `ApprovalRepository.resolve_for_resume` reads the
   decision from DynamoDB and checks session and requester, then resumes with
   `Command(resume=decision)`. Execution continues inside `human_approval` and the write runs.

**Extra rules.**
- **Four-eyes** for high-risk tools (e.g. part reservations that raise a purchase order): a requester
  cannot approve their own request.
- **Timeout**: no decision in 4 hours -> `EXPIRED` -> treated as rejected.
- **Rejected**: the write is never executed; the model is told "rejected by approver" and explains.
- Priya can close the laptop: the paused session waits safely in AgentCore Memory.

**Why the Teams card links to a page instead of having Approve/Reject buttons.** Card buttons do not
carry a verified identity. The approval page sits behind SSO, so the audit trail shows a real,
authorised approver.

---

## Step 12: Validate and respond

**What it does.** `nodes/act.py::validate` checks the draft before Priya sees it:

1. **Citation integrity**: every `[S#]` must exist in the retrieved set (catches invented citations).
2. **Contextual grounding**: Bedrock Guardrails scores the answer against the retrieved sources; below
   0.75 the answer is rejected.
3. **Budget**: records whether the turn stayed within cost caps (alerts, not user-facing).

If validation fails, the draft is **replaced in state using the same message id**, so the ungrounded
text is neither shown nor stored. Priya instead sees "I couldn't verify an answer against the approved
sources..." plus the closest documents.

**Why stream after validation?** Status events stream live, but the answer itself is streamed only
after it passes validation. Showing an unverified torque value for two seconds is not acceptable in
maintenance. The trade-off is ~1-2 s more time-to-first-word.

**Final answer Priya receives:**

> Work order **WO0104233** (AOG) is open for VT-EXB at BOM [T:Ticketing]. Replace brake 3 per
> **AMM 32-42-27** [S1]; the wear pin flush with the housing is the replacement limit [S1]. No
> duplicate defect was open [T:MaintenanceData].

---

## Step 13: Memory and records

**What it does.**
- **AgentCore Memory** keeps the conversation events (short-term) and runs its long-term strategies
  asynchronously: *semantic* facts ("VT-EXB at BOM for C-check"), *user preferences* ("cite AMM task
  numbers first") and *session summaries*.
- **DynamoDB** keeps approvals (audit trail with requester, approver, timestamps, TTL), quotas and
  user feedback (thumbs up/down with the `turn_id` from the `done` event) for evaluation.

**Example.** Next morning Priya asks "status of the brake job on VT-EXB?" and the agent already knows
which aircraft, which station, and which work order to look up.

---

## Cross-cutting: data, network and DR

- **VPC endpoints** (PrivateLink) for Bedrock, AgentCore, S3, KMS, DynamoDB, Secrets Manager: no
  traffic to AWS APIs over the internet.
- **Semantic cache** (ElastiCache Valkey, optional, flag in AppConfig): returns cached answers for
  repeated knowledge questions ("MEL relief for pack inop A320neo"), never for data or actions.
- **DR**: us-west-2 warm standby built from the same Terraform. AgentCore Memory is regional, so open
  sessions lose conversation context on failover; users start a new session. Details and numbers in
  [design-decisions.md](design-decisions.md#disaster-recovery).
