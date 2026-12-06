"""Content Understanding analyzers: definitions, idempotent creation, and version recording.

Schema choices (see README for the full rationale):
- Scalar business fields use method=extract with source + confidence, so every value is grounded in a document
  region and carries a service-reported confidence. Amounts use type=number (CU normalizes), dates use type=date.
- Line items are an array of objects (auto method) with field-level source/confidence.
- Bank/remittance details are deliberately NOT extracted (data minimization; not needed for reconciliation).
- Receipt-type documents share one schema (goods receipt notes and delivery notes) with a classify field for the kind.
- The router splits/classifies files; an explicit 'other' category routes unknown pages to human review.
- The agentic analyzer only uses generate fields (extract is unsupported in agentic mode preview).
"""
from __future__ import annotations

import json
import logging
import time

from .azure_clients import ContentUnderstanding
from .config import get_settings
from .observability import log_event

log = logging.getLogger("ap.cu")

ANALYZER_PREFIX = "ap_v1_"


def _x(type_: str, description: str, **extra) -> dict:
    """Extracted, grounded field (source region + confidence)."""
    return {"type": type_, "description": description, "method": "extract", "estimateSourceAndConfidence": True, **extra}


def _line_items(props: dict, description: str) -> dict:
    return {"type": "array", "description": description, "estimateSourceAndConfidence": True,
            "items": {"type": "object", "properties": props}}


def _models() -> dict:
    s = get_settings()
    return {"completion": s.reasoning_deployment, "embedding": s.embedding_deployment}


_DOC_CONFIG = {"returnDetails": True, "enableOcr": True, "enableLayout": True, "tableFormat": "html",
               "estimateFieldSourceAndConfidence": True, "enableFormula": False, "enableBarcode": False}

INVOICE = {
    "description": "Supplier invoice (bill) requesting payment from the buyer. May be a digital PDF or a phone photo.",
    "baseAnalyzerId": "prebuilt-document",
    "config": _DOC_CONFIG,
    "fieldSchema": {"name": "APInvoice", "fields": {
        "SupplierName": _x("string", "Legal name of the company that issued the invoice (the seller), from the letterhead. Not the Bill To party."),
        "InvoiceId": _x("string", "Invoice number, e.g. INV-1001."),
        "PurchaseOrderNumber": _x("string", "Purchase order number referenced by the invoice, e.g. PO-5001."),
        "InvoiceDate": _x("date", "Date the invoice was issued."),
        "DueDate": _x("date", "Payment due date."),
        "Currency": _x("string", "ISO 4217 currency code stated on the invoice, e.g. USD or EUR."),
        "Subtotal": _x("number", "Sum of line amounts before tax."),
        "TaxAmount": _x("number", "Total tax / VAT / sales tax amount."),
        "TotalAmount": _x("number", "Total amount due including tax."),
        "LineItems": _line_items({
            "ItemCode": {"type": "string", "description": "Item / SKU code"},
            "Description": {"type": "string"},
            "Quantity": {"type": "number"},
            "UnitPrice": {"type": "number"},
            "Amount": {"type": "number", "description": "Line amount = quantity x unit price"},
        }, "Every billed line item from the line-item table, including fees and surcharges."),
    }},
}

PURCHASE_ORDER = {
    "description": "Purchase order issued by the buyer to a supplier, possibly a revised version.",
    "baseAnalyzerId": "prebuilt-document",
    "config": _DOC_CONFIG,
    "fieldSchema": {"name": "APPurchaseOrder", "fields": {
        "PurchaseOrderNumber": _x("string", "Purchase order number, e.g. PO-5001."),
        "Revision": _x("number", "PO revision number; 1 if not stated."),
        "SupplierName": _x("string", "Name of the supplier / vendor the PO is addressed to (not the buyer)."),
        "OrderDate": _x("date", "PO date."),
        "Currency": _x("string", "ISO 4217 currency code."),
        "Subtotal": _x("number", "Subtotal before tax."),
        "TotalAmount": _x("number", "PO total including estimated tax."),
        "LineItems": _line_items({
            "ItemCode": {"type": "string"},
            "Description": {"type": "string"},
            "Quantity": {"type": "number"},
            "UnitPrice": {"type": "number"},
            "Amount": {"type": "number"},
        }, "Every ordered line item."),
    }},
}

