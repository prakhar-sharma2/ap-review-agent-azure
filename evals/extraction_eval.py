"""Extraction / review evaluation against labels (real CU + vision output, no LLM judge).

Reports:
  1. Critical-field accuracy per document and overall (correctness vs labels), alongside CU field confidence and
     OCR word confidence for the same field - the three signals are kept distinct; unavailable scores are counted.
  2. Confidence-threshold sweep: for each threshold, how many incorrect/missing fields would be caught vs how many
     correct fields would be needlessly sent to review. Used to justify the review threshold from labels.
  3. Photo evidence: readability, OCR facts and visual observations vs labels.
  4. Packet routing (classify/split) and CU agentic cross-check vs labels.
  5. End-to-end review decisions on real extractions vs labeled decisions.
Usage:  python -m evals.extraction_eval [--source local|blob]
"""
from __future__ import annotations

import argparse
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ap_agent.evidence import EvidenceStore
from ap_agent.identity import SYSTEM_EVAL_USER
from ap_agent.reconcile import Policy, reconcile
from evals.labels_adapter import load

OUT = Path(__file__).resolve().parent / "results"
THRESHOLDS = [0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9]


def _num(v):
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError):
        return None


def _same(expected, actual) -> bool:
    if isinstance(expected, dict) and "normalized" in expected:
        expected = expected["normalized"]
    if actual is None:
        return False
    if isinstance(expected, (int, float)) or _num(expected) is not None and str(expected).replace(".", "").isdigit():
        return _num(expected) == _num(actual)
    return " ".join(str(expected).upper().replace(".", "").split()) == " ".join(str(actual).upper().replace(".", "").split())


def _lines_correct(expected: list[dict], actual: list[dict], keys: dict) -> bool:
    exp = {(li["item_code"],) + tuple(str(_num(li[k]) if k != "item_code" else li[k]) for k in keys.values()) for li in expected}
    act = {(li.get("item_code"),) + tuple(str(_num(li.get(a))) for a in keys) for li in actual}
    return exp == act


FIELD_MAP = {
    "invoice": {"supplier_name": "supplier_name", "invoice_id": "invoice_id", "po_number": "po_number",
                "invoice_date": "invoice_date", "due_date": "due_date", "currency": "currency", "subtotal": "subtotal",
                "tax": "tax", "total": "total"},
    "purchase_order": {"po_number": "po_number", "supplier_name": "supplier_name", "currency": "currency", "total": "total"},
    "goods_receipt": {"grn_number": "doc_number", "po_number": "po_number"},
}
LINE_KEYS = {"invoice": {"quantity": "quantity", "unit_price": "unit_price", "amount": "amount"},
             "purchase_order": {"quantity": "quantity", "unit_price": "unit_price"},
             "goods_receipt": {"qty_received": "qty_received"}}


