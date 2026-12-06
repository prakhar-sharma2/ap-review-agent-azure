"""Application entry point: request handling (identity, deadline, correlation, audit), human confirmation, and
simulated payment posting. Financial validation and human approval are application responsibilities, not the model's.

CLI:
  python -m ap_agent.service --user u-clerk-us "Review invoice INV-1001"
  python -m ap_agent.service --user u-approver-us --confirm conf_xxx
  python -m ap_agent.service --user u-approver-us --approve CASE-XXXX
"""
from __future__ import annotations

import argparse
import json
import time

from .agent import run_agent
from .config import get_settings
from .identity import get_user
from .observability import correlation_scope, redact, setup_logging
from .resilience import FAULTS, Deadline, DeadlineExceeded, TransientError
from . import store

S = get_settings()
RUNS_FILE = S.runs_dir / "agent_runs.jsonl"


def handle_request(user_id: str, message: str, *, faults: list[dict] | None = None, deadline_s: float | None = None,
                   tag: str | None = None) -> dict:
    setup_logging(S.runs_dir / "service.log")
    with correlation_scope() as cid:
        t0 = time.monotonic()
        user = get_user(user_id)
        deadline = Deadline(deadline_s or S.request_deadline_s)
        FAULTS.configure(faults)
        store.audit("request_received", user_id=user.user_id, args={"message": message[:500], "faults": faults})
        try:
            record = run_agent(message, user, deadline=deadline)
        except DeadlineExceeded as exc:
            record = {"status": "deadline_exceeded", "error": str(exc), "decision": None, "tool_calls": [], "answer":
                      f"The request could not be completed within {deadline.budget_s:.0f}s. No decision was made. "
                      f"Reference id: {cid}."}
        except TransientError as exc:
            record = {"status": "dependency_unavailable", "error": str(exc), "decision": None, "tool_calls": [], "answer":
                      f"A dependency is temporarily unavailable after bounded retries. No decision was made. Reference id: {cid}."}
        finally:
            FAULTS.clear()
        record.update({"correlation_id": cid, "user_id": user.user_id, "query": message, "tag": tag, "faults": faults,
                       "latency_ms": int((time.monotonic() - t0) * 1000), "deadline_s": deadline.budget_s})
        store.audit("request_completed", user_id=user.user_id,
                    outcome={"status": record["status"], "decision": record.get("decision"),
                             "tools": [c["tool"] for c in record.get("tool_calls", [])]},
                    ok=record["status"] == "ok", latency_ms=record["latency_ms"])
        RUNS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with RUNS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(redact(record), default=str) + "\n")
        return record


def confirm(token: str, user_id: str) -> dict:
    """Human confirmation of a staged write. Replays return the existing case (no duplicates)."""
    with correlation_scope():
        user = get_user(user_id)
        pending = store.get_pending(token)
        if not pending:
            return {"status": "error", "error": "unknown confirmation token"}
        payload = pending["payload"]
        if pending["user_id"] != user.user_id and not user.can_approve():
            store.audit("confirmation_denied", user_id=user.user_id, args={"token": token}, ok=False)
            return {"status": "error", "error": "only the requester or an AP approver can confirm"}
        if not pending["consumed_at"] and pending["expires_at"] < time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()):
            return {"status": "error", "error": "confirmation token expired"}
        case, created = store.create_case_idempotent(payload, confirmed_by=user.user_id)
        store.mark_consumed(token)
        store.audit("review_case_confirmed" if created else "duplicate_case_prevented", user_id=user.user_id,
                    args={"token": token}, outcome={"case_id": case["case_id"], "created": created})
        return {"status": "created" if created else "already_exists", "case": case}


def approve_and_post(case_id: str, user_id: str) -> dict:
    """Simulated payment posting: approver only, deterministic decision must be ready_for_approval, idempotent."""
    with correlation_scope():
        user = get_user(user_id)
        case = store.get_case(case_id)
        if not case:
            return {"status": "error", "error": "unknown case"}
        if not user.can_approve():
            store.audit("payment_denied", user_id=user.user_id, args={"case_id": case_id}, outcome="not an approver", ok=False)
            return {"status": "error", "error": "only users with the ap_approver role can approve and post"}
        if case["decision"] != "ready_for_approval":
            store.audit("payment_denied", user_id=user.user_id, args={"case_id": case_id}, outcome=case["decision"], ok=False)
            return {"status": "error", "error": f"case decision is {case['decision']}; only ready_for_approval can be posted"}
        evidence = json.loads(case["evidence"])
        payment, created = store.post_payment_idempotent(case, amount=str(evidence.get("total")),
                                                         currency=str(evidence.get("currency")), approved_by=user.user_id)
        store.audit("payment_posted_simulated" if created else "duplicate_payment_prevented", user_id=user.user_id,
                    args={"case_id": case_id}, outcome={"payment_id": payment["payment_id"], "evidence": evidence})
        return {"status": "posted" if created else "already_posted", "payment": payment}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", required=True)
    ap.add_argument("--confirm")
    ap.add_argument("--approve")
    ap.add_argument("message", nargs="?")
    a = ap.parse_args()
    if a.confirm:
        print(json.dumps(confirm(a.confirm, a.user), indent=2, default=str))
    elif a.approve:
        print(json.dumps(approve_and_post(a.approve, a.user), indent=2, default=str))
    else:
        r = handle_request(a.user, a.message)
        print(f"status={r['status']} decision={r.get('decision')} reasons={r.get('reason_codes')} "
              f"latency={r['latency_ms']}ms cid={r['correlation_id']}")
        print("tools:", [(c["tool"], c["arguments"], c["ok"]) for c in r.get("tool_calls", [])])
        print("\n" + (r.get("answer") or ""))
        for c in r.get("citations", []):
            print(f"  [{c['citation_id']}] p{c.get('page')} region={c.get('region')} ({c.get('region_source')}) {c.get('source_file')}")
        for p in r.get("pending_confirmations", []):
            print(f"  -> confirmation required: python -m ap_agent.service --user <you> --confirm {p['token']}")


if __name__ == "__main__":
    main()
