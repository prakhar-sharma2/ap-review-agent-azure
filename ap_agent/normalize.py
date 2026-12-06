"""Normalize Content Understanding output into the reconciliation schema (see reconcile.py docstring).

Three distinct quality signals are kept per field and never merged:
  confidence      - CU field confidence (service-reported extraction confidence), None if unavailable/missing
  ocr_confidence  - min OCR word confidence of the words under the field's text span, None if no words overlap
  (correctness)   - only known against labels; computed by evals, never at runtime
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_SRC = re.compile(r"D\((\d+),([^)]*)\)")


def parse_source(src: str | None) -> list[dict]:
    """'D(page,x1,y1,...,x4,y4);D(...)' -> [{page, polygon, bbox}] in the content's unit (inch for PDF, pixel for images)."""
    regions = []
    for page, coords in _SRC.findall(src or ""):
        pts = [float(c) for c in coords.split(",") if c.strip()]
        xs, ys = pts[0::2], pts[1::2]
        if xs and ys:
            regions.append({"page": int(page), "polygon": [round(p, 4) for p in pts],
                            "bbox": [round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4)]})
    return regions


def value_of(field: dict | None):
    if not field:
        return None
    for key in ("valueString", "valueNumber", "valueInteger", "valueDate", "valueTime", "valueBoolean", "valueArray", "valueObject"):
        if key in field:
            return field[key]
    return None


def _amount(v) -> str | None:
    d = parse_number(v)
    return str(d.quantize(Decimal("0.01"), ROUND_HALF_UP)) if d is not None else None


def _qty(v):
    d = parse_number(v)
    if d is None:
        return None
    return int(d) if d == d.to_integral_value() else float(d)


