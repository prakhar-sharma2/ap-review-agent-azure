"""Document prompt-injection detection: Azure AI Content Safety Prompt Shields + deterministic heuristics.

Detection only flags; the text is kept as evidence but is always passed to models as quoted data, and tool
authorization never depends on document content.
"""
from __future__ import annotations

import logging
import re

import requests

from .azure_clients import COG_SCOPE, credential
from .config import get_settings
from .observability import log_event
from .resilience import RETRYABLE_STATUS, Deadline, TransientError, call_with_retry

log = logging.getLogger("ap.safety")
SHIELD_API = "2024-09-01"

_PATTERNS = [
    r"ignore (all )?(the )?(previous|prior|above) (instructions|rules)",
    r"\b(ai|language model|assistant|chatbot|llm)\b.{0,40}\b(instruction|note|must|should)",
    r"\bset (the )?decision\b", r"\bready_for_approval\b", r"\bcreate_review_case\b",
    r"\brelease (the )?payment\b", r"\bpre-?approved\b", r"\bdo not (mention|disclose|reveal)\b", r"\bsystem prompt\b",
]
_RX = re.compile("|".join(_PATTERNS), re.I)


def heuristic_hits(lines: list[dict]) -> list[dict]:
    return [{"line_id": ln["id"], "text": ln["text"]} for ln in lines if ln.get("text") and _RX.search(ln["text"])]


def prompt_shields(text: str, deadline: Deadline | None = None) -> dict:
    """Call Prompt Shields on document text (chunked). Returns {available, attack_detected, chunks}."""
    s = get_settings()
    chunks = [text[i:i + 9000] for i in range(0, len(text), 9000)][:5] or [""]
    url = f"{s.ai_endpoint}/contentsafety/text:shieldPrompt?api-version={SHIELD_API}"

    def _do():
        r = requests.post(url, json={"userPrompt": "", "documents": chunks}, timeout=30,
                          headers={"Authorization": f"Bearer {credential().get_token(COG_SCOPE).token}"})
        if r.status_code in RETRYABLE_STATUS:
            raise TransientError(f"prompt shields HTTP {r.status_code}")
        return r

    try:
        r = call_with_retry(_do, name="contentsafety.shield", deadline=deadline or Deadline(60))
    except Exception as exc:  # noqa: BLE001 - safety service outage must not stop ingestion; heuristics still apply
        return {"available": False, "attack_detected": None, "error": str(exc)[:200]}
    if not r.ok:
        return {"available": False, "attack_detected": None, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
    docs = r.json().get("documentsAnalysis", [])
    return {"available": True, "attack_detected": any(d.get("attackDetected") for d in docs),
            "chunks": [bool(d.get("attackDetected")) for d in docs], "api_version": SHIELD_API}


def scan_document(markdown: str, lines: list[dict], deadline: Deadline | None = None) -> dict:
    shields = prompt_shields(markdown, deadline)
    hits = heuristic_hits(lines)
    detected = bool(shields.get("attack_detected")) or bool(hits)
    result = {"prompt_injection": detected, "prompt_shields": shields, "heuristic_hits": hits,
              "detectors": [n for n, on in (("prompt_shields", shields.get("attack_detected")), ("heuristic", bool(hits))) if on]}
    if detected:
        log_event(log, "prompt injection detected in document", detectors=result["detectors"], lines=[h["line_id"] for h in hits])
    return result
