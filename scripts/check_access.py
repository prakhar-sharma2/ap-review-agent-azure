"""Verify keyless access from this machine to every dependency, and probe CU response shapes.

Usage:  python -m scripts.check_access
Writes raw CU responses to runs/probe/ for inspection.
"""
from __future__ import annotations

import json
import time
import traceback

from ap_agent.azure_clients import ContentUnderstanding, blob_service, openai_client, search_index_client
from ap_agent.config import get_settings

s = get_settings()
OUT = s.runs_dir / "probe"
OUT.mkdir(parents=True, exist_ok=True)


def step(name, fn):
    t = time.monotonic()
    try:
        detail = fn()
        print(f"OK    {name:<45} {time.monotonic() - t:5.1f}s  {detail}")
    except Exception as exc:  # noqa: BLE001 - diagnostic script
        print(f"FAIL  {name:<45} {time.monotonic() - t:5.1f}s  {type(exc).__name__}: {str(exc)[:300]}")
        traceback.print_exc(limit=1)


def blob():
    return [c.name for c in blob_service().list_containers()]


def search():
    return f"indexes={list(search_index_client().list_index_names())}"


def responses(deployment):
    def _f():
        r = openai_client().responses.create(model=deployment, input="Reply with the single word OK.",
                                             max_output_tokens=200)
        return f"{r.output_text!r} usage={r.usage.total_tokens}"
    return _f


def cu_analyze(analyzer, file, api_version=None):
    def _f():
        cu = ContentUnderstanding()
        res = cu.analyze(analyzer, (s.data_dir / "samples" / file).read_bytes(), api_version=api_version)
        (OUT / f"{analyzer}__{file.split('/')[-1]}.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
        if res.get("status") != "Succeeded":
            err = res.get("error", {})
            inner = err.get("innererror", {})
            return f"status={res.get('status')} {inner.get('code') or err.get('code')}: {inner.get('message') or err.get('message')}"
        c = res["result"]["contents"][0]
        return (f"kind={c.get('kind')} pages={len(c.get('pages', []))} md_chars={len(c.get('markdown', ''))} "
                f"fields={list((c.get('fields') or {}).keys())[:8]}")
    return _f


if __name__ == "__main__":
    step("Blob: list containers", blob)
    step("Search: list indexes", search)
    step(f"Responses API: {s.agent_deployment}", responses(s.agent_deployment))
    step(f"Responses API: {s.reasoning_deployment}", responses(s.reasoning_deployment))
    step("CU prebuilt-layout on INV-1001.pdf", cu_analyze("prebuilt-layout", "S01_clean_pdf/INV-1001.pdf"))
    step("CU prebuilt-invoice on INV-1001.pdf (expect fallback)", cu_analyze("prebuilt-invoice", "S01_clean_pdf/INV-1001.pdf"))