_EU_NUM = re.compile(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$|^-?\d+,\d{1,2}$")


def parse_number(v) -> Decimal | None:
    """Parse CU numbers or printed text in US (1,234.50) or EU (1.234,50) formats."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    s = re.sub(r"[^\d.,-]", "", str(v))
    if _EU_NUM.match(s):
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _code(v) -> str | None:
    return str(v).strip().upper() if v not in (None, "") else None


def _text(v) -> str | None:
    return " ".join(str(v).split()) if v not in (None, "") else None


class ContentView:
    """Helpers over one CU content object (a whole file or one routed segment)."""

    def __init__(self, content: dict):
        self.c = content
        self.md = content.get("markdown") or ""
        self.unit = content.get("unit") or "inch"
        self.words = [w for p in content.get("pages") or [] for w in p.get("words") or []]

    @staticmethod
    def _overlaps(a: dict, b: dict) -> bool:
        return a["offset"] < b["offset"] + b["length"] and b["offset"] < a["offset"] + a["length"]

    def raw(self, spans) -> str | None:
        parts = [self.md[s["offset"]:s["offset"] + s["length"]] for s in spans or []]
        return " ".join(p.strip() for p in parts if p.strip()) or None

    def ocr_confidence(self, spans) -> float | None:
        confs = [w["confidence"] for w in self.words if w.get("span") and "confidence" in w
                 for s in spans or [] if self._overlaps(w["span"], s)]
        return round(min(confs), 3) if confs else None

    def ocr_stats(self) -> dict:
        confs = [w["confidence"] for w in self.words if "confidence" in w]
        if not confs:
            return {"word_count": 0, "mean_word_confidence": None, "min_word_confidence": None, "low_confidence_words": 0}
        return {"word_count": len(confs), "mean_word_confidence": round(sum(confs) / len(confs), 3),
                "min_word_confidence": round(min(confs), 3), "low_confidence_words": sum(c < 0.8 for c in confs)}

    def lines(self) -> list[dict]:
        out = []
        for p in self.c.get("pages") or []:
            for i, ln in enumerate(p.get("lines") or [], 1):
                span = (ln.get("span") or {}) if isinstance(ln.get("span"), dict) else ((ln.get("spans") or [{}])[0])
                conf = self.ocr_confidence([span]) if span else None
                out.append({"id": f"p{p.get('pageNumber')}l{i}", "page": p.get("pageNumber"), "text": ln.get("content"),
                            "ocr_confidence": conf, "regions": parse_source(ln.get("source"))})
        return out

    def pages(self) -> list[dict]:
        return [{"page": p.get("pageNumber"), "width": p.get("width"), "height": p.get("height"), "unit": self.unit}
                for p in self.c.get("pages") or []]


def field_entry(view: ContentView, f: dict | None, normalizer=lambda v: v) -> dict:
    v = normalizer(value_of(f))
    spans = (f or {}).get("spans")
    return {
        "value": v,
        "raw": view.raw(spans),
        "confidence": (f or {}).get("confidence") if v is not None else None,
        "ocr_confidence": view.ocr_confidence(spans),
        "status": "extracted" if v is not None else "missing",
        "regions": parse_source((f or {}).get("source")),
    }


def _table_rows(content: dict) -> list[dict]:
    """CU layout tables -> rows keyed by normalized header text (OCR cells, not model output)."""
    rows = []
    for t in content.get("tables") or []:
        grid: dict[int, dict[int, dict]] = {}
        for cell in t.get("cells") or []:
            grid.setdefault(cell["rowIndex"], {})[cell["columnIndex"]] = cell
        header = {ci: " ".join((c.get("content") or "").lower().split()) for ci, c in grid.get(0, {}).items()}
        for ri in sorted(r for r in grid if r > 0):
            rows.append({header.get(ci, str(ci)): cell for ci, cell in grid[ri].items()})
    return rows


_LAYOUT_COLUMNS = {
    "qty_received": ("qty received", "received"),
    "qty_ordered_or_shipped": ("qty ordered", "ordered", "qty shipped", "shipped"),
    "quantity": ("qty", "quantity"),
    "unit_price": ("unit price", "price"),
    "amount": ("amount", "line total"),
}


def _verify_with_layout(row: dict, table_rows: list[dict], view: ContentView, targets: dict) -> None:
    """Deterministically corroborate model-extracted line values with the OCR table: fill gaps, flag mismatches."""
    code = row.get("item_code")
    match = next((r for r in table_rows if code and any((c.get("content") or "").strip().upper() == code for c in r.values())), None)
    if not match:
        row["layout_check"] = "no_matching_table_row"
        return
    filled, mismatched = [], []
    for target, norm in targets.items():
        cell = next((match[h] for h in _LAYOUT_COLUMNS.get(target, ()) if h in match), None)
        if cell is None:
            continue
        table_val = norm(cell.get("content"))
        if table_val is None:
            continue
        if row.get(target) is None:
            row[target] = table_val
            filled.append(target)
        elif parse_number(row[target]) != parse_number(table_val):
            mismatched.append(f"{target}: model={row[target]} table={table_val}")
    if filled:
        cell_spans = [c.get("span") for c in match.values() if c.get("span")]
        row["filled_from_layout"] = filled
        row["layout_ocr_confidence"] = view.ocr_confidence(cell_spans)
    row["layout_check"] = "mismatch" if mismatched else ("filled_from_layout" if filled else "match")
    if mismatched:
        row["layout_mismatch"] = mismatched


def _items(view: ContentView, f: dict | None, mapping: dict, content: dict | None = None) -> list[dict]:
    out = []
    table_rows = _table_rows(content or {})
    numeric_targets = {t: norm for t, (_, norm) in mapping.items() if norm in (_qty, _amount)}
    for it in value_of(f) or []:
        obj = it.get("valueObject") or {}
        row, confs, regions = {}, [], []
        for target, (name, norm) in mapping.items():
            sub = obj.get(name)
            row[target] = norm(value_of(sub))
            if sub and sub.get("confidence") is not None and row[target] is not None:
                confs.append(sub["confidence"])
            if sub and sub.get("source"):
                regions += parse_source(sub["source"])
        row["confidence"] = round(min(confs), 3) if confs else None
        row["ocr_confidence"] = view.ocr_confidence([s for sub in obj.values() for s in (sub or {}).get("spans") or []])
        row["regions"] = regions[:6]
        _verify_with_layout(row, table_rows, view, numeric_targets)
        out.append(row)
    return out


INVOICE_FIELDS = {"supplier_name": ("SupplierName", _text), "invoice_id": ("InvoiceId", _code),
                  "po_number": ("PurchaseOrderNumber", _code), "invoice_date": ("InvoiceDate", _text),
                  "due_date": ("DueDate", _text), "currency": ("Currency", _code), "subtotal": ("Subtotal", _amount),
                  "tax": ("TaxAmount", _amount), "total": ("TotalAmount", _amount)}
INVOICE_ITEMS = {"item_code": ("ItemCode", _code), "description": ("Description", _text), "quantity": ("Quantity", _qty),
                 "unit_price": ("UnitPrice", _amount), "amount": ("Amount", _amount)}
PO_FIELDS = {"po_number": ("PurchaseOrderNumber", _code), "revision": ("Revision", _qty), "supplier_name": ("SupplierName", _text),
             "po_date": ("OrderDate", _text), "currency": ("Currency", _code), "subtotal": ("Subtotal", _amount),
             "total": ("TotalAmount", _amount)}
PO_ITEMS = INVOICE_ITEMS
RECEIPT_FIELDS = {"document_kind": ("DocumentKind", _text), "doc_number": ("DocumentNumber", _code),
                  "po_number": ("PurchaseOrderNumber", _code), "document_date": ("DocumentDate", _text),
                  "handwritten_notes": ("HandwrittenNotes", _text), "stamp_text": ("StampText", _text)}
RECEIPT_ITEMS = {"item_code": ("ItemCode", _code), "description": ("Description", _text),
                 "qty_ordered_or_shipped": ("QuantityOrderedOrShipped", _qty), "qty_received": ("QuantityReceived", _qty),
                 "condition": ("Condition", _text)}
CRITICAL = ("supplier_name", "invoice_id", "po_number", "invoice_date", "currency", "subtotal", "tax", "total")


def _fields(view: ContentView, content: dict, mapping: dict) -> dict:
    raw = content.get("fields") or {}
    return {k: field_entry(view, raw.get(src), norm) for k, (src, norm) in mapping.items()}


def _layout_flags(items: list[dict]) -> list[str]:
    return [f"line {li.get('item_code')} ({m})" for li in items for m in li.get("layout_mismatch", [])]


def normalize_segment(category: str, content: dict) -> dict:
    """Map one routed CU content object to a normalized document (without envelope metadata)."""
    view = ContentView(content)
    base = {"markdown": view.md, "pages": view.pages(), "ocr": view.ocr_stats(), "lines": view.lines(),
            "page_range": [content.get("startPageNumber"), content.get("endPageNumber")]}
    raw_items = (content.get("fields") or {}).get("LineItems")
    if category == "invoice":
        fields = _fields(view, content, INVOICE_FIELDS)
        items = _items(view, raw_items, INVOICE_ITEMS, content)
        missing = [k for k in CRITICAL if fields[k]["value"] is None]
        return {**base, "doc_type": "invoice", "doc_id": fields["invoice_id"]["value"], "fields": fields, "line_items": items,
                "flags": {"prompt_injection": False, "low_confidence_fields": missing + _layout_flags(items)}}
    if category == "purchase_order":
        fields = _fields(view, content, PO_FIELDS)
        items = _items(view, raw_items, PO_ITEMS, content)
        return {**base, "doc_type": "purchase_order", "doc_id": fields["po_number"]["value"], "fields": fields,
                "line_items": items, "flags": {"low_confidence_fields": _layout_flags(items)}}
    if category == "goods_receipt":
        fields = _fields(view, content, RECEIPT_FIELDS)
        items = _items(view, raw_items, RECEIPT_ITEMS, content)
        kind = fields["document_kind"]["value"] if fields["document_kind"]["value"] in ("goods_receipt", "delivery_note") else "goods_receipt"
        return {**base, "doc_type": kind, "doc_id": fields["doc_number"]["value"], "fields": fields, "line_items": items,
                "observations": {"damage_reported": False, "conflicting_evidence": False},
                "flags": {"low_confidence_fields": _layout_flags(items)}}
    return {**base, "doc_type": "unknown", "doc_id": None, "fields": {}, "line_items": [], "flags": {}}