def field_rows(store_docs: dict) -> tuple[list[dict], list[dict]]:
    rows, docs_summary = [], []
    for meta in load()["documents"]:
        if meta.get("ingest_phase") == "update":
            continue
        units = meta.get("expected_segments") or [{"doc_id": meta["doc_id"], "expected_type": meta["doc_type"],
                                                   "expected_fields": meta.get("expected_fields")}]
        for seg in units:
            t, doc_id, exp = seg["expected_type"], seg.get("doc_id"), seg.get("expected_fields")
            if t not in FIELD_MAP or not exp or meta.get("expected_readable") is False:
                continue
            doc = store_docs.get(doc_id)
            n_ok = n = 0
            for label_key, field_key in FIELD_MAP[t].items():
                if label_key not in exp:
                    continue
                f = (doc or {}).get("fields", {}).get(field_key) or {}
                ok = doc is not None and _same(exp[label_key], f.get("value"))
                rows.append({"doc_id": doc_id, "doc_type": t, "capture": meta["capture_quality"], "field": label_key,
                             "expected": exp[label_key]["normalized"] if isinstance(exp[label_key], dict) else exp[label_key],
                             "extracted": f.get("value"), "raw": f.get("raw"), "correct": ok,
                             "field_confidence": f.get("confidence"), "ocr_confidence": f.get("ocr_confidence"),
                             "status": f.get("status", "missing")})
                n, n_ok = n + 1, n_ok + ok
            li_ok = doc is not None and _lines_correct(exp["line_items"], doc.get("line_items", []), LINE_KEYS[t])
            confs = [li.get("confidence") for li in (doc or {}).get("line_items", []) if li.get("confidence") is not None]
            rows.append({"doc_id": doc_id, "doc_type": t, "capture": meta["capture_quality"], "field": "line_items",
                         "expected": len(exp["line_items"]), "extracted": len((doc or {}).get("line_items", [])),
                         "correct": li_ok, "field_confidence": min(confs) if confs else None, "ocr_confidence": None,
                         "status": "extracted" if doc else "missing"})
            n, n_ok = n + 1, n_ok + li_ok
            docs_summary.append({"doc_id": doc_id, "doc_type": t, "capture": meta["capture_quality"],
                                 "fields_correct": n_ok, "fields_total": n})
    return rows, docs_summary


def threshold_sweep(rows: list[dict]) -> list[dict]:
    scored = [r for r in rows if r["field"] != "line_items"]
    out = []
    for t in THRESHOLDS:
        flagged = lambda r: r["field_confidence"] is None or r["field_confidence"] < t  # noqa: E731
        wrong = [r for r in scored if not r["correct"]]
        right = [r for r in scored if r["correct"]]
        out.append({"threshold": t, "incorrect_fields": len(wrong), "incorrect_caught": sum(flagged(r) for r in wrong),
                    "correct_fields": len(right), "correct_sent_to_review": sum(flagged(r) for r in right)})
    return out


def photo_checks(store_docs: dict) -> list[dict]:
    out = []
    for meta in load()["documents"]:
        if not meta["media_type"].startswith("image/"):
            continue
        doc = store_docs.get(meta["doc_id"]) or {}
        pe = doc.get("photo_evidence") or {}
        exp_readable = meta.get("expected_readable", True)
        row = {"doc_id": meta["doc_id"], "readable_expected": exp_readable, "readable_actual": doc.get("readable"),
               "readable_correct": doc.get("readable") == exp_readable}
        if meta.get("expected_visual"):
            ev = meta["expected_visual"]
            obs = doc.get("observations", {})
            row["visual"] = {
                "cartons": (ev["cartons_visible"], pe.get("cartons_visible"), ev["cartons_visible"] == pe.get("cartons_visible")),
                "damage": (ev["visible_damage"], pe.get("damage_visible"), ev["visible_damage"] == pe.get("damage_visible")),
                "signature": (ev["signature_present"], pe.get("signature_present"), ev["signature_present"] == pe.get("signature_present")),
                "stamp": (ev["stamp_present"], pe.get("stamp_present"), ev["stamp_present"] == pe.get("stamp_present")),
            }
            it = meta["expected_interpretation"]
            got = {li["item_code"]: li.get("qty_received") for li in doc.get("line_items", [])}
            row["interpretation"] = {
                "qty_received": ({li["item_code"]: li["qty_received"] for li in it["line_items"]}, got,
                                 all(got.get(li["item_code"]) == li["qty_received"] for li in it["line_items"])),
                "damage_reported": (it["damage_reported"], obs.get("damage_reported"), it["damage_reported"] == obs.get("damage_reported")),
                "conflicting_evidence": (it["conflicting_evidence"], obs.get("conflicting_evidence"),
                                         it["conflicting_evidence"] == obs.get("conflicting_evidence")),
            }
        if meta.get("expected_low_confidence_fields"):
            flagged = set((doc.get("flags") or {}).get("low_confidence_fields") or [])
            row["low_confidence_flagged"] = (meta["expected_low_confidence_fields"], sorted(flagged),
                                             set(meta["expected_low_confidence_fields"]) <= flagged)
            row["obstruction_observed"] = any(o["kind"] == "stain_or_obstruction" for o in pe.get("visual_observations", []))
        row["ocr_vs_visual"] = {"ocr_lines_cited": sorted({i for o in pe.get("visual_observations", []) for i in o["ocr_line_ids"]}),
                                "visual_observations": [(o["kind"], o["region_source"]) for o in pe.get("visual_observations", [])]}
        out.append(row)
    return out


