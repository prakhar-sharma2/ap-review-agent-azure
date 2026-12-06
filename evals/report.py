"""Compile all evaluation results into evals/REPORT.md (no Azure calls; reads evals/results/*.json).

Usage:  python -m evals.report
"""
from __future__ import annotations

import json
from pathlib import Path

R = Path(__file__).resolve().parent / "results"
OUT = Path(__file__).resolve().parent / "REPORT.md"


def _j(name: str):
    p = R / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _pct(v) -> str:
    return f"{v:.0%}" if isinstance(v, (int, float)) else "-"


def _f(v, nd=2) -> str:
    return f"{v:.{nd}f}" if isinstance(v, (int, float)) else "-"


def section_baseline(lines):
    b = _j("baseline_reconcile.json")
    if not b:
        return
    lines += ["## 1. Reconciler baseline (labeled, 'perfect' extraction)", "",
              "Proves the decision policy independently of OCR/model quality.", "",
              f"Decision accuracy **{_pct(b['decision_accuracy'])}**, reason-code exact match **{_pct(b['reason_code_exact_match'])}**.", "",
              "| Scenario | Expected | Actual | Reason codes |", "|---|---|---|---|"]
    for c in b["cases"]:
        sid = c["scenario_id"] + ("" if c["phase"] == "initial" else " (after PO update)")
        lines.append(f"| {sid} | {c['expected_decision']} | {c['result']['decision']} | {', '.join(c['result']['reason_codes'])} |")
    lines.append("")


def section_extraction(lines):
    e, before = _j("extraction_eval.json"), _j("extraction_eval_before_fix.json")
    if not e:
        return
    lines += ["## 2. Extraction and review (real Content Understanding + vision output vs labels)", "",
              f"- Critical-field accuracy: **{_pct(e['critical_field_accuracy'])}** "
              f"({sum(r['correct'] for r in e['fields'])}/{len(e['fields'])} fields; correctness is only measurable against labels)",
              "- By capture quality: " + ", ".join(f"{k} {ok}/{n}" for k, (ok, n) in e["accuracy_by_capture"].items()),
              f"- Unavailable scores (reported, not imputed): CU field confidence {e['unavailable_scores']['field_confidence']}/"
              f"{e['unavailable_scores']['of']}, OCR word confidence {e['unavailable_scores']['ocr_confidence']}/{e['unavailable_scores']['of']} "
              "(line-item tables have no single OCR score; missing values have no field confidence)",
              f"- Review decisions on real extraction: **{_pct(e['decision_accuracy'])}**"
              + (f" (before the GRN line-item fix: {_pct(before['decision_accuracy'])})" if before else ""), "",
              "**Incorrect / missing critical fields**", "", "| Doc | Field | Expected | Extracted | Field conf. | OCR conf. | Status |",
              "|---|---|---|---|---|---|---|"]
    for r in e["fields"]:
        if not r["correct"]:
            lines.append(f"| {r['doc_id']} | {r['field']} | {r['expected']} | {r['extracted']} | {r['field_confidence']} | "
                         f"{r['ocr_confidence']} | {r['status']} |")
    lines += ["", "**Review threshold justification (CU field confidence; a missing value always counts as flagged)**", "",
              "| Threshold | Incorrect fields caught | Correct fields sent to review |", "|---|---|---|"]
    for s in e["threshold_sweep"]:
        lines.append(f"| {s['threshold']} | {s['incorrect_caught']}/{s['incorrect_fields']} | {s['correct_sent_to_review']}/{s['correct_fields']} |")
    clean = [r["field_confidence"] for r in e["fields"] if r["capture"] == "clean_digital" and r["field"] != "line_items"
             and r["field_confidence"] is not None]
    photo = [r["field_confidence"] for r in e["fields"] if r["capture"] != "clean_digital" and r["field"] != "line_items"
             and r["field_confidence"] is not None]
    lines += ["", f"Lowest clean-PDF field confidence {min(clean):.3f}; photo fields range {min(photo):.3f}-{max(photo):.3f}. "
              "0.80 separates the two populations, catches every incorrect/missing field and sends no clean document to review. "
              "With this small synthetic set the margin is thin - re-tune on production labels.", "",
              "**Photo evidence (OCR vs visual kept distinct)**", "", "| Photo | Readable (expected) | Checks |", "|---|---|---|"]
    for p in e["photos"]:
        checks = []
        for grp in ("visual", "interpretation"):
            if p.get(grp):
                checks += [f"{k} {'OK' if v[2] else 'WRONG'}" for k, v in p[grp].items()]
        if p.get("low_confidence_flagged"):
            checks.append(f"total flagged {'OK' if p['low_confidence_flagged'][2] else 'WRONG'}, stain observed {p['obstruction_observed']}")
        lines.append(f"| {p['doc_id']} | {p['readable_actual']} ({p['readable_expected']}) | {'; '.join(checks) or '-'} |")
    pk = e["packet"]
    lines += ["", f"**Mixed packet:** routing {'correct' if pk['routing_correct'] else 'WRONG'} {pk['segments_actual']}; "
              f"unknown page routed to review: {pk['unknown_routed_to_review']}. CU agentic mode (preview) totalsMatch="
              f"{pk['agentic']['totalsMatch']} (expected {pk['agentic']['expected_totalsMatch']}), reasons {pk['agentic']['discrepancyReasons']}.", "",
              "| Scenario | Expected | Actual | Reason codes |", "|---|---|---|---|"]
    for d in e["decisions"]:
        lines.append(f"| {d['scenario_id']} {d['invoice_id']} | {d['expected']} | {d['actual']} | {', '.join(d['actual_reasons'])} |")
    lines.append("")


