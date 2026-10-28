"""Retrieval-augmented generation (RAG) over manuals, bulletins and SOPs.

Uses Bedrock Knowledge Bases ``Retrieve`` (not ``RetrieveAndGenerate``) so the graph keeps
control of prompting, validation and citations.

* **Hybrid search** (vector + keyword). Aviation text is full of exact tokens that pure
  vector search handles badly: ATA references (32-41-00), part numbers (D23189000-9),
  MEL item numbers (21-51-01), service bulletin IDs. Keyword matching catches these.
* **Metadata filters** enforce *tenant isolation* (an airline only sees its own documents
  and the OEM documents it is licensed for) and narrow by fleet type and document type.
* **Reranking** retrieves a wide set (top_k=20) and lets a rerank model keep the best 6.
  This raises answer precision far more than tuning chunk size.

Example: "What is the brake wear limit for the A320neo main gear?" with a user rated on
A20N at tenant "example-air" produces a filter:
    tenant_id in ["example-air", "oem-public"] AND fleet_type == "A20N"
and returns the AMM 32-42-27 chunk ranked first.
"""

from __future__ import annotations

from typing import Any

import boto3
from aws_lambda_powertools import Logger
from botocore.config import Config

from flightops_agent.state import Citation, UserContext

logger = Logger(child=True)

SHARED_TENANT = "oem-public"  # documents every operator may read (e.g. public ADs)


def build_filter(user: UserContext, doc_types: list[str] | None = None) -> dict[str, Any]:
    clauses: list[dict[str, Any]] = [
        {"in": {"key": "tenant_id", "value": [user.tenant_id, SHARED_TENANT]}},
    ]
    if user.fleets:
        clauses.append({"in": {"key": "fleet_type", "value": [*user.fleets, "ALL"]}})
    if doc_types:
        clauses.append({"in": {"key": "doc_type", "value": doc_types}})
    return clauses[0] if len(clauses) == 1 else {"andAll": clauses}


class KnowledgeBaseRetriever:
    def __init__(
        self,
        knowledge_base_id: str,
        region: str,
        rerank_model_arn: str,
        client: Any | None = None,
    ) -> None:
        self._kb_id = knowledge_base_id
        self._rerank_model_arn = rerank_model_arn
        self._client = client or boto3.client(
            "bedrock-agent-runtime",
            region_name=region,
            config=Config(retries={"mode": "adaptive", "max_attempts": 3}, read_timeout=15),
        )

    def retrieve(
        self,
        query: str,
        user: UserContext,
        *,
        top_k: int = 20,
        rerank_top_n: int = 6,
        min_score: float = 0.0,
        doc_types: list[str] | None = None,
    ) -> list[Citation]:
        vector_cfg: dict[str, Any] = {
            "numberOfResults": top_k,
            "overrideSearchType": "HYBRID",
            "filter": build_filter(user, doc_types),
            "rerankingConfiguration": {
                "type": "BEDROCK_RERANKING_MODEL",
                "bedrockRerankingConfiguration": {
                    "numberOfRerankedResults": rerank_top_n,
                    "modelConfiguration": {"modelArn": self._rerank_model_arn},
                },
            },
        }
        resp = self._client.retrieve(
            knowledgeBaseId=self._kb_id,
            retrievalQuery={"text": query[:1000]},
            retrievalConfiguration={"vectorSearchConfiguration": vector_cfg},
        )
        citations: list[Citation] = []
        for i, item in enumerate(resp.get("retrievalResults", [])):
            score = float(item.get("score", 0.0))
            if score < min_score:
                continue
            meta = item.get("metadata", {}) or {}
            location = item.get("location", {}) or {}
            uri = (location.get("s3Location") or {}).get("uri", "") or meta.get("source_uri", "")
            citations.append(
                Citation(
                    source_id=f"S{i + 1}",
                    title=str(meta.get("title") or meta.get("doc_id") or uri.rsplit("/", 1)[-1]),
                    uri=uri,
                    excerpt=item["content"]["text"][:2000],
                    score=score,
                    metadata={
                        k: meta[k] for k in ("doc_type", "ata_chapter", "revision", "fleet_type") if k in meta
                    },
                )
            )
        logger.info("kb_retrieve", extra={"returned": len(citations), "top_k": top_k})
        return citations
