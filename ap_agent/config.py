"""Settings loaded from .env (endpoints and names only; authentication is keyless via Entra ID)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def _env(name: str, default: str | None = None) -> str:
    value = os.getenv(name, default)
    if value is None:
        raise RuntimeError(f"Missing setting {name}; see .env")
    return value


@dataclass(frozen=True)
class Settings:
    subscription_id: str
    resource_group: str
    ai_services_name: str
    ai_endpoint: str
    openai_endpoint: str
    project_name: str
    project_endpoint: str
    search_endpoint: str
    storage_account: str
    blob_endpoint: str
    storage_resource_id: str
    reasoning_deployment: str
    agent_deployment: str
    embedding_deployment: str
    cu_api_version: str
    cu_preview_api_version: str
    openai_api_version: str = "2025-04-01-preview"
    search_api_version: str = "2025-09-01"
    index_name: str = "ap-evidence"
    raw_container: str = "raw"
    extracted_container: str = "extracted"
    request_deadline_s: float = 90.0
    max_retries: int = 3
    data_dir: Path = ROOT / "data"
    runs_dir: Path = ROOT / "runs"


@lru_cache
def get_settings() -> Settings:
    return Settings(
        subscription_id=_env("AZURE_SUBSCRIPTION_ID"),
        resource_group=_env("AZURE_RESOURCE_GROUP"),
        ai_services_name=_env("AZURE_AI_SERVICES_NAME"),
        ai_endpoint=_env("AZURE_AI_ENDPOINT").rstrip("/"),
        openai_endpoint=_env("AZURE_OPENAI_ENDPOINT").rstrip("/"),
        project_name=_env("AZURE_AI_PROJECT_NAME"),
        project_endpoint=_env("AZURE_AI_PROJECT_ENDPOINT"),
        search_endpoint=_env("AZURE_SEARCH_ENDPOINT").rstrip("/"),
        storage_account=_env("AZURE_STORAGE_ACCOUNT"),
        blob_endpoint=_env("AZURE_STORAGE_BLOB_ENDPOINT").rstrip("/"),
        storage_resource_id=_env("AZURE_STORAGE_RESOURCE_ID"),
        reasoning_deployment=_env("REASONING_DEPLOYMENT", "gpt-5-mini"),
        agent_deployment=_env("AGENT_DEPLOYMENT", "gpt-4.1-mini"),
        embedding_deployment=_env("EMBEDDING_DEPLOYMENT", "text-embedding-3-large"),
        cu_api_version=_env("CU_API_VERSION", "2025-11-01"),
        cu_preview_api_version=_env("CU_PREVIEW_API_VERSION", "2026-06-01-preview"),
        request_deadline_s=float(_env("REQUEST_DEADLINE_S", "90")),
        max_retries=int(_env("MAX_RETRIES", "3")),
    )