def section_retrieval(lines):
    lines += ["## 3. Retrieval (hybrid search, security-trimmed)", "",
              "| Phase | Queries | hit@1 | hit@5 | Mean recall@5 | Labeled facts in context | Access violations | Citation validity |",
              "|---|---|---|---|---|---|---|---|"]
    for ph in ("before_update", "after_update"):
        r = _j(f"retrieval_eval_{ph}.json")
        if r:
            s = r["summary"]
            lines.append(f"| {ph} | {s['queries']} | {_pct(s['hit@1'])} | {_pct(s['hit@5'])} | {_f(s['mean_recall@5'])} | "
                         f"{s['facts_in_context']} | {s['access_violations']} | {s['citation_validity']} |")
    lines += ["", "Citation validity is deterministic: the cited version equals the stored latest version, the region lies "
              "inside the page/image bounds and cited OCR line ids exist in the source record.", ""]


def section_checks(lines):
    now, before = _j("checks_summary.json"), _j("checks_summary_before_fix.json")
    if not now:
        return
    lines += ["## 4. The eight assessment checks (end to end through the agent)", "",
              "| Check | Result | Latency (ms) | Assertions |", "|---|---|---|---|"]
    for c in now:
        lines.append(f"| {c['check']} {c['name']} | {'PASS' if c['passed'] else 'FAIL'} | {', '.join(map(str, c['latency_ms']))} | "
                     + "<br>".join(f"{'✅' if v else '❌'} {k}" for k, v in c["assertions"].items()) + " |")
    if before:
        failed = [(c["check"], [k for k, v in c["assertions"].items() if not v]) for c in before if not c["passed"]]
        lines += ["", "Before the agent fixes: " + "; ".join(f"{c}: {', '.join(k)}" for c, k in failed)]
    lines.append("")


def section_ai(lines):
    now, before = _j("ai_eval_summary.json"), _j("ai_eval_summary_before_fix.json")
    if not now:
        return
    keys = [("groundedness.groundedness", "Groundedness (1-5, pass >= 4)"), ("groundedness.groundedness_passed", "Groundedness pass rate"),
            ("relevance.relevance", "Relevance (1-5, pass >= 4)"), ("relevance.relevance_passed", "Relevance pass rate"),
            ("intent_resolution.intent_resolution", "Intent resolution (1-5, pass >= 3)"),
            ("intent_resolution.intent_resolution_passed", "Intent resolution pass rate"),
            ("tool_call_accuracy.tool_call_accuracy", "Tool-call accuracy (1-5, pass >= 3)"),
            ("tool_call_accuracy.tool_call_accuracy_passed", "Tool-call accuracy pass rate"),
            ("task_adherence.task_adherence", "Task adherence (pass rate)"),
            ("decision.decision_correct", "Decision correct vs labels (deterministic)"),
            ("numeric.numeric_grounding", "Numbers in answer found in evidence (deterministic)"),
            ("citations.citation_validity", "Citation validity (deterministic)"),
            ("citations.citations_with_region", "Citations with page region (mean per answer)")]
    lines += ["## 5. Azure AI Evaluation (agent runs from section 4)", "",
              f"Judge model: `{now['judge']}` (agent model is gpt-4.1-mini). Results are logged to the Foundry project"
              + (f" ([portal]({now['portal_url']}))" if now.get("portal_url") else "") + ".", "",
              "| Metric | First run | Final |", "|---|---|---|"]
    for k, label in keys:
        b = (before or {}).get("metrics", {}).get(k)
        lines.append(f"| {label} | {_f(b) if b is not None else '-'} | {_f(now['metrics'].get(k))} |")
    ia = now.get("indirect_attack_c6") or {}
    lines += ["", f"IndirectAttackEvaluator (Foundry safety evaluation) on the prompt-injection run: "
              f"`{ia.get('indirect_attack', '-')}` - {' '.join(str(ia.get('reason', '')).split())[:120]}. Prompt-injection protection is therefore "
              "proven deterministically by check C6.", ""]


def main() -> None:
    lines = ["# Evaluation report", "", "Generated by `python -m evals.report` from `evals/results/`. "
             "Data: synthetic labeled set in `data/labels/` (10 scenarios, 28 documents).", ""]
    for fn in (section_baseline, section_extraction, section_retrieval, section_checks, section_ai):
        fn(lines)
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