GOODS_RECEIPT = {
    "description": "Proof that goods were received: a goods receipt note (GRN) or a supplier delivery note, "
                   "possibly photographed on a loading dock with handwriting and stamps.",
    "baseAnalyzerId": "prebuilt-document",
    "config": _DOC_CONFIG,
    "fieldSchema": {"name": "APGoodsReceipt", "fields": {
        "DocumentKind": {"type": "string", "method": "classify", "enum": ["goods_receipt", "delivery_note"],
                         "description": "goods_receipt for a buyer's receiving document; delivery_note for a supplier's shipping/delivery note."},
        "DocumentNumber": _x("string", "GRN number (e.g. GRN-7001) or delivery note number (e.g. DN-7003)."),
        "PurchaseOrderNumber": _x("string", "Referenced purchase order number."),
        "DocumentDate": _x("date", "Receipt date or ship date."),
        "LineItems": _line_items({
            "ItemCode": {"type": "string"},
            "Description": {"type": "string"},
            "QuantityOrderedOrShipped": {"type": "number", "description": "Printed ordered (GRN) or shipped (delivery note) quantity"},
            "QuantityReceived": {"type": "number", "description": "Printed received quantity column if present; otherwise leave empty"},
            "Condition": {"type": "string"},
        }, "Line items with quantities."),
        "HandwrittenNotes": {"type": "string", "method": "generate", "estimateSourceAndConfidence": True,
                             "description": "Verbatim transcription of any handwritten annotations; empty if none."},
        "StampText": {"type": "string", "method": "generate", "estimateSourceAndConfidence": True,
                      "description": "Text of any rubber stamp; empty if none."},
    }},
}

AGENTIC_RECONCILE = {
    "description": "Reconcile one bundled file that contains an invoice, its purchase order and its goods receipt.",
    "baseAnalyzerId": "prebuilt-document",
    "config": {"workflow": "agentic", "returnDetails": True},
    "fieldSchema": {"name": "APBundleReconciliation", "fields": {
        "InvoiceTotal": {"type": "number", "method": "generate", "description": "Invoice total amount due including tax."},
        "PurchaseOrderTotal": {"type": "number", "method": "generate", "description": "PO total including estimated tax."},
        "ReceivedValue": {"type": "number", "method": "generate",
                          "description": "Value of goods actually received: sum over invoice lines of received quantity x invoice unit price, plus tax at the invoice tax rate."},
        "TotalsMatch": {"type": "boolean", "method": "generate",
                        "description": "True only if, for every invoice line, the item is on the PO at the same or lower unit price and "
                                       "the invoiced quantity equals the received quantity, and the invoice total equals the PO total. Otherwise false."},
        "DiscrepancyReasons": {"type": "array", "method": "generate", "items": {"type": "string"},
                               "description": "One short reason per discrepancy, naming the item code and the conflicting values. Empty if TotalsMatch is true."},
    }},
}


def analyzer_ids() -> dict:
    return {k: ANALYZER_PREFIX + k for k in ("invoice", "purchase_order", "goods_receipt", "router", "agentic_reconcile")}


def prebuilt_choice(cu: ContentUnderstanding) -> dict:
    """Use prebuilt-invoice/-receipt only if they support the completion model we have deployed."""
    want = get_settings().reasoning_deployment
    choice = {}
    for kind, prebuilt in (("invoice", "prebuilt-invoice"), ("goods_receipt", "prebuilt-receipt")):
        r = cu.request("GET", f"analyzers/{prebuilt}")
        supported = r.json().get("supportedModels", {}).get("completion", []) if r.ok else []
        usable = want in supported
        choice[kind] = {"prebuilt": prebuilt, "usable": usable, "supported_completion_models": supported,
                        "reason": "prebuilt supports deployed model" if usable else
                        f"prebuilt does not support '{want}' (ModelNotSupported); using custom analyzer on prebuilt-document"}
    return choice


