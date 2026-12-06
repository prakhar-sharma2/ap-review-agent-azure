"""Azure AI Search: Blob -> indexer -> skillset (embed + parent/child projection) -> one index with parents and chunks.

Where extraction happens (no duplicate OCR):
  Content Understanding runs once per unique file at ingestion and writes normalized JSON (with region-aware chunks)
  to Blob 'extracted/docs/'. The indexer parses that JSON; the skillset ONLY embeds chunks (Azure OpenAI embedding
  skill, managed identity) and projects them as child records. No OCR/Document Intelligence skill is configured.

Index layout (one index, parent + child records):
  parent  (chunk_kind='parent')                one per extracted document: metadata, ACL, summary
  child   (chunk_kind='ocr'|'visual'|'extracted_fields')  text + vector + page/bbox/line_ids for citations
Every record carries allowed_groups / entity / version / is_latest so filters apply to chunks directly.

Usage:  python -m ap_agent.search_index [--run] [--reset]
"""
from __future__ import annotations

import argparse
import json
import time

import requests

from .azure_clients import credential
from .config import get_settings

API = "2024-07-01"
S = get_settings()
DS, SKILLSET, INDEXER = "ap-extracted-ds", "ap-embed-skillset", "ap-extracted-indexer"
DIMS = 3072


def _h() -> dict:
    return {"Authorization": f"Bearer {credential().get_token('https://search.azure.com/.default').token}",
            "Content-Type": "application/json"}


def _req(method: str, path: str, body: dict | None = None, ok=(200, 201, 202, 204)) -> requests.Response:
    r = requests.request(method, f"{S.search_endpoint}/{path}?api-version={API}", headers=_h(),
                         data=json.dumps(body) if body is not None else None, timeout=60)
    if r.status_code not in ok:
        raise RuntimeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:1000]}")
    return r


def _f(name, type_="Edm.String", **kw) -> dict:
    return {"name": name, "type": type_, "searchable": False, "filterable": False, "retrievable": True,
            "sortable": False, "facetable": False, **kw}


def index_definition() -> dict:
    return {
        "name": S.index_name,
        "fields": [
            _f("id", key=True, searchable=True, analyzer="keyword", sortable=True),
            _f("parent_id", filterable=True),
            _f("chunk_kind", filterable=True, facetable=True),
            _f("chunk_no", "Edm.Int32", sortable=True),
            _f("doc_id", filterable=True, facetable=True, searchable=True, analyzer="keyword"),
            _f("doc_type", filterable=True, facetable=True),
            _f("version", "Edm.Int32", filterable=True, sortable=True),
            _f("is_latest", "Edm.Boolean", filterable=True),
            _f("entity", filterable=True, facetable=True),
            _f("allowed_groups", "Collection(Edm.String)", filterable=True),
            _f("content", searchable=True, analyzer="en.microsoft"),
            {"name": "content_vector", "type": "Collection(Edm.Single)", "searchable": True, "retrievable": False,
             "dimensions": DIMS, "vectorSearchProfile": "hnsw-aoai"},
            _f("page", "Edm.Int32", filterable=True),
            _f("bbox"),
            _f("line_ids", "Collection(Edm.String)"),
            _f("region_source"),
            _f("source_file", filterable=True),
            _f("source_blob"),
            _f("media_type", filterable=True),
            _f("is_image", "Edm.Boolean", filterable=True),
            _f("packet_id", filterable=True),
            _f("po_number", filterable=True, searchable=True, analyzer="keyword"),
            _f("supplier_name", filterable=True, searchable=True),
            _f("total"),
            _f("extracted_at", "Edm.DateTimeOffset", filterable=True, sortable=True),
            _f("content_sha256"),
        ],
        "vectorSearch": {
            "algorithms": [{"name": "hnsw", "kind": "hnsw", "hnswParameters": {"metric": "cosine", "m": 4, "efConstruction": 400}}],
            "vectorizers": [{"name": "aoai", "kind": "azureOpenAI", "azureOpenAIParameters": {
                "resourceUri": S.openai_endpoint, "deploymentId": S.embedding_deployment, "modelName": "text-embedding-3-large"}}],
            "profiles": [{"name": "hnsw-aoai", "algorithm": "hnsw", "vectorizer": "aoai"}],
        },
        "semantic": {"defaultConfiguration": "ap-semantic", "configurations": [{
            "name": "ap-semantic",
            "prioritizedFields": {"titleField": {"fieldName": "doc_id"}, "prioritizedContentFields": [{"fieldName": "content"}],
                                  "prioritizedKeywordsFields": [{"fieldName": "po_number"}, {"fieldName": "supplier_name"}]}}]},
    }


def datasource_definition() -> dict:
    return {"name": DS, "type": "azureblob",
            "credentials": {"connectionString": f"ResourceId={S.storage_resource_id};"},  # Search managed identity, no keys
            "container": {"name": S.extracted_container, "query": "docs/"},  # history/ versions are never indexed
            "dataChangeDetectionPolicy": None}