def packet_checks(store_docs: dict) -> dict:
    meta = next(m for m in load()["documents"] if m.get("doc_type") == "mixed_packet")
    expected = [(s["pages"][0], s["expected_type"]) for s in meta["expected_segments"]]
    actual = sorted((d["segment"]["pages"][0], d["doc_type"] if d["doc_type"] != "delivery_note" else "goods_receipt")
                    for d in store_docs.values() if d.get("packet_id") == meta["doc_id"])
    inv = next((d for d in store_docs.values() if d.get("packet_id") == meta["doc_id"] and d["doc_type"] == "invoice"), {})
    ag = inv.get("agentic_crosscheck") or {}
    exp_ag = meta["expected_agentic"]
    return {"segments_expected": expected, "segments_actual": actual, "routing_correct": expected == actual,
            "unknown_routed_to_review": any(d.get("route") == "needs_review" for d in store_docs.values()
                                            if d.get("packet_id") == meta["doc_id"] and d["doc_type"] == "unknown"),
            "agentic": {"mode": ag.get("mode"), "totalsMatch": ag.get("totalsMatch"), "expected_totalsMatch": exp_ag["totalsMatch"],
                        "totalsMatch_correct": ag.get("totalsMatch") == exp_ag["totalsMatch"],
                        "discrepancyReasons": ag.get("discrepancyReasons"),
                        "mentions_expected_item": any("SG-01" in r for r in ag.get("discrepancyReasons") or [])}}


