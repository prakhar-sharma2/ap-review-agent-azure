"""Hybrid retrieval (BM25 + vector + semantic rerank) over the evidence index with server-side security trimming.

The caller's groups come from the authenticated user (never from the model). Results are also re-checked in code
(defense in depth) and returned as citations: doc id, version, page, region, OCR line ids, and source image/blob.
"""
from __future__ import annotations

import json
import logging

import requests

from .azure_clients import credential
from .config import get_settings
from .identity import User
from .observability import log_event
from .resilience import RETRYABLE_STATUS, Deadline, TransientError, call_with_retry

log = logging.getLogger("ap.search")
API = "2024-07-01"
_SELECT = ("id,parent_id,chunk_kind,chunk_no,doc_id,doc_type,version,is_latest,entity,allowed_groups,content,page,bbox,line_ids,"
           "region_source,source_file,source_blob,media_type,is_image,po_number,supplier_name")


def _odata_str(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def acl_filter(user: User) -> str:
    groups = ",".join(g for g in user.groups if "," not in g)
    return f"allowed_groups/any(g: search.in(g, {_odata_str(groups)}, ','))"


def hybrid_search(query: str, user: User, *, top: int = 6, doc_ids: list[str] | None = None,
                  kinds: list[str] | None = None, deadline: Deadline | None = None) -> list[dict]:
    s = get_settings()
    filters = [acl_filter(user), "is_latest eq true", "chunk_kind ne 'parent'"]
    if doc_ids:
        filters.append(f"search.in(doc_id, {_odata_str(','.join(doc_ids))}, ',')")
    if kinds:
        filters.append(f"search.in(chunk_kind, {_odata_str(','.join(kinds))}, ',')")
    body = {
        "search": query, "top": top, "select": _SELECT, "filter": " and ".join(filters),
        "queryType": "semantic", "semanticConfiguration": "ap-semantic",
        "vectorQueries": [{"kind": "text", "text": query, "fields": "content_vector", "k": 30}],
    }

    def _do():
        r = requests.post(f"{s.search_endpoint}/indexes/{s.index_name}/docs/search?api-version={API}", timeout=30,
                          headers={"Authorization": f"Bearer {credential().get_token('https://search.azure.com/.default').token}",
                                   "Content-Type": "application/json"}, data=json.dumps(body))
        if r.status_code in RETRYABLE_STATUS:
            raise TransientError(f"search HTTP {r.status_code}", retry_after_s=float(r.headers.get("Retry-After", 0)) or None)
        r.raise_for_status()
        return r.json()

    data = call_with_retry(_do, name="search.query", deadline=deadline or Deadline(30), attempts=s.max_retries + 1)
    hits = []
    for h in data.get("value", []):
        if not set(h.get("allowed_groups") or []) & set(user.groups):  # defense in depth
            continue
        hits.append({
            "citation_id": f"{h['doc_id']}#v{h['version']}/chunk{h.get('chunk_no')}",
            "doc_id": h["doc_id"], "doc_type": h["doc_type"], "version": h["version"], "chunk_kind": h["chunk_kind"],
            "page": h.get("page"), "region": json.loads(h["bbox"]) if h.get("bbox") else None,
            "region_source": h.get("region_source"), "ocr_line_ids": h.get("line_ids") or [],
            "source_file": h.get("source_file"), "source_blob": h.get("source_blob"), "is_image": h.get("is_image"),
            "text": h["content"], "score": h.get("@search.score"), "reranker_score": h.get("@search.rerankerScore"),
        })
    log_event(log, "hybrid search", query=query[:120], user=user.user_id, hits=len(hits),
              docs=sorted({h["doc_id"] for h in hits}))
    return hits
