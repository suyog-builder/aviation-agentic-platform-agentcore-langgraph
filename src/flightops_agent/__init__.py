"""Flight Ops Copilot: an aviation operations agent on Amazon Bedrock AgentCore + LangGraph.

The package is organised the same way the request flows:

    config      -> runtime settings (env) + hot config (AWS AppConfig)
    state       -> the LangGraph state object passed between nodes
    llm         -> Bedrock model factory (small router model, large reasoning model, fallback)
    guards      -> PII masking, prompt-injection heuristics, Bedrock Guardrails
    retrieval   -> Bedrock Knowledge Bases hybrid search + rerank
    tools       -> MCP tools exposed by AgentCore Gateway, read/write classification
    budget      -> token and cost caps per session
    nodes       -> one module per LangGraph node (steps 4-12 of the request flow)
    graph       -> wires the nodes into a StateGraph
    runtime_app -> AgentCore Runtime entrypoint (HTTP contract, streaming)
"""

__version__ = "1.0.0"
