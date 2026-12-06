"""Request-correlated JSON logging with redaction of sensitive values (bank accounts, emails, phones, tax IDs)."""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

_correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")

_REDACTIONS = [
    (re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,3})?\b"), "[IBAN]"),
    (re.compile(r"(?i)\b(acct|account)(\s*(no\.?|number|#))?\s*[:#]?\s*\d{6,}"), r"\1 [ACCOUNT]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
    (re.compile(r"\+\d{1,3}[\s-]?\d{2,4}[\s-]?\d{3}[\s-]?\d{3,4}\b"), "[PHONE]"),
    (re.compile(r"\bUS-TX-\d{2}-\d{7}\b|\bNL\d{9}B\d{2}\b"), "[TAX_ID]"),
    (re.compile(r"\b\d{9,}\b"), "[NUMBER]"),
]


def redact(value):
    """Recursively redact sensitive substrings in strings, dicts and lists."""
    if isinstance(value, str):
        for pattern, repl in _REDACTIONS:
            value = pattern.sub(repl, value)
        return value
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def get_correlation_id() -> str:
    return _correlation_id.get()


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:12]


@contextlib.contextmanager
def correlation_scope(cid: str | None = None):
    token = _correlation_id.set(cid or new_correlation_id())
    try:
        yield _correlation_id.get()
    finally:
        _correlation_id.reset(token)


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "correlation_id": get_correlation_id(),
            "msg": redact(record.getMessage()),
        }
        extra = getattr(record, "data", None)
        if extra is not None:
            entry["data"] = redact(extra)
        if record.exc_info:
            entry["error"] = redact(self.formatException(record.exc_info).splitlines()[-1])
        return json.dumps(entry, default=str)


def setup_logging(log_file: Path | None = None, level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if getattr(root, "_ap_configured", False):
        return
    root.setLevel(level)
    console = logging.StreamHandler()
    console.setFormatter(_JsonFormatter())
    console.setLevel(logging.WARNING)
    root.addHandler(console)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(_JsonFormatter())
        root.addHandler(fh)
    for noisy in ("azure", "httpx", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    root._ap_configured = True  # type: ignore[attr-defined]


def log_event(logger: logging.Logger, msg: str, **data) -> None:
    logger.info(msg, extra={"data": data} if data else None)
