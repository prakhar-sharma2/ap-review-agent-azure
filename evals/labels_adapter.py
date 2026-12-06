"""Turn labeled ground truth into normalized documents (the same shape ingestion produces).

Used for (a) the 'perfect extraction' baseline of the reconciler and (b) correctness scoring of real extractions.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

LABELS_DIR = Path(__file__).resolve().parents[1] / "data" / "labels"


@lru_cache
def load(name: str = "labels") -> dict:
    return json.loads((LABELS_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _field(v, conf=1.0) -> dict:
    if isinstance(v, dict) and "normalized" in v:
        return {"value": v["normalized"], "raw": v.get("raw"), "confidence": conf, "source": "label"}
    return {"value": v, "raw": None, "confidence": conf, "source": "label"}


def _invoice(doc_id, exp, meta) -> dict:
    scalars = {k: _field(v) for k, v in exp.items() if k != "line_items"}
    return {
        "doc_id": doc_id, "doc_type": "invoice", "version": meta.get("version", 1), "entity": meta.get("entity"),
        "readable": meta.get("expected_readable", True), "fields": scalars,
        "line_items": [dict(li) for li in exp["line_items"]],
        "flags": {"prompt_injection": bool(meta.get("contains_prompt_injection")),
                  "low_confidence_fields": list(meta.get("expected_low_confidence_fields") or [])},
    }


def _po(doc_id, exp, meta) -> dict:
    return {
        "doc_id": doc_id, "doc_type": "purchase_order", "version": exp.get("revision", meta.get("version", 1)),
        "entity": meta.get("entity"), "readable": True,
        "fields": {k: _field(exp[k]) for k in ("po_number", "supplier_name", "currency", "subtotal", "total", "po_date") if k in exp},
        "line_items": [dict(li) for li in exp["line_items"]],
    }


def _grn(doc_id, exp, meta) -> dict:
    return {
        "doc_id": doc_id, "doc_type": "goods_receipt", "version": meta.get("version", 1), "entity": meta.get("entity"),
        "readable": meta.get("expected_readable", True),
        "fields": {"po_number": _field(exp["po_number"]), "receipt_date": _field(exp.get("receipt_date"))},
        "line_items": [{"item_code": li["item_code"], "qty_received": li["qty_received"], "condition": li.get("condition")}
                       for li in exp["line_items"]],
        "observations": {"damage_reported": False, "conflicting_evidence": False},
    }


def _delivery_note(doc_id, meta) -> dict:
    it = meta["expected_interpretation"]
    return {
        "doc_id": doc_id, "doc_type": "delivery_note", "version": meta.get("version", 1), "entity": meta.get("entity"),
        "readable": it.get("readable", True), "fields": {"po_number": _field(it["po_number"])},
        "line_items": [dict(li) for li in it["line_items"]],
        "observations": {"damage_reported": it["damage_reported"], "conflicting_evidence": it["conflicting_evidence"],
                         **(meta.get("expected_visual") or {})},
    }


def labeled_documents(phase: str = "initial") -> tuple[dict[str, dict], dict]:
    """Return ({doc_id: normalized_doc}, {packet_id: {unknown_pages: [...]}}) as of an ingest phase.

    phase='initial' ignores documents from the update batch; phase='after_update' lets newer versions win.
    """
    docs: dict[str, dict] = {}
    packets: dict[str, dict] = {}
    for meta in load()["documents"]:
        if phase == "initial" and meta.get("ingest_phase") == "update":
            continue
        segments = meta.get("expected_segments")
        units = segments if segments else [{"doc_id": meta["doc_id"], "expected_type": meta["doc_type"],
                                            "expected_fields": meta.get("expected_fields")}]
        for seg in units:
            t, doc_id, exp = seg["expected_type"], seg.get("doc_id"), seg.get("expected_fields")
            if t == "unknown":
                packets.setdefault(meta["doc_id"], {"unknown_pages": []})["unknown_pages"] += seg["pages"]
                continue
            if t == "invoice":
                doc = _invoice(doc_id, exp, meta)
            elif t == "purchase_order":
                doc = _po(doc_id, exp, meta)
            elif t == "goods_receipt":
                doc = _grn(doc_id, exp, meta)
            elif t == "delivery_note":
                doc = _delivery_note(doc_id, meta)
            else:
                continue
            doc["source_file"] = meta["file"]
            if segments:
                doc["packet_id"] = meta["doc_id"]
            prev = docs.get(doc_id)
            if prev is None or doc.get("version", 1) >= prev.get("version", 1):
                docs[doc_id] = doc
    return docs, packets


def case_inputs(scenario: dict, phase: str = "initial") -> tuple[dict, dict | None, list[dict], dict]:
    docs, packets = labeled_documents(phase)
    invoice = docs[scenario["invoice_id"]]
    po = docs.get(scenario["po_id"])
    receipts = [docs[r] for r in scenario["receipt_ids"] if r in docs]
    signals = {}
    packet_id = invoice.get("packet_id")
    if packet_id and packets.get(packet_id, {}).get("unknown_pages"):
        signals = {"packet_id": packet_id, "unknown_segments": [f"page {p}" for p in packets[packet_id]["unknown_pages"]]}
    return invoice, po, receipts, signals
