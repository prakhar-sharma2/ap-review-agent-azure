"""Evidence store over extracted records (Blob 'extracted/docs/*.json'), with access enforcement.

Exact-ID lookups (invoice -> PO -> receipts) are deterministic here; free-text retrieval uses Azure AI Search.
Every read is filtered by the caller's groups. Unauthorized and missing documents produce the same error,
so the response does not reveal whether a document exists.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .azure_clients import blob_service
from .config import get_settings
from .identity import User
from .resilience import Deadline, call_with_retry

RECEIPT_TYPES = ("goods_receipt", "delivery_note")


class NotFoundOrDenied(Exception):
    """Raised for both missing and unauthorized evidence (no existence oracle)."""


class EvidenceStore:
    def __init__(self, source: str = "blob", ttl_s: float = 30.0):
        self.source, self.ttl_s = source, ttl_s
        self._docs: dict[str, dict] = {}
        self._loaded_at = 0.0

    def _load(self, deadline: Deadline | None = None) -> dict[str, dict]:
        if self._docs and time.monotonic() - self._loaded_at < self.ttl_s:
            return self._docs
        s = get_settings()
        docs: dict[str, dict] = {}
        if self.source == "local":
            for p in Path(s.runs_dir / "extracted").glob("*.json"):
                d = json.loads(p.read_text(encoding="utf-8"))
                docs[d["doc_id"]] = d
        else:
            def _read():
                from concurrent.futures import ThreadPoolExecutor
                container = blob_service().get_container_client(s.extracted_container)
                names = [b.name for b in container.list_blobs(name_starts_with="docs/")]
                with ThreadPoolExecutor(8) as ex:
                    loaded = ex.map(lambda n: json.loads(container.get_blob_client(n).download_blob().readall()), names)
                return {d["doc_id"]: d for d in loaded}
            docs = call_with_retry(_read, name="blob.evidence", deadline=deadline or Deadline(60))
        self._docs, self._loaded_at = docs, time.monotonic()
        return docs

    def invalidate(self) -> None:
        self._docs = {}

    @staticmethod
    def allowed(doc: dict, user: User) -> bool:
        return bool(set(doc.get("allowed_groups") or []) & set(user.groups))

    def get(self, doc_id: str, user: User, deadline: Deadline | None = None) -> dict:
        doc = self._load(deadline).get(doc_id)
        if doc is None or not self.allowed(doc, user):
            raise NotFoundOrDenied(f"{doc_id}: not found or not authorized")
        return doc

    def visible(self, user: User, deadline: Deadline | None = None) -> list[dict]:
        return [d for d in self._load(deadline).values() if self.allowed(d, user)]

    def case_for_invoice(self, invoice_id: str, user: User, deadline: Deadline | None = None) -> dict:
        """Assemble invoice + PO + receipts (+ routing signals). All parts are ACL-filtered."""
        invoice = self.get(invoice_id, user, deadline)
        if invoice.get("doc_type") != "invoice":
            raise NotFoundOrDenied(f"{invoice_id}: not found or not authorized")
        po_number = (invoice.get("fields", {}).get("po_number") or {}).get("value")
        visible = self.visible(user, deadline)
        po = next((d for d in visible if d["doc_type"] == "purchase_order" and d["doc_id"] == po_number), None)
        receipts = [d for d in visible if d["doc_type"] in RECEIPT_TYPES
                    and (d.get("fields", {}).get("po_number") or {}).get("value") == po_number]
        signals = {}
        if invoice.get("flags", {}).get("unknown_segments"):
            signals = {"packet_id": invoice.get("packet_id"), "unknown_segments": invoice["flags"]["unknown_segments"]}
        return {"invoice": invoice, "po": po, "receipts": sorted(receipts, key=lambda d: d["doc_id"]), "signals": signals}