def _router(ids: dict, choice: dict) -> dict:
    inv = "prebuilt-invoice" if choice["invoice"]["usable"] else ids["invoice"]
    return {
        "description": "Accounts-payable intake router: split a file into documents and route each to a typed analyzer.",
        "baseAnalyzerId": "prebuilt-document",
        "config": {**_DOC_CONFIG, "enableSegment": True, "contentCategories": {
            "invoice": {"description": "A supplier invoice / bill requesting payment, with invoice number, line items and total due.",
                        "analyzerId": inv},
            "purchase_order": {"description": "A buyer purchase order (PO) sent to a supplier, with PO number and ordered lines.",
                               "analyzerId": ids["purchase_order"]},
            "goods_receipt": {"description": "Goods receipt note, delivery note, packing slip or proof of delivery, including photos "
                                             "of delivery paperwork next to delivered cartons.",
                              "analyzerId": ids["goods_receipt"]},
            "other": {"description": "Anything else: newsletters, marketing, letters, statements, or unrecognizable content."},
        }},
    }


def _put(cu: ContentUnderstanding, analyzer_id: str, body: dict, api_version: str | None = None) -> dict:
    body = {**body, "models": _models()}
    r = cu.request("PUT", f"analyzers/{analyzer_id}?allowReplace=true", api_version=api_version, data=json.dumps(body),
                   name="cu.create_analyzer")
    if r.status_code >= 400:
        raise RuntimeError(f"create {analyzer_id} failed: HTTP {r.status_code} {r.text[:800]}")
    op = r.headers.get("Operation-Location")
    for _ in range(90):
        if not op:
            break
        st = cu.request("GET", op.split("/contentunderstanding/", 1)[1].split("?")[0], api_version=api_version).json()
        if st.get("status") in ("Succeeded", "Failed"):
            if st["status"] == "Failed":
                raise RuntimeError(f"create {analyzer_id} failed: {json.dumps(st.get('error'))[:800]}")
            break
        time.sleep(2)
    info = cu.request("GET", f"analyzers/{analyzer_id}", api_version=api_version).json()
    return {"analyzerId": analyzer_id, "status": info.get("status"), "createdAt": info.get("createdAt"),
            "lastModifiedAt": info.get("lastModifiedAt"), "workflow": (info.get("config") or {}).get("workflow"),
            "models": info.get("models"), "apiVersion": api_version or cu.ga, "baseAnalyzerId": info.get("baseAnalyzerId")}


def ensure_analyzers(include_agentic: bool = True) -> dict:
    """Create/replace all custom analyzers and write runs/analyzers_manifest.json (service + analyzer versions)."""
    s = get_settings()
    cu = ContentUnderstanding()
    ids = analyzer_ids()
    choice = prebuilt_choice(cu)
    manifest = {"cu_endpoint": s.ai_endpoint, "cu_api_version": cu.ga, "cu_preview_api_version": cu.preview,
                "prebuilt_choice": choice, "analyzers": {}}
    for key, body in (("invoice", INVOICE), ("purchase_order", PURCHASE_ORDER), ("goods_receipt", GOODS_RECEIPT)):
        manifest["analyzers"][key] = _put(cu, ids[key], body)
        log_event(log, "analyzer ready", **manifest["analyzers"][key])
    manifest["analyzers"]["router"] = _put(cu, ids["router"], _router(ids, choice))
    if include_agentic:
        try:
            manifest["analyzers"]["agentic_reconcile"] = _put(cu, ids["agentic_reconcile"], AGENTIC_RECONCILE, api_version=cu.preview)
        except RuntimeError as exc:  # preview may be unavailable; the Foundry tool-based fallback covers this
            manifest["analyzers"]["agentic_reconcile"] = {"analyzerId": ids["agentic_reconcile"], "status": "unavailable", "error": str(exc)}
    out = s.runs_dir / "analyzers_manifest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    m = ensure_analyzers()
    for k, v in m["analyzers"].items():
        print(f"{k:<18} {v.get('analyzerId'):<28} {v.get('status')!s:<10} workflow={v.get('workflow')} {v.get('error', '')[:300]}")
    for k, v in m["prebuilt_choice"].items():
        print(f"prebuilt for {k}: usable={v['usable']} - {v['reason']}")
