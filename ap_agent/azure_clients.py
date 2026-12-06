"""Keyless Azure clients (DefaultAzureCredential -> your `az login` locally, managed identity when hosted)."""
from __future__ import annotations

import time
from functools import lru_cache

import requests
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.search.documents import SearchClient
from azure.search.documents.indexes import SearchIndexClient, SearchIndexerClient
from azure.storage.blob import BlobServiceClient
from openai import AzureOpenAI

from .config import get_settings
from .resilience import RETRYABLE_STATUS, Deadline, TransientError, call_with_retry

COG_SCOPE = "https://cognitiveservices.azure.com/.default"


@lru_cache
def credential() -> DefaultAzureCredential:
    return DefaultAzureCredential(exclude_interactive_browser_credential=True)


@lru_cache
def openai_client() -> AzureOpenAI:
    s = get_settings()
    return AzureOpenAI(azure_endpoint=s.openai_endpoint, api_version=s.openai_api_version,
                       azure_ad_token_provider=get_bearer_token_provider(credential(), COG_SCOPE),
                       max_retries=0, timeout=60)  # retries are owned by call_with_retry (bounded + deadline-aware)


@lru_cache
def blob_service() -> BlobServiceClient:
    return BlobServiceClient(get_settings().blob_endpoint, credential=credential())


@lru_cache
def search_index_client() -> SearchIndexClient:
    return SearchIndexClient(get_settings().search_endpoint, credential())


@lru_cache
def search_indexer_client() -> SearchIndexerClient:
    return SearchIndexerClient(get_settings().search_endpoint, credential())


def search_client(index_name: str | None = None) -> SearchClient:
    s = get_settings()
    return SearchClient(s.search_endpoint, index_name or s.index_name, credential())


class ContentUnderstanding:
    """Minimal REST client for Azure Content Understanding (GA + preview API versions)."""

    def __init__(self):
        s = get_settings()
        self.base = f"{s.ai_endpoint}/contentunderstanding"
        self.ga, self.preview = s.cu_api_version, s.cu_preview_api_version

    def _headers(self, content_type: str | None = "application/json") -> dict:
        h = {"Authorization": f"Bearer {credential().get_token(COG_SCOPE).token}"}
        if content_type:
            h["Content-Type"] = content_type
        return h

    def request(self, method: str, path: str, *, api_version: str | None = None, deadline: Deadline | None = None,
                name: str = "cu", content_type: str | None = "application/json", **kwargs) -> requests.Response:
        url = f"{self.base}/{path}"
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}api-version={api_version or self.ga}"
        deadline = deadline or Deadline(300)

        def _do():
            r = requests.request(method, url, headers=self._headers(content_type),
                                 timeout=min(60, max(1, deadline.remaining())), **kwargs)
            if r.status_code in RETRYABLE_STATUS:
                raise TransientError(f"CU {method} {path} -> HTTP {r.status_code}",
                                     retry_after_s=float(r.headers.get("Retry-After", 0)) or None)
            return r
        return call_with_retry(_do, name=name, deadline=deadline, attempts=get_settings().max_retries + 1)

    def analyze(self, analyzer_id: str, data: bytes, *, api_version: str | None = None, deadline: Deadline | None = None,
                poll_s: float = 2.0, max_wait_s: float = 300) -> dict:
        """Submit binary content and poll until the analysis finishes. Returns the operation JSON."""
        deadline = deadline or Deadline(max_wait_s)
        r = self.request("POST", f"analyzers/{analyzer_id}:analyzeBinary", api_version=api_version, deadline=deadline,
                         data=data, content_type="application/octet-stream", name="cu.analyze")
        if r.status_code >= 400:
            return {"status": "Failed", "error": _err(r), "http_status": r.status_code}
        op_url = r.headers["Operation-Location"]
        while True:
            deadline.check("cu.poll")
            time.sleep(poll_s)
            res = call_with_retry(lambda: requests.get(op_url, headers=self._headers(None), timeout=60).json(),
                                  name="cu.poll", deadline=deadline)
            if res.get("status") in ("Succeeded", "Failed", "Canceled"):
                return res


def _err(r: requests.Response) -> dict:
    try:
        return r.json().get("error", {"message": r.text[:500]})
    except ValueError:
        return {"message": r.text[:500]}
