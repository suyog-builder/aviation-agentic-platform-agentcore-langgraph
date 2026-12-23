# Aviation Agentic Platform on AWS: Bedrock AgentCore + LangGraph + LangChain

A production-style reference implementation of an **AI copilot for airline maintenance and flight
operations**. Engineers, maintenance controllers and pilots ask questions in plain English; the agent
answers from approved manuals with citations, reads live data from maintenance systems, and can raise
work orders, but **every write needs a human approval**.

> All aircraft registrations, defects, MEL text, people and company names in this repo are synthetic.

| | |
|---|---|
| **Agent framework** | LangGraph 1.x (`StateGraph`, checkpointer, `interrupt()` / `Command(resume=...)`) |
| **Agent hosting** | Amazon Bedrock AgentCore Runtime (microVM per session, inbound JWT auth) |
| **Tools** | AgentCore Gateway (one MCP endpoint), AgentCore Policy (Cedar), AgentCore Identity (OAuth vault), Code Interpreter |
| **Memory** | AgentCore Memory (short-term checkpoints + long-term facts/preferences) |
| **Models & safety** | Amazon Bedrock (small model routes, large model reasons, cross-region profile, fallback), Bedrock Guardrails, Knowledge Bases |
| **Edge & API** | CloudFront + WAF, API Gateway WebSocket, Lambda, Cognito federated with Entra ID |
| **Workflow** | Step Functions (wait-for-task-token) + Microsoft Teams approval |
| **Targets** | us-east-1 primary, us-west-2 warm standby, RTO 1 h / RPO 15 min (targets, validate in a game day) |

## Architecture

```mermaid
flowchart TB
  U[Users: web app / Teams] -->|SSO + MFA| IDP[Entra ID] --> COG[Cognito: user JWT]
  U -->|HTTPS + JWT| CF[CloudFront + WAF] --> APIGW[API Gateway WebSocket<br/>quotas, throttling]
  R53[Route 53 health checks] -.failover.-> CF
  APIGW --> API[Agent API Lambda<br/>authZ, session id, streaming]
  API -->|bearer JWT, SSE| RT

  subgraph RT[AgentCore Runtime: microVM per session]
    direction TB
    L[4 Load state] --> G[5 Input guard] --> RO[6 Router]
    RO -->|needs docs| RE[7 Retrieve RAG]
    RO -->|task only| P
    RE --> P[8 Plan and act]
    P -->|read tool| X[10 Execute tools]
    P -->|write tool| H[11 Human approval<br/>interrupt]
    H --> X --> P
    P --> V[12 Validate] --> S[12 Respond]
  end

  L <--> MEM[AgentCore Memory]
  G & V <--> GR[Bedrock Guardrails]
  RO & P <--> BR[Bedrock models]
  RE <--> KB[Knowledge Bases<br/>OpenSearch Serverless]
  X --> GW[AgentCore Gateway<br/>MCP] --> POL[AgentCore Policy<br/>Cedar]
  POL --> T1[Maintenance data API<br/>read-only Lambda] --> DB[(Systems of record<br/>PostgreSQL)]
  POL --> T2[Ticketing API<br/>ServiceNow]
  POL --> T3[Partner API<br/>OAuth via Identity]
  H -.-> SF[Step Functions + Teams<br/>approval workflow] --> DDB[(DynamoDB<br/>approvals, quotas)]
```

The numbers match the request-flow steps explained in **[docs/request-flow.md](docs/request-flow.md)**,
which walks through every step with an aviation example, the code that implements it, and what happens
when it fails.

## What is in the repo

```
src/flightops_agent/
  runtime_app.py        AgentCore Runtime entrypoint, JWT -> user, SSE event stream     (step 3)
  graph.py              LangGraph wiring: nodes, conditional edges                      (steps 4-12)
  nodes/understand.py   load_state, input_guard, router, retrieve                       (steps 4-7)
  nodes/act.py          plan_act, execute_tools, human_approval, validate, respond      (steps 8-12)
  guards.py             PII masking, prompt-injection heuristics, Bedrock Guardrails    (steps 5, 12)
  retrieval.py          Knowledge Bases hybrid search + rerank + tenant filters         (step 7)
  tools/                Gateway MCP client, read/write catalog, Code Interpreter        (steps 8-10)
  approvals.py          DynamoDB approval records, exactly-once decisions               (step 11)
  budget.py, llm.py     token/cost caps, model factory with fallback                    (cost guardrails)
  serde.py              allow-listed checkpoint serializer                              (security)
  prompts/              versioned prompts selected by AppConfig
services/
  agent_api/            WebSocket Lambda: authorizer, quotas, session ownership, relay   (steps 2-3, 12)
  maintenance_data_api/ Gateway Lambda target, read-only SQL, Pydantic validation        (step 10)
  ticketing_api/        Gateway Lambda target, idempotent ServiceNow writes               (steps 10-11)
  approval_workflow/    Step Functions ASL + Lambdas (Teams card, callback, notify)      (step 11)
  common/auth.py        Cognito JWT verification (JWKS)                                   (step 1)
policies/cedar/         AgentCore Policy rules + unit tests with the Cedar engine         (step 9)
deploy/                 Guardrail, Memory, Gateway target provisioning, AppConfig, tool schemas
examples/               Offline demo (no AWS needed), runtime smoke-test client, DB schema
tests/                  55 tests: full graph, interrupt/resume, Cedar, Lambdas, auth
docs/                   Request flow, design decisions, security, DR, cost, runbook
```

