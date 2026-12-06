"""Demo D2: a source document update without stale evidence.

  1. Ask for the BH-200 price on PO-5005 and review INV-1005      (expect PO rev 1 @ 50.00 -> reject)
  2. Ingest the revised PO (data/samples/updates/PO-5005.pdf)      (same doc_id, new version; old version -> history/)
  3. Run the indexer (Blob change detection re-projects parent + chunks; old chunks are replaced)
  4. Ask again and re-review                                       (expect rev 2 @ 55.00 -> ready_for_approval,
                                                                    and no citation of the previous version)
Usage:  python -m scripts.demo_source_update [--revert]
"""
from __future__ import annotations

import argparse
import json

from ap_agent.config import get_settings
from ap_agent.evidence import EvidenceStore
from ap_agent.identity import get_user
from ap_agent.ingest import ingest_file
from ap_agent.observability import correlation_scope, setup_logging
from ap_agent.reconcile import reconcile
from ap_agent.search import hybrid_search
from ap_agent.search_index import run_indexer

S = get_settings()
Q = "What is the agreed unit price for bike helmets BH-200 on PO-5005?"


def snapshot(label: str) -> dict:
    user = get_user("u-clerk-us")
    hits = [h for h in hybrid_search(Q, user, top=5) if h["doc_id"] == "PO-5005"]
    store = EvidenceStore("blob")
    po = store.get("PO-5005", user)
    case = store.case_for_invoice("INV-1005", user)
    res = reconcile(case["invoice"], case["po"], case["receipts"], signals=case["signals"])
    bh = next((li for li in po["line_items"] if li["item_code"] == "BH-200"), {})
    print(f"\n== {label}")
    print(f"   stored PO-5005: version v{po['version']}, document revision {po['fields']['revision']['value']}, "
          f"BH-200 unit price {bh.get('unit_price')}")
    for h in hits:
        print(f"   citation {h['citation_id']:<24} v{h['version']} p{h['page']} {h['chunk_kind']:<16} {h['text'][:110]}")
    print(f"   INV-1005 decision: {res['decision']} {res['reason_codes']}")
    return {"po_version": po["version"], "revision": po["fields"]["revision"]["value"], "unit_price": bh.get("unit_price"),
            "cited_versions": sorted({h["version"] for h in hits}), "decision": res["decision"]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--revert", action="store_true", help="re-ingest the original PO revision 1 (resets the demo)")
    args = ap.parse_args()
    setup_logging(S.runs_dir / "demo.log")
    uploads = json.loads((S.data_dir / "samples" / "manifest.json").read_text(encoding="utf-8"))["uploads"]
    target = "S05_amount_mismatch/PO-5005.pdf" if args.revert else "updates/PO-5005.pdf"
    upload = next(u for u in uploads if u["file"] == target)
    with correlation_scope() as cid:
        before = snapshot("BEFORE update")
        print(f"\n-- ingesting {target} (cid={cid})")
        for r in ingest_file(upload, agentic=False):
            print(f"   {r['status']} {r['doc_id']} -> v{r['version']}")
        print("-- running indexer:", {k: v for k, v in run_indexer().items() if k in ("status", "processed", "failed")})
        after = snapshot("AFTER update")
    stale = [v for v in after["cited_versions"] if v != after["po_version"]]
    print(f"\nRESULT version {before['po_version']} -> {after['po_version']}, price {before['unit_price']} -> {after['unit_price']}, "
          f"decision {before['decision']} -> {after['decision']}, stale citations: {stale or 'none'}")


if __name__ == "__main__":
    main()