def decision_checks(store: EvidenceStore, policy: Policy) -> list[dict]:
    out = []
    for sc in load()["scenarios"]:
        case = store.case_for_invoice(sc["invoice_id"], SYSTEM_EVAL_USER)
        res = reconcile(case["invoice"], case["po"], case["receipts"], signals=case["signals"], policy=policy)
        agentic = (case["invoice"].get("agentic_crosscheck") or {}).get("totalsMatch")
        expected, exp_reasons = sc["expected_decision"], sc["expected_reason_codes"]
        au = sc.get("after_update")
        revision = ((case["po"] or {}).get("fields", {}).get("revision") or {}).get("value")
        if au and revision == au["po_version"]:  # the source-update demo has been applied
            expected, exp_reasons = au["expected_decision"], au["expected_reason_codes"]
        out.append({"scenario_id": sc["scenario_id"], "invoice_id": sc["invoice_id"], "expected": expected,
                    "actual": res["decision"], "correct": res["decision"] == expected, "po_revision": revision,
                    "expected_reasons": exp_reasons, "actual_reasons": res["reason_codes"],
                    "reasons_correct": set(res["reason_codes"]) == set(exp_reasons),
                    "agentic_totalsMatch": agentic,
                    "failed_checks": [f"{c['check']}: {c['detail']}" for c in res["checks"] if c["status"] in ("fail", "warn")]})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="blob", choices=["blob", "local"])
    ap.add_argument("--threshold", type=float, default=Policy().field_confidence_threshold)
    args = ap.parse_args()
    store = EvidenceStore(args.source)
    docs = store._load()
    rows, per_doc = field_rows(docs)
    sweep = threshold_sweep(rows)
    photos = photo_checks(docs)
    packet = packet_checks(docs)
    decisions = decision_checks(store, Policy(field_confidence_threshold=args.threshold))

    crit = [r for r in rows]
    acc = sum(r["correct"] for r in crit) / len(crit)
    by_capture = {}
    for r in crit:
        c = by_capture.setdefault(r["capture"], [0, 0])
        c[0] += r["correct"]
        c[1] += 1
    unavailable = {"field_confidence": sum(r["field_confidence"] is None for r in crit),
                   "ocr_confidence": sum(r["ocr_confidence"] is None for r in crit), "of": len(crit)}
    dec_acc = sum(d["correct"] for d in decisions) / len(decisions)

    print(f"== Critical-field accuracy: {acc:.1%} ({sum(r['correct'] for r in crit)}/{len(crit)})")
    for k, (ok, n) in by_capture.items():
        print(f"   {k:<22} {ok}/{n} = {ok / n:.0%}")
    print(f"   unavailable scores: field_confidence {unavailable['field_confidence']}/{len(crit)}, "
          f"ocr_confidence {unavailable['ocr_confidence']}/{len(crit)} (line_items have no single OCR score)")
    print("   incorrect fields:")
    for r in crit:
        if not r["correct"]:
            print(f"     {r['doc_id']:<10} {r['field']:<13} expected={r['expected']!s:<28} got={r['extracted']!s:<28} "
                  f"field_conf={r['field_confidence']} ocr_conf={r['ocr_confidence']} status={r['status']}")
    print("\n== Confidence threshold sweep (CU field confidence; missing value counts as flagged)")
    print("   thr   incorrect caught   correct sent to review")
    for s in sweep:
        print(f"   {s['threshold']:<5} {s['incorrect_caught']}/{s['incorrect_fields']:<15} {s['correct_sent_to_review']}/{s['correct_fields']}")
    print("\n== Photo evidence")
    for p in photos:
        print(f"   {p['doc_id']:<9} readable {p['readable_actual']} (expected {p['readable_expected']}) "
              f"{'OK' if p['readable_correct'] else 'WRONG'}"
              + (f" | visual {({k: v[2] for k, v in p['visual'].items()})}" if p.get("visual") else "")
              + (f" | interpretation {({k: v[2] for k, v in p['interpretation'].items()})}" if p.get("interpretation") else "")
              + (f" | low-conf flagged {p['low_confidence_flagged'][2]}, obstruction observed {p['obstruction_observed']}"
                 if p.get("low_confidence_flagged") else ""))
    print(f"\n== Packet routing: {'OK' if packet['routing_correct'] else 'WRONG'} {packet['segments_actual']} | "
          f"unknown->review {packet['unknown_routed_to_review']} | agentic totalsMatch={packet['agentic']['totalsMatch']} "
          f"({'OK' if packet['agentic']['totalsMatch_correct'] else 'WRONG'}) reasons={packet['agentic']['discrepancyReasons']}")
    print(f"\n== Review decisions on real extraction (threshold {args.threshold}): {dec_acc:.0%}")
    for d in decisions:
        print(f"   {d['scenario_id']} {d['invoice_id']:<9} expected={d['expected']:<19} actual={d['actual']:<19} "
              f"{'OK' if d['correct'] else 'WRONG':<6} reasons={','.join(d['actual_reasons'])}"
              + (f" agentic_totalsMatch={d['agentic_totalsMatch']}" if d["agentic_totalsMatch"] is not None else ""))
        if not d["correct"] or not d["reasons_correct"]:
            for fc in d["failed_checks"]:
                print(f"        - {fc}")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "extraction_eval.json").write_text(json.dumps({
        "critical_field_accuracy": acc, "accuracy_by_capture": by_capture, "unavailable_scores": unavailable,
        "threshold_sweep": sweep, "decision_accuracy": dec_acc, "decisions": decisions, "photos": photos,
        "packet": packet, "per_document": per_doc, "fields": rows}, indent=2, default=str), encoding="utf-8")
    print(f"\nDetails: {OUT / 'extraction_eval.json'}")


if __name__ == "__main__":
    main()
