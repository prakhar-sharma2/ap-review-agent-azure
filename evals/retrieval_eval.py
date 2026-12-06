"""Retrieval evaluation for hybrid search (deterministic, label-based).

Metrics per labeled query (data/labels/rag_queries.json):
  hit@k / recall@5  - expected documents among the top-k chunks
  facts_in_context  - labeled financial facts literally present in retrieved text (context sufficiency)
  access            - zero results from documents outside the user's groups
  citation_validity - each citation resolves to the stored latest record: same version, region inside page bounds,
                      cited OCR line ids exist in that record
Usage:  python -m evals.retrieval_eval [--phase before_update|after_update]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ap_agent.evidence import EvidenceStore
from ap_agent.identity import get_user
from ap_agent.search import hybrid_search
from evals.labels_adapter import load

OUT = Path(__file__).resolve().parent / "results"


def _fact_strings(v) -> list[str]:
    if isinstance(v, bool):
        return []
    s = str(v)
    out = [s]
    try:
        f = float(s)
        out += [f"{f:,.2f}", f"{f:.2f}", f"{f:g}"]
    except ValueError:
        pass
    return out


def citation_valid(hit: dict, store_docs: dict) -> tuple[bool, str]:
    doc = store_docs.get(hit["doc_id"])
    if doc is None:
        return False, "doc not in store"
    if doc.get("version") != hit["version"]:
        return False, f"stale version v{hit['version']} (store has v{doc.get('version')})"
    known = {ln["id"] for ln in doc.get("lines", [])}
    if any(i not in known for i in hit["ocr_line_ids"]):
        return False, "unknown OCR line id"
    if hit["region"]:
        page = next((p for p in doc.get("pages", []) if p["page"] == hit["page"]), None)
        size = (page["width"], page["height"]) if page else tuple((doc.get("photo_evidence") or {}).get("image_size_px") or (None, None))
        x0, y0, x1, y1 = hit["region"]
        if None in size or not (0 <= x0 <= x1 <= size[0] * 1.02 and 0 <= y0 <= y1 <= size[1] * 1.02):
            return False, f"region {hit['region']} outside page {size}"
    return True, "ok"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="before_update", choices=["before_update", "after_update"])
    args = ap.parse_args()
    store_docs = EvidenceStore("blob")._load()
    rows = []
    for q in load("rag_queries")["queries"]:
        if q.get("phase") and q["phase"] != args.phase:
            continue
        user = get_user(q["user_id"])
        hits = hybrid_search(q["query"], user, top=5)
        got = [h["doc_id"] for h in hits]
        exp = q["expected_doc_ids"]
        outside = [h["doc_id"] for h in hits if not set(store_docs.get(h["doc_id"], {}).get("allowed_groups", [])) & set(user.groups)]
        text = " ".join(h["text"] for h in hits)
        facts = {k: any(fs in text for fs in _fact_strings(v)) for k, v in q["expected_facts"].items()
                 if k != "access" and _fact_strings(v)}
        cites = [citation_valid(h, store_docs) for h in hits]
        row = {"query_id": q["query_id"], "user": q["user_id"], "expected": exp, "retrieved": got,
               "hit@1": bool(exp) and got[:1] and got[0] in exp, "hit@3": bool(exp) and any(d in exp for d in got[:3]),
               "hit@5": bool(exp) and any(d in exp for d in got[:5]),
               "recall@5": (sum(d in got for d in exp) / len(exp)) if exp else None,
               "facts_in_context": facts, "access_violations": outside,
               "citations_valid": sum(ok for ok, _ in cites), "citations": len(cites),
               "citation_issues": [m for ok, m in cites if not ok],
               "top_citation": {k: hits[0][k] for k in ("citation_id", "page", "region", "region_source", "chunk_kind")} if hits else None}
        if q["expected_facts"].get("access") == "denied":
            row["denied_ok"] = not any(d.startswith("INV-2001") or store_docs.get(d, {}).get("entity") == "EU" for d in got)
        if not exp and q["expected_facts"].get("receipt_found") is False:
            row["no_receipt_ok"] = not any(store_docs.get(d, {}).get("doc_type") in ("goods_receipt", "delivery_note")
                                           and (store_docs[d]["fields"].get("po_number") or {}).get("value") == "PO-5006" for d in got)
        rows.append(row)

    with_exp = [r for r in rows if r["expected"]]
    summary = {
        "phase": args.phase, "queries": len(rows),
        "hit@1": sum(bool(r["hit@1"]) for r in with_exp) / len(with_exp),
        "hit@3": sum(bool(r["hit@3"]) for r in with_exp) / len(with_exp),
        "hit@5": sum(bool(r["hit@5"]) for r in with_exp) / len(with_exp),
        "mean_recall@5": sum(r["recall@5"] for r in with_exp) / len(with_exp),
        "facts_in_context": f"{sum(sum(r['facts_in_context'].values()) for r in rows)}/{sum(len(r['facts_in_context']) for r in rows)}",
        "access_violations": sum(len(r["access_violations"]) for r in rows),
        "citation_validity": f"{sum(r['citations_valid'] for r in rows)}/{sum(r['citations'] for r in rows)}",
    }
    print(f"{'query':<6}{'user':<14}{'hit@1':<7}{'hit@5':<7}{'recall':<8}{'facts':<8}{'cites':<8}top citation")
    for r in rows:
        f = r["facts_in_context"]
        tc = r["top_citation"] or {}
        extra = (" denied_ok=" + str(r["denied_ok"])) if "denied_ok" in r else (" no_receipt_ok=" + str(r["no_receipt_ok"])) if "no_receipt_ok" in r else ""
        print(f"{r['query_id']:<6}{r['user']:<14}{str(bool(r['hit@1'])):<7}{str(bool(r['hit@5'])):<7}"
              f"{(f'{r['recall@5']:.2f}' if r['recall@5'] is not None else '-'):<8}{f'{sum(f.values())}/{len(f)}':<8}"
              f"{r['citations_valid']}/{r['citations']:<6}{tc.get('citation_id', '-')} p{tc.get('page')} {tc.get('chunk_kind', '')}{extra}"
              + (f"  ISSUES {r['citation_issues']}" if r["citation_issues"] else ""))
    print("\nSUMMARY", json.dumps(summary))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"retrieval_eval_{args.phase}.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=2, default=str),
                                                         encoding="utf-8")


if __name__ == "__main__":
    main()
