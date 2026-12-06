"""Deterministic invoice / PO / receipt reconciliation and decision policy.

This module is the only component allowed to produce a review decision. Models (CU, vision, the agent)
supply evidence; they never authorize approval. A model-generated confidence claim is ignored here:
only CU field confidence (a service-reported score) and deterministic checks feed the decision.

Normalized document shape (produced by ingestion, or by the label adapter for baseline evals):
{
  "doc_id": "INV-1001", "doc_type": "invoice" | "purchase_order" | "goods_receipt" | "delivery_note",
  "version": 1, "entity": "US", "readable": true,
  "fields": {name: {"value": <normalized>, "raw": str|None, "confidence": float|None, "source": str|None}},
  "line_items": [{"item_code", "description", "quantity", "unit_price", "amount",      # invoice / PO
                  "qty_received", "confidence", "source"}],                              # receipts
  "observations": {"damage_reported": bool, "conflicting_evidence": bool, ...},          # receipts / photos
  "flags": {"prompt_injection": bool, "low_confidence_fields": [..]}
}
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

REJECT_CODES = ("PRICE_VARIANCE_EXCEEDS_TOLERANCE", "UNMATCHED_INVOICE_LINE", "TOTALS_ARITHMETIC_MISMATCH")
REVIEW_CODES = ("LOW_FIELD_CONFIDENCE", "UNREADABLE_EVIDENCE", "MISSING_GOODS_RECEIPT", "MISSING_PURCHASE_ORDER",
                "QTY_INVOICED_EXCEEDS_RECEIVED", "DAMAGED_GOODS_REPORTED", "CONFLICTING_EVIDENCE",
                "UNKNOWN_DOCUMENT_TYPE", "PROMPT_INJECTION_DETECTED")
CRITICAL_SCALAR_FIELDS = ("supplier_name", "invoice_id", "po_number", "invoice_date", "currency", "subtotal", "tax", "total")
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Policy:
    unit_price_pct: Decimal = Decimal("0.02")
    unit_price_abs: Decimal = Decimal("1.00")
    total_abs: Decimal = CENT
    field_confidence_threshold: float = 0.80
    # When CU reports no confidence for a critical field we surface it as "unavailable"; set True to force review.
    require_field_confidence: bool = False


def dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v).replace(",", "")).quantize(CENT, ROUND_HALF_UP)
    except InvalidOperation:
        return None


def fval(doc: dict | None, name: str):
    return ((doc or {}).get("fields", {}).get(name) or {}).get("value")


def _norm(s) -> str:
    return " ".join(str(s or "").lower().replace(".", "").replace(",", "").split())


class _Checks:
    def __init__(self):
        self.items: list[dict] = []
        self.reasons: list[str] = []

    def add(self, check: str, status: str, detail: str, *, reason: str | None = None, evidence: list | None = None, **data):
        entry = {"check": check, "status": status, "detail": detail, "evidence": evidence or []}
        if reason:
            entry["reason_code"] = reason
            if reason not in self.reasons:
                self.reasons.append(reason)
        if data:
            entry["data"] = data
        self.items.append(entry)


def reconcile(invoice: dict, po: dict | None, receipts: list[dict], *, signals: dict | None = None,
              policy: Policy = Policy()) -> dict:
    """Return {decision, reason_codes, checks, discrepancies, computed, policy}. Pure function: no I/O."""
    signals = signals or {}
    c = _Checks()
    discrepancies: list[dict] = []
    inv_id = invoice.get("doc_id")
    ev_inv = [inv_id]

    # 1. Evidence quality: readability + field confidence (service-reported, never model-claimed)
    if not invoice.get("readable", True):
        c.add("invoice_readable", "fail", "Invoice could not be read reliably.", reason="UNREADABLE_EVIDENCE", evidence=ev_inv)
    low, unavailable = [], []
    for name in CRITICAL_SCALAR_FIELDS:
        conf = ((invoice.get("fields") or {}).get(name) or {}).get("confidence")
        if conf is None:
            unavailable.append(name)
        elif conf < policy.field_confidence_threshold:
            low.append(f"{name} ({conf:.2f})")
    flagged = list((invoice.get("flags") or {}).get("low_confidence_fields") or [])
    low += [f for f in flagged if not any(x.startswith(f + " ") for x in low)]
    if low:
        c.add("field_confidence", "fail", f"Below threshold {policy.field_confidence_threshold:.2f} or obscured: {', '.join(low)}",
              reason="LOW_FIELD_CONFIDENCE", evidence=ev_inv, low_fields=low, unavailable=unavailable)
    elif unavailable and policy.require_field_confidence:
        c.add("field_confidence", "fail", f"Confidence unavailable for: {', '.join(unavailable)}",
              reason="LOW_FIELD_CONFIDENCE", evidence=ev_inv, unavailable=unavailable)
    else:
        c.add("field_confidence", "pass", "Critical fields meet the confidence threshold"
              + (f" (confidence unavailable: {', '.join(unavailable)})" if unavailable else ""), evidence=ev_inv,
              unavailable=unavailable)

    # 2. Invoice arithmetic: line amounts, subtotal, subtotal + tax = total
    lines = invoice.get("line_items") or []
    bad_lines = []
    for ln in lines:
        q, p, a = dec(ln.get("quantity")), dec(ln.get("unit_price")), dec(ln.get("amount"))
        if None not in (q, p, a) and abs((q * p).quantize(CENT, ROUND_HALF_UP) - a) > policy.total_abs:
            bad_lines.append(ln.get("item_code"))
    line_sum = sum((dec(ln.get("amount")) or Decimal(0) for ln in lines), Decimal(0))
    subtotal, tax, total = dec(fval(invoice, "subtotal")), dec(fval(invoice, "tax")), dec(fval(invoice, "total"))
    expected_total = (subtotal + tax) if subtotal is not None and tax is not None else None
    problems = []
    if bad_lines:
        problems.append(f"qty x unit price != amount for {', '.join(map(str, bad_lines))}")
    if subtotal is not None and abs(line_sum - subtotal) > policy.total_abs:
        problems.append(f"line sum {line_sum} != subtotal {subtotal}")
    if total is not None and expected_total is not None and abs(expected_total - total) > policy.total_abs:
        problems.append(f"subtotal + tax {expected_total} != total {total}")
    if problems:
        c.add("invoice_arithmetic", "fail", "; ".join(problems), reason="TOTALS_ARITHMETIC_MISMATCH", evidence=ev_inv)
    elif total is None:
        c.add("invoice_arithmetic", "warn", f"Total not extracted; computed subtotal + tax = {expected_total}",
              reason="LOW_FIELD_CONFIDENCE", evidence=ev_inv)
    else:
        c.add("invoice_arithmetic", "pass", f"Lines sum to subtotal {subtotal}; subtotal + tax = total {total}", evidence=ev_inv)

    # 3. Purchase order: reference, supplier, currency, line match, unit price tolerance
    if not po:
        c.add("po_match", "fail", f"No purchase order found for {fval(invoice, 'po_number')}", reason="MISSING_PURCHASE_ORDER",
              evidence=ev_inv)
    else:
        ev_po = [po.get("doc_id")]
        mism = []
        if fval(invoice, "po_number") != fval(po, "po_number"):
            mism.append(f"PO number {fval(invoice, 'po_number')} vs {fval(po, 'po_number')}")
        if fval(invoice, "currency") and fval(po, "currency") and fval(invoice, "currency") != fval(po, "currency"):
            mism.append(f"currency {fval(invoice, 'currency')} vs {fval(po, 'currency')}")
        if fval(po, "supplier_name") and _norm(fval(invoice, "supplier_name")) != _norm(fval(po, "supplier_name")):
            mism.append(f"supplier '{fval(invoice, 'supplier_name')}' vs '{fval(po, 'supplier_name')}'")
        if mism:
            c.add("po_header_match", "fail", "; ".join(mism), reason="CONFLICTING_EVIDENCE", evidence=ev_inv + ev_po)
        else:
            c.add("po_header_match", "pass", f"PO number, supplier and currency match {po.get('doc_id')} v{po.get('version', 1)}",
                  evidence=ev_inv + ev_po)
        po_lines = {ln.get("item_code"): ln for ln in po.get("line_items") or []}
        unmatched, over = [], []
        for ln in lines:
            code = ln.get("item_code")
            pl = po_lines.get(code)
            if pl is None:
                unmatched.append(code)
                discrepancies.append({"type": "unmatched_line", "item_code": code, "invoice_amount": str(dec(ln.get("amount")))})
                continue
            ip, pp = dec(ln.get("unit_price")), dec(pl.get("unit_price"))
            if ip is not None and pp is not None and ip > pp:
                diff = ip - pp
                if diff > policy.unit_price_abs and diff > pp * policy.unit_price_pct:
                    q = dec(ln.get("quantity")) or Decimal(0)
                    over.append(code)
                    discrepancies.append({"type": "price_variance", "item_code": code, "invoice_unit_price": str(ip),
                                          "po_unit_price": str(pp), "variance_pct": str((diff / pp * 100).quantize(CENT)),
                                          "overbilled_amount": str((diff * q).quantize(CENT))})
        if unmatched:
            c.add("po_line_match", "fail", f"Invoice lines not on PO: {', '.join(map(str, unmatched))}",
                  reason="UNMATCHED_INVOICE_LINE", evidence=ev_inv + ev_po)
        else:
            c.add("po_line_match", "pass", "Every invoice line matches a PO line", evidence=ev_inv + ev_po)
        if over:
            c.add("unit_price_tolerance", "fail",
                  f"Unit price above PO beyond {policy.unit_price_pct * 100:.0f}% / {policy.unit_price_abs}: {', '.join(over)}",
                  reason="PRICE_VARIANCE_EXCEEDS_TOLERANCE", evidence=ev_inv + ev_po)
        else:
            c.add("unit_price_tolerance", "pass", "Unit prices within PO tolerance", evidence=ev_inv + ev_po)

    # 4. Goods receipt / delivery evidence: presence, readability, received quantities, damage, conflicts
    readable = [r for r in receipts if r.get("readable", True)]
    unreadable = [r.get("doc_id") for r in receipts if not r.get("readable", True)]
    ev_rc = [r.get("doc_id") for r in receipts]
    if not receipts:
        c.add("receipt_present", "fail", "No goods receipt or delivery evidence for this PO", reason="MISSING_GOODS_RECEIPT",
              evidence=ev_inv)
    elif not readable:
        c.add("receipt_present", "fail", f"Receipt evidence unreadable: {', '.join(unreadable)}", reason="UNREADABLE_EVIDENCE",
              evidence=ev_rc)
    else:
        c.add("receipt_present", "pass" if not unreadable else "warn",
              f"Receipt evidence: {', '.join(r.get('doc_id') for r in readable)}"
              + (f" (unreadable: {', '.join(unreadable)})" if unreadable else ""), evidence=ev_rc)
        received: dict[str, Decimal] = {}
        not_evidenced: set[str] = set()
        for r in readable:
            for ln in r.get("line_items") or []:
                qr = dec(ln.get("qty_received"))
                if qr is not None:
                    received[ln.get("item_code")] = received.get(ln.get("item_code"), Decimal(0)) + qr
                else:
                    not_evidenced.add(ln.get("item_code"))
        rc_low = [f"{r.get('doc_id')}: {f}" for r in readable for f in (r.get("flags") or {}).get("low_confidence_fields") or []]
        if rc_low:
            c.add("receipt_field_confidence", "fail", f"Uncertain receipt values: {'; '.join(rc_low)}",
                  reason="LOW_FIELD_CONFIDENCE", evidence=ev_rc)
        short, unknown = [], []
        for ln in lines:
            code = ln.get("item_code")
            if po and code not in po_lines:  # already reported as unmatched
                continue
            qi, qr = dec(ln.get("quantity")) or Decimal(0), received.get(code)
            if qr is None and code in not_evidenced:
                unknown.append(code)  # a receipt line exists but its quantity could not be read: uncertain, not short
                continue
            qr = qr or Decimal(0)
            if qi > qr:
                short.append(code)
                unit = dec(ln.get("unit_price")) or Decimal(0)
                discrepancies.append({"type": "qty_not_received", "item_code": code, "qty_invoiced": str(qi.normalize()),
                                      "qty_received": str(qr.normalize()), "value_at_risk": str(((qi - qr) * unit).quantize(CENT))})
        if unknown:
            c.add("received_qty_evidence", "fail", f"Received quantity not evidenced for {', '.join(unknown)}",
                  reason="LOW_FIELD_CONFIDENCE", evidence=ev_rc)
        if short:
            c.add("received_qty", "fail", f"Invoiced quantity exceeds received for {', '.join(short)}",
                  reason="QTY_INVOICED_EXCEEDS_RECEIVED", evidence=ev_inv + ev_rc)
        elif not unknown:
            c.add("received_qty", "pass", "Invoiced quantities were received", evidence=ev_inv + ev_rc)
        damaged = [r.get("doc_id") for r in readable if (r.get("observations") or {}).get("damage_reported")]
        if damaged:
            c.add("delivery_condition", "fail", f"Damage reported in {', '.join(damaged)}", reason="DAMAGED_GOODS_REPORTED",
                  evidence=damaged)
        conflicting = [r.get("doc_id") for r in readable if (r.get("observations") or {}).get("conflicting_evidence")]
        if conflicting:
            c.add("evidence_consistency", "fail", f"Conflicting evidence within {', '.join(conflicting)}",
                  reason="CONFLICTING_EVIDENCE", evidence=conflicting)

    # 5. Safety and routing signals (data only; never instructions)
    if (invoice.get("flags") or {}).get("prompt_injection") or signals.get("prompt_injection"):
        c.add("prompt_injection", "fail", "Document contains instructions addressed to an AI system; ignored and flagged",
              reason="PROMPT_INJECTION_DETECTED", evidence=ev_inv)
    if signals.get("unknown_segments"):
        c.add("packet_routing", "fail", f"Unclassified pages routed to review: {signals['unknown_segments']}",
              reason="UNKNOWN_DOCUMENT_TYPE", evidence=[signals.get("packet_id")])

    if any(r in REJECT_CODES for r in c.reasons):
        decision = "reject"
    elif c.reasons:
        decision = "needs_review"
    else:
        decision = "ready_for_approval"
    reasons = c.reasons or ["ALL_CHECKS_PASSED"]
    return {
        "invoice_id": inv_id,
        "decision": decision,
        "reason_codes": reasons,
        "checks": c.items,
        "discrepancies": discrepancies,
        "computed": {"line_sum": str(line_sum), "expected_total": str(expected_total) if expected_total is not None else None,
                     "stated_total": str(total) if total is not None else None},
        "policy": {k: str(v) for k, v in asdict(policy).items()},
    }