_PARENT_FIELDS = ["doc_id", "doc_type", "version", "is_latest", "entity", "allowed_groups", "source_file", "source_blob",
                  "media_type", "is_image", "packet_id", "po_number", "supplier_name", "total", "extracted_at", "content_sha256"]


def skillset_definition() -> dict:
    chunk = "/document/chunks/*"
    return {
        "name": SKILLSET,
        "description": "Embeds pre-extracted, region-aware chunks and projects them as child records. No OCR here.",
        "skills": [{
            "@odata.type": "#Microsoft.Skills.Text.AzureOpenAIEmbeddingSkill", "name": "embed-chunks", "context": chunk,
            "resourceUri": S.openai_endpoint, "deploymentId": S.embedding_deployment, "modelName": "text-embedding-3-large",
            "dimensions": DIMS,
            "inputs": [{"name": "text", "source": f"{chunk}/text"}],
            "outputs": [{"name": "embedding", "targetName": "vector"}],
        }],
        "indexProjections": {
            "selectors": [{
                "targetIndexName": S.index_name, "parentKeyFieldName": "parent_id", "sourceContext": chunk,
                "mappings": [
                    {"name": "content", "source": f"{chunk}/text"},
                    {"name": "content_vector", "source": f"{chunk}/vector"},
                    {"name": "chunk_kind", "source": f"{chunk}/kind"},
                    {"name": "chunk_no", "source": f"{chunk}/chunk_no"},
                    {"name": "page", "source": f"{chunk}/page"},
                    {"name": "bbox", "source": f"{chunk}/bbox"},
                    {"name": "line_ids", "source": f"{chunk}/line_ids"},
                    {"name": "region_source", "source": f"{chunk}/region_source"},
                ] + [{"name": n, "source": f"/document/{n}"} for n in _PARENT_FIELDS],
            }],
            "parameters": {"projectionMode": "includeIndexingParentDocuments"},
        },
    }


def indexer_definition() -> dict:
    return {
        "name": INDEXER, "dataSourceName": DS, "targetIndexName": S.index_name, "skillsetName": SKILLSET,
        "parameters": {"configuration": {"parsingMode": "json", "dataToExtract": "contentAndMetadata"},
                       "maxFailedItems": 0, "batchSize": 10},
        "fieldMappings": [{"sourceFieldName": "metadata_storage_path", "targetFieldName": "id",
                           "mappingFunction": {"name": "base64Encode"}}],
    }


def setup(reset: bool = False) -> None:
    if reset:
        for kind, name in (("indexers", INDEXER), ("skillsets", SKILLSET), ("datasources", DS), ("indexes", S.index_name)):
            _req("DELETE", f"{kind}/{name}", ok=(204, 404))
    _req("PUT", f"indexes/{S.index_name}", index_definition())
    ds = datasource_definition()
    ds.pop("dataChangeDetectionPolicy")
    _req("PUT", f"datasources/{DS}", ds)
    _req("PUT", f"skillsets/{SKILLSET}", skillset_definition())
    _req("PUT", f"indexers/{INDEXER}", indexer_definition())


def run_indexer(wait_s: int = 600) -> dict:
    from datetime import datetime, timedelta, timezone
    triggered = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    _req("POST", f"indexers/{INDEXER}/run", ok=(202, 409))  # 409: already running
    t0 = time.monotonic()
    while time.monotonic() - t0 < wait_s:
        time.sleep(5)
        last = _req("GET", f"indexers/{INDEXER}/status").json().get("lastResult") or {}
        if last.get("status") not in (None, "inProgress") and (last.get("startTime") or "") >= triggered[:19]:
            return {"status": last.get("status"), "processed": last.get("itemsProcessed"), "failed": last.get("itemsFailed"),
                    "errors": [e.get("errorMessage", "")[:300] for e in last.get("errors", [])][:5],
                    "warnings": [w.get("message", "")[:200] for w in last.get("warnings", [])][:5]}
    return {"status": "timeout"}


def index_stats() -> dict:
    r = requests.get(f"{S.search_endpoint}/indexes/{S.index_name}/docs/$count?api-version={API}", headers=_h(), timeout=30)
    facets = requests.post(f"{S.search_endpoint}/indexes/{S.index_name}/docs/search?api-version={API}", headers=_h(),
                           data=json.dumps({"search": "*", "top": 0, "facets": ["chunk_kind", "entity"]}), timeout=30).json()
    return {"documents": int(r.text.strip().lstrip("\ufeff")) if r.ok else None,
            "facets": {k: {f["value"]: f["count"] for f in v} for k, v in (facets.get("@search.facets") or {}).items()}}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--run", action="store_true")
    a = ap.parse_args()
    setup(reset=a.reset)
    print("index, data source, skillset, indexer: configured")
    if a.run:
        print("indexer:", run_indexer())
        print("index:", index_stats())
