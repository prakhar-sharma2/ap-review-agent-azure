"""Baseline eval: run the deterministic reconciler on labeled ('perfect') extractions.

If a decision is wrong here, the policy/reconciler is wrong - independent of OCR or model quality.
Usage:  python -m evals.baseline_reconcile
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from ap_agent.reconcile import reconcile
from evals.labels_adapter import case_inputs, load

OUT = Path(__file__).resolve().parent / "results" / "baseline_reconcile.json"


def main() -> int:
    rows, results = [], []
    for sc in load()["scenarios"]:
        variants = [("initial", sc["expected_decision"], sc["expected_reason_codes"])]
        if sc.get("after_update"):
            au = sc["after_update"]
            variants.append(("after_update", au["expected_decision"], au["expected_reason_codes"]))
        for phase, exp_decision, exp_reasons in variants:
            invoice, po, receipts, signals = case_inputs(sc, phase)
            res = reconcile(invoice, po, receipts, signals=signals)
            ok_decision = res["decision"] == exp_decision
            ok_reasons = set(res["reason_codes"]) == set(exp_reasons)
            rows.append((sc["scenario_id"] + ("" if phase == "initial" else "+upd"), exp_decision, res["decision"],
                         ok_decision, ok_reasons, ",".join(res["reason_codes"])))
            results.append({"scenario_id": sc["scenario_id"], "phase": phase, "expected_decision": exp_decision,
                            "expected_reason_codes": exp_reasons, "decision_correct": ok_decision,
                            "reasons_correct": ok_reasons, "result": res})

    print(f"{'case':<10}{'expected':<20}{'actual':<20}{'decision':<10}{'reasons':<9}reason codes")
    for case, exp, act, okd, okr, reasons in rows:
        print(f"{case:<10}{exp:<20}{act:<20}{'OK' if okd else 'WRONG':<10}{'OK' if okr else 'DIFF':<9}{reasons}")
    n = len(rows)
    dec_acc = sum(r[3] for r in rows) / n
    rsn_acc = sum(r[4] for r in rows) / n
    print(f"\nDecision accuracy {dec_acc:.0%} ({sum(r[3] for r in rows)}/{n}); reason-code exact match {rsn_acc:.0%}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"decision_accuracy": dec_acc, "reason_code_exact_match": rsn_acc, "cases": results}, indent=2),
                   encoding="utf-8")
    print(f"Details: {OUT}")
    return 0 if dec_acc == 1.0 else 1


if __name__ == "__main__":
    sys.exit(main())
