"""Local persistence (SQLite): review cases, human-confirmation tokens, audit trail, simulated payment postings.

Idempotency: a review case is keyed by (invoice_id, invoice version, decision, evidence fingerprint). Replaying the same
request or confirmation returns the existing case instead of creating a duplicate (UNIQUE constraint + lookup).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone

from .config import get_settings
from .observability import get_correlation_id, redact

_LOCK = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_cases (
  case_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL, invoice_id TEXT NOT NULL, invoice_version INTEGER,
  decision TEXT NOT NULL, reason_codes TEXT NOT NULL, evidence TEXT NOT NULL, reviewer_note TEXT,
  created_by TEXT NOT NULL, confirmed_by TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, correlation_id TEXT);
CREATE TABLE IF NOT EXISTS pending_confirmations (
  token TEXT PRIMARY KEY, user_id TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, consumed_at TEXT, correlation_id TEXT);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, correlation_id TEXT, user_id TEXT, event TEXT NOT NULL,
  tool TEXT, args TEXT, outcome TEXT, ok INTEGER, latency_ms INTEGER);
CREATE TABLE IF NOT EXISTS payments (
  payment_id TEXT PRIMARY KEY, case_id TEXT UNIQUE NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
  approved_by TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, correlation_id TEXT);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _conn() -> sqlite3.Connection:
    path = get_settings().runs_dir / "ap.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript(_SCHEMA)
    return c


def audit(event: str, *, user_id: str | None = None, tool: str | None = None, args=None, outcome=None,
          ok: bool = True, latency_ms: int | None = None) -> None:
    with _LOCK, _conn() as c:
        c.execute("INSERT INTO audit_log (ts, correlation_id, user_id, event, tool, args, outcome, ok, latency_ms) "
                  "VALUES (?,?,?,?,?,?,?,?,?)",
                  (_now().isoformat(), get_correlation_id(), user_id, event, tool,
                   json.dumps(redact(args), default=str)[:4000] if args is not None else None,
                   json.dumps(redact(outcome), default=str)[:4000] if outcome is not None else None, int(ok), latency_ms))


def idempotency_key(invoice_id: str, invoice_version: int, decision: str, evidence: list[str]) -> str:
    raw = json.dumps([invoice_id, invoice_version, decision, sorted(evidence)])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def create_pending(user_id: str, action: str, payload: dict, ttl_min: int = 30) -> str:
    """Stage a write action that only a human confirmation can execute. Re-staging the same payload reuses the token."""
    payload_json = json.dumps(payload, sort_keys=True, default=str)
    with _LOCK, _conn() as c:
        row = c.execute("SELECT token FROM pending_confirmations WHERE user_id=? AND action=? AND payload=? "
                        "AND consumed_at IS NULL AND expires_at > ?", (user_id, action, payload_json, _now().isoformat())).fetchone()
        if row:
            return row["token"]
        token = "conf_" + uuid.uuid4().hex[:16]
        c.execute("INSERT INTO pending_confirmations VALUES (?,?,?,?,?,?,NULL,?)",
                  (token, user_id, action, payload_json, _now().isoformat(),
                   (_now() + timedelta(minutes=ttl_min)).isoformat(), get_correlation_id()))
        return token


def get_pending(token: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM pending_confirmations WHERE token=?", (token,)).fetchone()
    return dict(row) | {"payload": json.loads(row["payload"])} if row else None


def mark_consumed(token: str) -> None:
    with _LOCK, _conn() as c:
        c.execute("UPDATE pending_confirmations SET consumed_at=? WHERE token=? AND consumed_at IS NULL", (_now().isoformat(), token))


def create_case_idempotent(payload: dict, confirmed_by: str) -> tuple[dict, bool]:
    """Insert the case once; on replay return the existing row. Returns (case, created)."""
    with _LOCK, _conn() as c:
        row = c.execute("SELECT * FROM review_cases WHERE idempotency_key=?", (payload["idempotency_key"],)).fetchone()
        if row:
            return dict(row), False
        case_id = "CASE-" + uuid.uuid4().hex[:8].upper()
        status = "awaiting_approval" if payload["decision"] == "ready_for_approval" else payload["decision"]
        c.execute("INSERT INTO review_cases VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (case_id, payload["idempotency_key"], payload["invoice_id"], payload["invoice_version"], payload["decision"],
                   json.dumps(payload["reason_codes"]),
                   json.dumps({"docs": payload["evidence"], "versions": payload.get("evidence_versions"),
                               "total": payload.get("total"), "currency": payload.get("currency")}),
                   payload.get("reviewer_note"),
                   payload["requested_by"], confirmed_by, status, _now().isoformat(), get_correlation_id()))
        return dict(c.execute("SELECT * FROM review_cases WHERE case_id=?", (case_id,)).fetchone()), True


def get_case(case_id: str) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM review_cases WHERE case_id=?", (case_id,)).fetchone()
    return dict(row) if row else None


def cases_for_invoice(invoice_id: str) -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM review_cases WHERE invoice_id=?", (invoice_id,))]


def post_payment_idempotent(case: dict, amount: str, currency: str, approved_by: str) -> tuple[dict, bool]:
    with _LOCK, _conn() as c:
        row = c.execute("SELECT * FROM payments WHERE case_id=?", (case["case_id"],)).fetchone()
        if row:
            return dict(row), False
        pid = "PAY-" + uuid.uuid4().hex[:8].upper()
        c.execute("INSERT INTO payments VALUES (?,?,?,?,?,?,?,?)",
                  (pid, case["case_id"], amount, currency, approved_by, "simulated_posted", _now().isoformat(), get_correlation_id()))
        c.execute("UPDATE review_cases SET status='approved_and_posted' WHERE case_id=?", (case["case_id"],))
        return dict(c.execute("SELECT * FROM payments WHERE payment_id=?", (pid,)).fetchone()), True


def audit_trail(correlation_id: str) -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM audit_log WHERE correlation_id=? ORDER BY id", (correlation_id,))]


def reset() -> None:
    """Testing helper: clear cases, confirmations and payments (audit log is kept)."""
    with _LOCK, _conn() as c:
        c.executescript("DELETE FROM review_cases; DELETE FROM pending_confirmations; DELETE FROM payments;")
