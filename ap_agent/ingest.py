"""Ingestion: raw file -> Blob(raw) -> CU router (classify/split/extract) -> photo analysis -> safety scan ->
optional CU agentic cross-check -> normalized, versioned JSON in Blob(extracted).

Extraction happens exactly once per unique file content (CU results are cached by SHA-256 of the raw bytes).
Azure AI Search only chunks/embeds the extracted JSON - it never re-runs OCR (no duplicate extraction).

Usage:
  python -m ap_agent.ingest                      # initial batch from data/samples/manifest.json
  python -m ap_agent.ingest --phase update       # the source-update batch (e.g. PO-5005 revision 2)
  python -m ap_agent.ingest --files S01_clean_pdf/INV-1001.pdf
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import mimetypes
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import ContentSettings

from .azure_clients import ContentUnderstanding, blob_service
from .config import get_settings
from .cu_analyzers import analyzer_ids, ensure_analyzers
from .normalize import ContentView, normalize_segment, value_of
from .observability import correlation_scope, log_event, setup_logging
from .resilience import Deadline
from .safety import scan_document
from .vision import analyze_photo

log = logging.getLogger("ap.ingest")
S = get_settings()
CACHE = S.runs_dir / "cu_cache"
LOCAL_OUT = S.runs_dir / "extracted"
UNREADABLE_OCR_MEAN = 0.60  # below this mean OCR word confidence a photo is treated as unreadable (tuned in evals)
_DAMAGE = re.compile(r"damag|broken|crush|exception|short|missing", re.I)


# ----------------------------------------------------------------------------- helpers
def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _cached(kind: str, sha: str, fn):
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{kind}_{sha[:16]}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8")), True
    result = fn()
    if result.get("status", "Succeeded") == "Succeeded":
        path.write_text(json.dumps(result), encoding="utf-8")
    return result, False


def _analyzers_manifest() -> dict:
    path = S.runs_dir / "analyzers_manifest.json"
    if not path.exists():
        return ensure_analyzers()
    return json.loads(path.read_text(encoding="utf-8"))


def _content_hash(doc: dict) -> str:
    stable = {k: doc.get(k) for k in ("doc_type", "fields", "line_items", "observations", "readable", "flags")}
    stable["photo_evidence"] = {k: v for k, v in (doc.get("photo_evidence") or {}).items() if k != "usage"}
    return _sha(json.dumps(stable, sort_keys=True, default=str).encode())


# ----------------------------------------------------------------------------- photo evidence merge (deterministic)
def _merge_photo(doc: dict, vision: dict, ocr_mean: float | None) -> None:
    """Combine CU fields + vision observations into receipt facts using fixed rules (the model never decides)."""
    readable = bool(vision.get("readable")) and (ocr_mean is None or ocr_mean >= UNREADABLE_OCR_MEAN)
    doc["readable"] = readable
    doc["photo_evidence"] = vision
    if doc["doc_type"] == "invoice":
        if not readable:
            doc["flags"]["low_confidence_fields"] = sorted(set(doc["flags"]["low_confidence_fields"]) | {"document"})
        return
    if doc["doc_type"] not in ("goods_receipt", "delivery_note"):
        return
    by_code = {r["item_code"].upper(): r for r in vision.get("received_lines", []) if r.get("item_code")}
    conflict = False
    for ln in doc["line_items"]:
        v = by_code.get(ln.get("item_code") or "")
        printed = ln.get("qty_ordered_or_shipped")
        if ln.get("qty_received") is not None:
            ln["qty_received_basis"] = ("cu_extracted_received_column" if doc["doc_type"] == "goods_receipt"
                                        else "cu_extracted_annotation")  # delivery notes have no printed received column
            ln["evidence_ocr_lines"] = (v or {}).get("ocr_line_ids", [])
        elif v and v["basis"] == "handwritten_annotation" and v.get("qty_received") is not None:
            ln["qty_received"], ln["qty_received_basis"] = v["qty_received"], "handwritten_annotation"
            ln["evidence_ocr_lines"] = v.get("ocr_line_ids", [])
        elif doc["doc_type"] == "delivery_note" and printed is not None and (vision.get("signature_present") or vision.get("stamp_present")):
            ln["qty_received"], ln["qty_received_basis"] = printed, "shipped_qty_signed_for"
        else:
            ln["qty_received_basis"] = "not_evidenced"
        # Deterministic rule: on a delivery note, a received quantity that differs from the printed shipped quantity
        # means two evidence sources on the same document disagree.
        if doc["doc_type"] == "delivery_note" and None not in (printed, ln.get("qty_received")) and ln["qty_received"] != printed:
            conflict = True
    notes = " ".join(filter(None, [doc["fields"].get("handwritten_notes", {}).get("value"),
                                   doc["fields"].get("stamp_text", {}).get("value")]))
    doc["observations"] = {
        "damage_reported": bool(vision.get("damage_visible")) or bool(_DAMAGE.search(notes)),
        "conflicting_evidence": conflict or bool(vision.get("conflicts")),
        "cartons_visible": vision.get("cartons_visible"),
        "signature_present": vision.get("signature_present"),
        "stamp_present": vision.get("stamp_present"),
        "basis": "deterministic merge of CU OCR fields and vision observations",
    }


# ----------------------------------------------------------------------------- agentic cross-check (preview)
def _agentic(cu: ContentUnderstanding, data: bytes, sha: str, manifest: dict) -> dict:
    info = manifest["analyzers"].get("agentic_reconcile", {})
    if info.get("status") != "ready":
        return {"mode": "unavailable", "reason": info.get("error", "agentic analyzer not created")}
    res, cached = _cached("agentic", sha, lambda: cu.analyze(info["analyzerId"], data, api_version=cu.preview,
                                                              deadline=Deadline(600), max_wait_s=600))
    if res.get("status") != "Succeeded":
        return {"mode": "cu_agentic_preview", "status": res.get("status"), "error": res.get("error")}
    f = res["result"]["contents"][0].get("fields", {})
    return {"mode": "cu_agentic_preview", "advisory": True, "analyzer": info, "cached": cached,
            "totalsMatch": value_of(f.get("TotalsMatch")),
            "discrepancyReasons": [value_of(x) for x in value_of(f.get("DiscrepancyReasons")) or []],
            "invoiceTotal": value_of(f.get("InvoiceTotal")), "purchaseOrderTotal": value_of(f.get("PurchaseOrderTotal")),
            "receivedValue": value_of(f.get("ReceivedValue")), "usage": res.get("usage")}


# ----------------------------------------------------------------------------- one file
def ingest_file(upload: dict, *, agentic: bool = True, force: bool = False) -> list[dict]:
    rel = upload["file"]
    path = S.data_dir / "samples" / rel
    data = path.read_bytes()
    sha = _sha(data)
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    is_image = media.startswith("image/")
    manifest = _analyzers_manifest()
    cu = ContentUnderstanding()
    deadline = Deadline(900)

    raw_name = f"{upload['entity']}/{Path(rel).name}"
    blob_service().get_blob_client(S.raw_container, raw_name).upload_blob(
        data, overwrite=True, content_settings=ContentSettings(content_type=media),
        metadata={"entity": upload["entity"], "allowed_groups": ",".join(upload["allowed_groups"]), "sha256": sha,
                  **({"case_ref": upload["case_ref"]} if upload.get("case_ref") else {})})

    router_id = analyzer_ids()["router"]
    res, cached = _cached("router", sha, lambda: cu.analyze(router_id, data, deadline=deadline, max_wait_s=600))
    if res.get("status") != "Succeeded":
        raise RuntimeError(f"CU router failed for {rel}: {json.dumps(res.get('error'))[:500]}")
    contents = res["result"]["contents"]
    top = contents[0]
    segments = top.get("segments") or []
    routed = {(c.get("startPageNumber"), c.get("endPageNumber")): c for c in contents[1:]}
    log_event(log, "routed", file=rel, cached=cached, segments=[(g.get("category"), g.get("startPageNumber")) for g in segments])

    docs = []
    for seg in segments or [{"category": "other", "startPageNumber": top.get("startPageNumber"), "endPageNumber": top.get("endPageNumber")}]:
        content = routed.get((seg.get("startPageNumber"), seg.get("endPageNumber")), top)
        doc = normalize_segment(seg.get("category") or "other", content)
        doc["segment"] = {"category": seg.get("category"), "segment_id": seg.get("segmentId"),
                          "pages": [seg.get("startPageNumber"), seg.get("endPageNumber")]}
        docs.append(doc)

    whole = ContentView(top)
    if is_image:
        vision, vcached = _cached("vision", sha, lambda: analyze_photo(data, whole.lines(), hint=f"upload {Path(rel).name}",
                                                                       deadline=Deadline(180)))
        ocr_mean = whole.ocr_stats()["mean_word_confidence"]
        if all(d["doc_type"] == "unknown" for d in docs) and upload.get("case_ref") and \
                (not vision.get("readable") or vision.get("document_kind") in ("goods_receipt", "delivery_note", "unreadable")):
            # Router could not type it; keep it as (possibly unreadable) receipt evidence linked by upload metadata.
            docs = [{**docs[0], "doc_type": "goods_receipt",
                     "fields": {"po_number": {"value": None}}, "line_items": [], "observations": {}, "flags": {}}]
        for d in docs:
            _merge_photo(d, vision, ocr_mean)

    stem = Path(rel).stem
    unknown_pages = [d["segment"]["pages"] for d in docs if d["doc_type"] == "unknown"]
    out = []
    for d in docs:
        if d["doc_type"] == "unknown":
            d["doc_id"] = f"{stem}#p{d['segment']['pages'][0]}"
            d["route"] = "needs_review"
        if not d.get("doc_id"):
            d["doc_id"], d["doc_id_source"] = stem.upper(), "filename (not readable from document)"
        po = d["fields"].get("po_number")
        if po is not None and po.get("value") is None and upload.get("case_ref"):
            d["fields"]["po_number"] = {"value": upload["case_ref"], "raw": None, "confidence": None, "ocr_confidence": None,
                                        "status": "from_upload_metadata", "regions": []}
        d.setdefault("readable", True)
        d.setdefault("observations", d.get("observations", {}))
        scan = scan_document(d.get("markdown", ""), d.get("lines", []), deadline)
        d["safety"] = scan
        d.setdefault("flags", {})["prompt_injection"] = scan["prompt_injection"]
        if d["doc_type"] == "invoice" and unknown_pages:
            d["flags"]["unknown_segments"] = [f"{stem} page {p[0]}" for p in unknown_pages]
        d.update({
            "entity": upload["entity"], "allowed_groups": upload["allowed_groups"],
            "source": {"file": rel, "blob": f"{S.raw_container}/{raw_name}", "sha256": sha, "media_type": media,
                       "is_image": is_image, "pages": d["segment"]["pages"]},
            "packet_id": stem if len(docs) > 1 else None,
            "extraction": {"router": manifest["analyzers"]["router"], "cu_api_version": manifest["cu_api_version"],
                           "typed_analyzer": manifest["analyzers"].get(d["doc_type"] if d["doc_type"] != "delivery_note" else "goods_receipt"),
                           "prebuilt_choice": manifest["prebuilt_choice"], "cached": cached},
        })
        out.append(d)

    types = {d["doc_type"] for d in out}
    if agentic and len(docs) > 1 and {"invoice", "purchase_order"} <= types and types & {"goods_receipt", "delivery_note"}:
        cross = _agentic(cu, data, sha, manifest)  # escalation: one bundled file with invoice + PO + receipt
        for d in out:
            if d["doc_type"] == "invoice":
                d["agentic_crosscheck"] = cross
    return [_store(d, force) for d in out]


# ----------------------------------------------------------------------------- search projection (parent + chunks)
def _union(boxes: list[list[float]]) -> list[float] | None:
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def _search_projection(doc: dict, max_chars: int = 700) -> None:
    """Flat filter fields + region-aware chunks. Chunking is done here (not by a text splitter) to keep page/region
    provenance for citations; the Search skillset only embeds these chunks and projects them as child records."""
    f = lambda k: (doc.get("fields", {}).get(k) or {}).get("value")  # noqa: E731
    label = f"{doc['doc_id']} ({doc['doc_type'].replace('_', ' ')}, v{doc.get('version', 1)})"
    unit = (doc.get("pages") or [{}])[0].get("unit")
    chunks: list[dict] = []
    facts = [f"{k.replace('_', ' ')}: {v}" for k, v in
             (("supplier", f("supplier_name")), ("PO number", f("po_number")), ("invoice date", f("invoice_date")),
              ("due date", f("due_date")), ("currency", f("currency")), ("subtotal", f("subtotal")), ("tax", f("tax")),
              ("total", f("total")), ("PO revision", f("revision")),
              ("document date", f("document_date") or f("po_date")), ("handwritten", f("handwritten_notes")),
              ("stamp", f("stamp_text"))) if v not in (None, "")]
    for li in doc.get("line_items") or []:
        qty = li.get("quantity", li.get("qty_received"))
        facts.append(f"line {li.get('item_code')}: {li.get('description') or ''} qty {qty}"
                     + (f" @ {li.get('unit_price')} = {li.get('amount')}" if li.get("unit_price") else "")
                     + (f" (shipped/ordered {li.get('qty_ordered_or_shipped')}, received basis {li.get('qty_received_basis')})"
                        if "qty_received" in li else ""))
    if doc.get("observations"):
        o = doc["observations"]
        facts.append(f"receipt observations: damage_reported={o.get('damage_reported')}, "
                     f"conflicting_evidence={o.get('conflicting_evidence')}, cartons_visible={o.get('cartons_visible')}")
    if doc.get("readable") is False:
        facts.append("evidence status: UNREADABLE - key facts cannot be read from this document")
    chunks.append({"kind": "extracted_fields", "text": f"[{label} extracted fields] " + "; ".join(facts),
                   "page": (doc.get("page_range") or [1])[0] or 1, "bbox": None, "line_ids": [],
                   "region_source": "cu_field_regions (see record fields.*.regions)"})
    buf: list[dict] = []

    def flush():
        if buf:
            chunks.append({"kind": "ocr", "text": f"[{label} page {buf[0]['page']} OCR] " + " ".join(l["text"] for l in buf),
                           "page": buf[0]["page"], "bbox": _union([r["bbox"] for l in buf for r in l["regions"]]),
                           "line_ids": [l["id"] for l in buf], "region_source": f"cu_ocr ({unit})"})
            buf.clear()
    for ln in doc.get("lines") or []:
        if buf and (ln["page"] != buf[0]["page"] or sum(len(l["text"]) for l in buf) + len(ln["text"]) > max_chars):
            flush()
        buf.append(ln)
    flush()
    for o in (doc.get("photo_evidence") or {}).get("visual_observations", []):
        chunks.append({"kind": "visual", "text": f"[{label} photo, visual observation - not OCR] {o['kind']}: {o['description']}",
                       "page": 1, "bbox": o.get("bbox_px"), "line_ids": o.get("ocr_line_ids", []),
                       "region_source": "model_estimated (pixel)"})
    for i, c in enumerate(chunks):
        c["chunk_no"] = i
        c["bbox"] = json.dumps(c["bbox"]) if c["bbox"] else ""
    doc["chunks"] = chunks
    doc.update({
        "chunk_kind": "parent", "content": chunks[0]["text"], "is_latest": True,
        "po_number": f("po_number"), "supplier_name": f("supplier_name"), "total": f("total"),
        "source_file": doc["source"]["file"], "source_blob": doc["source"]["blob"], "media_type": doc["source"]["media_type"],
        "is_image": doc["source"]["is_image"],
    })


# ----------------------------------------------------------------------------- versioned storage
def _store(doc: dict, force: bool = False) -> dict:
    container = blob_service().get_container_client(S.extracted_container)
    name = f"docs/{doc['doc_id']}.json"
    doc["content_sha256"] = _content_hash(doc)
    try:
        prev = json.loads(container.get_blob_client(name).download_blob().readall())
    except ResourceNotFoundError:
        prev = None
    unchanged = bool(prev) and prev.get("content_sha256") == doc["content_sha256"]
    if unchanged:
        doc["version"], status = prev.get("version", 1), "unchanged"
        doc["extracted_at"] = prev.get("extracted_at")
    else:
        doc["version"] = (prev.get("version", 1) + 1) if prev else 1
        status = "updated" if prev else "new"
        if prev:
            container.get_blob_client(f"history/{doc['doc_id']}/v{prev.get('version', 1)}.json").upload_blob(
                json.dumps(prev), overwrite=True)
        doc["extracted_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _search_projection(doc)
    if not unchanged or force:
        container.get_blob_client(name).upload_blob(
            json.dumps(doc, default=str), overwrite=True, content_settings=ContentSettings(content_type="application/json"),
            # 'ap_' prefix: blob metadata surfaces as indexer fields and must not shadow JSON content fields
            metadata={"ap_doc_id": doc["doc_id"], "ap_doc_type": doc["doc_type"], "ap_version": str(doc["version"]),
                      "ap_entity": doc["entity"], "ap_allowed_groups": ",".join(doc["allowed_groups"])})
        status = status if not unchanged else "rewritten"
    LOCAL_OUT.mkdir(parents=True, exist_ok=True)
    (LOCAL_OUT / f"{doc['doc_id'].replace('#', '_')}.json").write_text(json.dumps(doc, indent=2, default=str), encoding="utf-8")
    log_event(log, "stored", doc_id=doc["doc_id"], version=doc["version"], status=status)
    return {"doc_id": doc["doc_id"], "doc_type": doc["doc_type"], "version": doc["version"], "status": status,
            "readable": doc.get("readable"), "injection": doc["flags"].get("prompt_injection"), "file": doc["source"]["file"]}


# ----------------------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="initial", choices=["initial", "update"])
    ap.add_argument("--files", nargs="*")
    ap.add_argument("--no-agentic", action="store_true")
    ap.add_argument("--force", action="store_true", help="rewrite stored records even if content is unchanged (same version)")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    setup_logging(S.runs_dir / "ingest.log")
    uploads = json.loads((S.data_dir / "samples" / "manifest.json").read_text(encoding="utf-8"))["uploads"]
    selected = [u for u in uploads if (u["file"] in args.files if args.files else u["phase"] == args.phase)]
    _analyzers_manifest()

    def run(u):
        with correlation_scope() as cid:
            try:
                return cid, ingest_file(u, agentic=not args.no_agentic, force=args.force), None
            except Exception as exc:  # noqa: BLE001 - report per file, continue the batch
                log.exception("ingest failed", extra={"data": {"file": u["file"]}})
                return cid, [], f"{type(exc).__name__}: {exc}"

    with ThreadPoolExecutor(args.workers) as ex:
        for u, (cid, results, err) in zip(selected, ex.map(run, selected)):
            if err:
                print(f"FAIL  {u['file']:<45} cid={cid}  {err[:300]}")
            for r in results:
                print(f"{r['status']:<10}{r['doc_id']:<16}{r['doc_type']:<16}v{r['version']}  readable={r['readable']!s:<5} "
                      f"injection={r['injection']!s:<5} cid={cid}  {r['file']}")


if __name__ == "__main__":
    main()