## Run it locally in 2 minutes (no AWS account)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[services,dev]"
pytest -q                       # 55 tests
python -m examples.local_demo   # 3 aviation scenarios through the real graph
```

Demo output (abridged):

```
=== Scenario 1: Can VT-EXA dispatch with pack 1 inoperative?
  [status] searching manuals and bulletins
  [status] verifying answer against sources
One air conditioning pack may be inoperative (MEL 21-51-01, category C) provided the flight
stays at or below FL310 and the (O) procedure is applied [S1]. ...
=== Scenario 3: Raise an AOG work order for VT-EXB brake 3
  [approval_required] Create work order VT-EXB: Brake #3 wear pin flush - replace brake (priority AOG)
  ... duty manager u-1093 approves in Teams ...
Done. System response: {"work_order_id": "WO0104233", "status": "OPEN", "priority": "AOG"}
```

The demo swaps only the network edges (Bedrock, Guardrails, Knowledge Bases, Gateway) for
deterministic doubles. Routing, checkpointing, approval pause/resume, validation and budgets are the
production code paths.

## Deploy (outline)

1. **Terraform (base):** VPC with endpoints for Bedrock, AgentCore, S3, KMS, DynamoDB; Cognito user pool
   federated with Entra ID; DynamoDB tables (`quotas`, `approvals`, `idempotency`); Lambdas from
   `services/`; API Gateway WebSocket + HTTP API; Step Functions from `state_machine.asl.json`;
   Knowledge Base on OpenSearch Serverless; AppConfig application; CloudWatch alarms.
2. **Container:** `docker buildx build --platform linux/arm64 ...` and push to ECR.
3. **AgentCore:** `python deploy/provision_agentcore.py --env prd ...` registers the guardrail, Memory
   (semantic, preference and summary strategies) and Gateway targets. Create the Runtime with
   *custom JWT authorizer* (Cognito discovery URL, allowed client ids) and
   `requestHeaderAllowlist: [Authorization]`. Attach `policies/cedar/tool_access.cedar` to the
   Gateway's policy engine.
4. **Config:** publish `deploy/appconfig/agent-config.prd.json` with a canary deployment strategy and a
   CloudWatch alarm rollback.
5. **Smoke test:** `python examples/invoke_runtime.py "Can VT-EXA dispatch with pack 1 inop?"`.

## Key design decisions

| Decision | Chosen | Rejected | Why |
|---|---|---|---|
| Agent hosting | AgentCore Runtime | ECS/Fargate, Lambda | Session isolation per microVM, long sessions, managed JWT auth, no cluster to run |
| Orchestration | LangGraph explicit graph | Free-form ReAct agent | Deterministic guard/validate steps, bounded loops, first-class pause/resume |
| Tool access | One Gateway + Cedar | Tools coded into the agent | Agent never holds secrets; policy enforced outside the model; new tools without redeploy |
| Writes | `interrupt()` + Step Functions + Cedar | Ask the user "are you sure?" in chat | A prompt-injected model cannot skip a control that lives outside it |
| Streaming | Stream status live, stream answer after validation | Raw token streaming | An ungrounded maintenance answer must never be displayed, even briefly |
| Models | Small model first, large on demand, fallback | One large model | ~50% lower cost for an ops copilot where most turns are look-ups |

More in [docs/design-decisions.md](docs/design-decisions.md) (security, resilience/DR, cost model,
trade-offs, what to avoid) and [docs/runbook.md](docs/runbook.md).

## Related

- **[aviation-document-ingestion-serverless](https://github.com/suyog-builder/aviation-document-ingestion-serverless)**:
  the pipeline that feeds the Knowledge Base (2 million documents/day: manuals, bulletins, task cards).

## License

MIT

