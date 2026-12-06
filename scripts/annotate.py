"""Render annotated evidence: CU field/line regions (exact) and vision observations (model-estimated) on the source.

Usage:  python -m scripts.annotate INV-1001 INV-1002 DN-7004 [--source blob|local]
Writes runs/annotated/<doc_id>.png
  green  solid  : CU-extracted field (label: name, field confidence / OCR confidence)
  orange solid  : field flagged low-confidence / missing / layout mismatch
  red    dashed : visual observation from the vision model (region_source = model_estimated)
"""
from __future__ import annotations

import argparse
import io

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

from ap_agent.azure_clients import blob_service
from ap_agent.config import get_settings
from ap_agent.evidence import EvidenceStore
from ap_agent.identity import SYSTEM_EVAL_USER

S = get_settings()
PDF_SCALE = 2.0  # 144 dpi
GREEN, ORANGE, RED = (20, 150, 60), (230, 120, 0), (210, 30, 30)


def _font(size=16):
    try:
        return ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


def _page_image(doc: dict, page: int) -> tuple[Image.Image, float]:
    data = blob_service().get_blob_client(*doc["source"]["blob"].split("/", 1)).download_blob().readall()
    if doc["source"]["is_image"]:
        return Image.open(io.BytesIO(data)).convert("RGB"), 1.0
    pdf = pdfium.PdfDocument(data)
    return pdf[page - 1].render(scale=PDF_SCALE).to_pil().convert("RGB"), 72 * PDF_SCALE  # inches -> px


def _dashed(d: ImageDraw.ImageDraw, box, color, width=4, dash=14):
    x0, y0, x1, y1 = box
    for a, b, horiz in ((x0, x1, True), (y0, y1, False)):
        for s in range(int(a), int(b), dash * 2):
            e = min(s + dash, b)
            if horiz:
                d.line([(s, y0), (e, y0)], fill=color, width=width)
                d.line([(s, y1), (e, y1)], fill=color, width=width)
            else:
                d.line([(x0, s), (x0, e)], fill=color, width=width)
                d.line([(x1, s), (x1, e)], fill=color, width=width)


def annotate(doc: dict) -> str:
    page = (doc.get("page_range") or [1])[0] or 1
    img, k = _page_image(doc, page)
    d = ImageDraw.Draw(img)
    f = _font(max(14, img.width // 90))
    flagged = " ".join(map(str, (doc.get("flags") or {}).get("low_confidence_fields") or []))

    def box(region, color, label, dashed=False):
        x0, y0, x1, y1 = [v * k for v in region["bbox"]] if isinstance(region, dict) else region
        (_dashed if dashed else lambda dd, b, c, width=4: dd.rectangle(b, outline=c, width=width))(d, (x0, y0, x1, y1), color)
        tw = d.textlength(label, font=f)
        d.rectangle([x0, y0 - f.size - 6, x0 + tw + 8, y0], fill=color)
        d.text((x0 + 4, y0 - f.size - 4), label, fill="white", font=f)

    for name, fld in (doc.get("fields") or {}).items():
        regs = [r for r in fld.get("regions") or [] if r["page"] == page]
        if not regs:
            continue
        color = ORANGE if name in flagged else GREEN
        conf = fld.get("confidence")
        box(regs[0], color, f"{name}={fld.get('value')}  f={conf if conf is not None else 'n/a'} ocr={fld.get('ocr_confidence')}")
    for li in doc.get("line_items") or []:
        regs = [r for r in li.get("regions") or [] if r["page"] == page]
        if regs:
            color = ORANGE if li.get("layout_check") == "mismatch" else GREEN
            extra = " (filled from OCR table)" if li.get("filled_from_layout") else ""
            box(regs[0], color, f"line {li.get('item_code')} f={li.get('confidence')}{extra}")
    if "total" in flagged and doc["doc_type"] == "invoice" and not (doc["fields"].get("total") or {}).get("regions"):
        d.text((20, 20), "TOTAL: missing / obscured -> LOW_FIELD_CONFIDENCE", fill=ORANGE, font=_font(img.width // 45))
    for i, o in enumerate((doc.get("photo_evidence") or {}).get("visual_observations", [])):
        if o.get("bbox_px"):
            box(o["bbox_px"], RED, f"visual:{i} {o['kind']} (model-estimated)", dashed=True)
    if doc.get("readable") is False:
        d.text((20, img.height // 2), "UNREADABLE EVIDENCE", fill=RED, font=_font(img.width // 12))
    out = S.runs_dir / "annotated" / f"{doc['doc_id'].replace('#', '_')}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    return str(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("doc_ids", nargs="+")
    ap.add_argument("--source", default="blob", choices=["blob", "local"])
    a = ap.parse_args()
    store = EvidenceStore(a.source)
    for doc_id in a.doc_ids:
        print(annotate(store.get(doc_id, SYSTEM_EVAL_USER)))


if __name__ == "__main__":
    main()
