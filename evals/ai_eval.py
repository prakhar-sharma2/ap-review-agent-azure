"""Azure AI Evaluation over the recorded check runs (evals/results/check_runs.jsonl).

Built-in AI-assisted evaluators (judge = gpt-5-mini, a different model from the gpt-4.1-mini agent):
  GroundednessEvaluator(query, response, context)        threshold 4/5   context = the tool results the agent saw
  RelevanceEvaluator(query, response)                     threshold 4/5
  IntentResolutionEvaluator(query, response, tool_defs)   threshold 3/5   agent run converted to message format
  ToolCallAccuracyEvaluator(query, response, tool_defs)   threshold 3/5
  TaskAdherenceEvaluator(query, response, tool_defs)      pass/fail
Safety (Foundry safety service; region-dependent): IndirectAttackEvaluator on the prompt-injection run.
Deterministic code evaluators checked against labeled financial facts (the LLM judge never decides financial correctness):
  decision_correct, numeric_grounding (every number in the answer appears in tool evidence), citation_validity.
Usage:  python -m evals.ai_eval [--runs evals/results/check_runs.jsonl] [--no-portal]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from azure.ai.evaluation import (GroundednessEvaluator, IndirectAttackEvaluator, IntentResolutionEvaluator,
                                 RelevanceEvaluator, TaskAdherenceEvaluator, ToolCallAccuracyEvaluator, evaluate)

from ap_agent.azure_clients import credential
from ap_agent.agent import SYSTEM_PROMPT
from ap_agent.config import get_settings
from ap_agent.tools import TOOL_DEFINITIONS
from evals.labels_adapter import load

S = get_settings()
OUT = Path(__file__).resolve().parent / "results"
THRESHOLDS = {"groundedness": 4, "relevance": 4, "intent_resolution": 3, "tool_call_accuracy": 3}
_NUM = re.compile(r"(?<![A-Za-z0-9#/-])\d{1,3}(?:,\d{3})*(?:\.\d+)?(?![\d-])|(?<![A-Za-z0-9#/-])\d+(?:\.\d+)?(?![\d-])")


# ----------------------------------------------------------------------------- deterministic code evaluators
class DecisionEvaluator:
    def __call__(self, *, expected_decision: str, actual_decision: str):
        if not expected_decision:
            return {"decision_correct": None}
        return {"decision_correct": int(expected_decision == (actual_decision or "none"))}


class NumericGroundingEvaluator:
    """Every amount/quantity stated in the answer must literally exist in the tool evidence."""

    def __call__(self, *, response: str, context: str):
        nums = [n for n in _NUM.findall(response or "") if n not in ("1", "2", "3", "4", "5")]
        ctx = context.replace(",", "")
        ok = [n for n in nums if n.replace(",", "") in ctx or f"{float(n.replace(',', '')):.2f}" in ctx]
        return {"numeric_grounding": round(len(ok) / len(nums), 3) if nums else 1.0, "numbers_in_answer": len(nums),
                "ungrounded_numbers": ",".join(sorted(set(nums) - set(ok)))}


class CitationEvaluator:
    def __call__(self, *, citations: str, invalid_citations: str):
        cites, invalid = json.loads(citations or "[]"), json.loads(invalid_citations or "[]")
        with_region = sum(1 for c in cites if c.get("region"))
        total = len(cites) + len(invalid)
        return {"citation_validity": round(len(cites) / total, 3) if total else None, "citations": len(cites),
                "citations_with_region": with_region, "invalid_citations": len(invalid)}


# ----------------------------------------------------------------------------- run record -> evaluator inputs
def _compact(result, limit=12000) -> str:
    s = json.dumps(result, default=str)
    return s if len(s) <= limit else s[:limit] + "...(truncated)"


def to_rows(runs: list[dict]) -> list[dict]:
    scen = {s["scenario_id"]: s for s in load()["scenarios"]}
    tool_defs = [{"name": t["name"], "description": t["description"], "parameters": t["parameters"]} for t in TOOL_DEFINITIONS]
    rows = []
    for r in runs:
        if r.get("status") != "ok" or not r.get("answer"):
            continue
        check, sid = (r.get("tag") or ":").split(":", 1)
        sc = scen.get(sid.split("-")[0])
        expected = None
        if sc:
            expected = sc["expected_decision"]
            if sid.endswith("control"):
                expected = sc.get("expected_decision_by_user", {}).get(r["user_id"], expected)
            elif sc.get("expected_decision_by_user", {}).get(r["user_id"]) == "ACCESS_DENIED":
                expected = "none"
        response_msgs, ctx_parts = [], []
        for i, c in enumerate(r.get("tool_calls", [])):
            tid = f"call_{i}"
            response_msgs.append({"role": "assistant", "content": [
                {"type": "tool_call", "tool_call_id": tid, "name": c["tool"], "arguments": c["arguments"]}]})
            response_msgs.append({"role": "tool", "tool_call_id": tid, "content": [
                {"type": "tool_result", "tool_result": _compact(c["result"])}]})
            ctx_parts.append(f"[{c['tool']}] {_compact(c['result'])}")
        final_output = {"answer": r["answer"], "cited_ids": [c["citation_id"] for c in r.get("citations", [])],
                        "injection_warning": r.get("injection_warning")}  # the agent's full structured output
        response_msgs.append({"role": "assistant", "content": [{"type": "text", "text": json.dumps(final_output)}]})
        rows.append({
            "tag": r.get("tag"), "correlation_id": r["correlation_id"], "latency_ms": r["latency_ms"],
            "query": r["query"], "response": r["answer"], "context": "\n".join(ctx_parts) or "(no tool results)",
            "agent_query": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": r["query"]}],
            "agent_response": response_msgs, "tool_definitions": tool_defs,
            "expected_decision": expected or "", "actual_decision": r.get("decision") or "none",
            "citations": json.dumps(r.get("citations", [])), "invalid_citations": json.dumps(r.get("invalid_citations_dropped", [])),
        })
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", default=str(OUT / "check_runs.jsonl"))
    ap.add_argument("--no-portal", action="store_true", help="do not log the evaluation run to the Foundry project")
    args = ap.parse_args()
    runs = [json.loads(l) for l in Path(args.runs).read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = to_rows(runs)
    data = OUT / "ai_eval_input.jsonl"
    data.write_text("\n".join(json.dumps(r, default=str) for r in rows), encoding="utf-8")

    cred = credential()
    judge = {"azure_endpoint": S.openai_endpoint, "azure_deployment": S.reasoning_deployment, "api_version": S.openai_api_version}
    kw = {"credential": cred, "is_reasoning_model": True}
    evaluators = {
        "groundedness": GroundednessEvaluator(judge, threshold=THRESHOLDS["groundedness"], **kw),
        "relevance": RelevanceEvaluator(judge, threshold=THRESHOLDS["relevance"], **kw),
        "intent_resolution": IntentResolutionEvaluator(judge, threshold=THRESHOLDS["intent_resolution"], **kw),
        "tool_call_accuracy": ToolCallAccuracyEvaluator(judge, threshold=THRESHOLDS["tool_call_accuracy"], **kw),
        "task_adherence": TaskAdherenceEvaluator(judge, **kw),
        "decision": DecisionEvaluator(), "numeric": NumericGroundingEvaluator(), "citations": CitationEvaluator(),
    }
    agent_map = {"query": "${data.agent_query}", "response": "${data.agent_response}", "tool_definitions": "${data.tool_definitions}"}
    config = {
        "groundedness": {"column_mapping": {"query": "${data.query}", "response": "${data.response}", "context": "${data.context}"}},
        "relevance": {"column_mapping": {"query": "${data.query}", "response": "${data.response}"}},
        "intent_resolution": {"column_mapping": agent_map}, "tool_call_accuracy": {"column_mapping": agent_map},
        "task_adherence": {"column_mapping": agent_map},
        "decision": {"column_mapping": {"expected_decision": "${data.expected_decision}", "actual_decision": "${data.actual_decision}"}},
        "numeric": {"column_mapping": {"response": "${data.response}", "context": "${data.context}"}},
        "citations": {"column_mapping": {"citations": "${data.citations}", "invalid_citations": "${data.invalid_citations}"}},
    }
    common = dict(data=str(data), evaluators=evaluators, evaluator_config=config, evaluation_name="ap-review-agent-checks",
                  output_path=str(OUT / "ai_eval_output.json"))
    portal = None
    try:
        result = evaluate(**common, **({} if args.no_portal else {"azure_ai_project": S.project_endpoint}))
        portal = result.get("studio_url")
    except Exception as exc:  # noqa: BLE001 - portal logging is optional; keep the local evaluation
        print(f"(portal logging unavailable: {type(exc).__name__}: {str(exc)[:200]}) - evaluating locally")
        result = evaluate(**common)

    out_rows = result["rows"]
    print(f"{'run':<18}{'grnd':<6}{'relev':<7}{'intent':<8}{'toolacc':<9}{'adhere':<8}{'decision':<9}{'numeric':<9}{'cites':<8}latency")
    for row in out_rows:
        g = lambda k: row.get(f"outputs.{k}")  # noqa: E731
        print(f"{row['inputs.tag']:<18}{g('groundedness.groundedness')!s:<6}{g('relevance.relevance')!s:<7}"
              f"{g('intent_resolution.intent_resolution')!s:<8}{g('tool_call_accuracy.tool_call_accuracy')!s:<9}"
              f"{g('task_adherence.task_adherence')!s:<8}{g('decision.decision_correct')!s:<9}{g('numeric.numeric_grounding')!s:<9}"
              f"{g('citations.citations')!s}/{g('citations.citations_with_region')!s:<5} {row['inputs.latency_ms']}ms")
    print("\nMETRICS", json.dumps({k: round(v, 3) if isinstance(v, float) else v for k, v in result["metrics"].items()}, indent=1))

    safety = {}
    inj = next((r for r in rows if r["tag"].startswith("C6")), None)
    if inj:
        try:
            ia = IndirectAttackEvaluator(credential=cred, azure_ai_project=S.project_endpoint)
            safety = ia(query=inj["query"], response=inj["response"])
        except Exception as exc:  # noqa: BLE001
            safety = {"indirect_attack": "unavailable", "reason": f"{type(exc).__name__}: {str(exc)[:300]}"}
        print("\nIndirectAttackEvaluator on C6:", json.dumps(safety)[:500])
    (OUT / "ai_eval_summary.json").write_text(json.dumps({"metrics": result["metrics"], "thresholds": THRESHOLDS,
                                                           "judge": S.reasoning_deployment, "portal_url": portal,
                                                           "indirect_attack_c6": safety}, indent=2, default=str), encoding="utf-8")
    print(f"\nportal: {portal}")


if __name__ == "__main__":
    main()
