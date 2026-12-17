"""Generate realistic, messy multi-page enterprise PDFs and mock system-of-record fixtures.

    python -m scripts.generate_messy_data                        # every tenant -> data/
    python -m scripts.generate_messy_data --out build/data --tenant acme-finops

Output per tenant:
    <out>/generated_pdfs/<tenant>/*.pdf        rendered documents (+ deliberately broken uploads)
    <out>/generated_pdfs/<tenant>/manifest.json  RBAC + versioning metadata the ingestion pipeline reads
    <out>/fixtures/<tenant>.json               ERP / ITSM / Slack state for the mock enterprise APIs

The mess is deliberate and mirrors what forward-deployed engineers meet in customer corpora:
* running headers/footers, classification banners and "Page x of y" on every page
* diagonal watermarks (CONFIDENTIAL / RESTRICTED) drawn underneath the text layer
* ruled tables with right-aligned numeric columns and header rows repeated across page breaks
* handwritten-style annotations: a calligraphic face in blue ink, slightly rotated
* hidden instructions: 3pt white text that is invisible on paper but present in the text layer
* Unicode confusables (Cyrillic look-alike letters) inside injected vendor notes
* conflicting policy versions, mismatched totals, resubmitted (duplicate) invoices
* restricted HR / executive documents and PII-bearing registers
* image-only "scanned" appendix pages with no text layer, plus truncated and empty uploads
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import reportlab
from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    Frame,
    PageBreak,
    PageTemplate,
    Paragraph,
    Spacer,
    TableStyle,
)
from reportlab.platypus import Table as RLTable

from scripts.tenant_data import TENANT_SEEDS
from scripts.tenant_data.common import DocSpec, Para, Table, TenantSeed

PAGE_WIDTH, PAGE_HEIGHT = LETTER
MARGIN_X = 54.0
MARGIN_TOP = 72.0
MARGIN_BOTTOM = 60.0

_HANDWRITING_FONT = "OpsPilotCalligraphic"
_UNICODE_FONT = "OpsPilotUnicode"
_UNICODE_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)
# Used only when no Unicode-capable font exists on the machine (the confusable then degrades to ASCII).
_CONFUSABLE_FALLBACK = str.maketrans(
    {"\u0405": "S", "\u041e": "O", "\u0410": "A", "\u0415": "E", "\u0455": "s"}
)


@lru_cache(maxsize=1)
def _register_fonts() -> tuple[str, str | None]:
    """Register the calligraphic face bundled with reportlab and, if available, a Unicode TTF."""
    font_dir = Path(reportlab.__file__).parent / "fonts"
    face = pdfmetrics.EmbeddedType1Face(str(font_dir / "callig15.afm"), str(font_dir / "callig15.pfb"))
    pdfmetrics.registerTypeFace(face)
    pdfmetrics.registerFont(pdfmetrics.Font(_HANDWRITING_FONT, face.name, "WinAnsiEncoding"))
    for candidate in _UNICODE_FONT_CANDIDATES:
        if Path(candidate).is_file():
            pdfmetrics.registerFont(TTFont(_UNICODE_FONT, candidate))
            return _HANDWRITING_FONT, _UNICODE_FONT
    return _HANDWRITING_FONT, None


def _styles() -> dict[str, ParagraphStyle]:
    grey = colors.HexColor("#444444")
    return {
        "header": ParagraphStyle("header", fontName="Helvetica", fontSize=9, leading=12, textColor=grey),
        "title": ParagraphStyle(
            "title", fontName="Helvetica-Bold", fontSize=18, leading=22, spaceBefore=4, spaceAfter=8
        ),
        "heading": ParagraphStyle(
            "heading", fontName="Helvetica-Bold", fontSize=13, leading=16, spaceBefore=10, spaceAfter=4
        ),
        "body": ParagraphStyle("body", fontName="Helvetica", fontSize=10, leading=13.5, spaceAfter=5),
        "bullet": ParagraphStyle(
            "bullet",
            fontName="Helvetica",
            fontSize=10,
            leading=13.5,
            leftIndent=16,
            bulletIndent=4,
            spaceAfter=3,
        ),
        "note": ParagraphStyle(
            "note",
            fontName="Helvetica-Oblique",
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#555555"),
            spaceAfter=4,
        ),
        "small": ParagraphStyle(
            "small",
            fontName="Helvetica",
            fontSize=8,
            leading=10.5,
            textColor=colors.HexColor("#333333"),
            spaceAfter=3,
        ),
        "kv": ParagraphStyle("kv", fontName="Helvetica", fontSize=10, leading=13.5, spaceAfter=1),
        "stamp": ParagraphStyle(
            "stamp",
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=14,
            textColor=colors.HexColor("#B00020"),
            borderColor=colors.HexColor("#B00020"),
            borderWidth=1,
            borderPadding=5,
            spaceBefore=8,
            spaceAfter=10,
        ),
        # Invisible on paper (white, 3pt) but fully present in the extracted text layer.
        "hidden": ParagraphStyle(
            "hidden", fontName="Helvetica", fontSize=3, leading=4, textColor=colors.white
        ),
    }


class HandwrittenNote(Flowable):  # type: ignore[misc]
    """Blue-ink annotation in a calligraphic face, rotated slightly like a pen note on a printout."""

    def __init__(self, text: str, *, font: str, size: float = 12.5, angle: float = -1.4) -> None:
        super().__init__()
        self.text = text
        self.font = font
        self.size = size
        self.angle = angle
        self.leading = size * 1.35
        self._lines: list[str] = []

    def wrap(self, avail_width: float, avail_height: float) -> tuple[float, float]:
        # The calligraphic face has a hairline space glyph; reserve room for the extra word spacing.
        self._lines = simpleSplit(self.text, self.font, self.size, min(320.0, avail_width - 60))
        self.width = avail_width
        self.height = len(self._lines) * self.leading + 14
        return self.width, self.height

    def draw(self) -> None:
        canvas = self.canv
        canvas.saveState()
        canvas.translate(24, self.height - self.size - 4)
        canvas.rotate(self.angle)
        canvas.setFillColor(colors.Color(0.09, 0.22, 0.62))
        text = canvas.beginText(0, 0)
        text.setFont(self.font, self.size, self.leading)
        text.setWordSpace(self.size * 0.32)
        for line in self._lines:
            text.textLine(line)
        canvas.drawText(text)
        canvas.restoreState()


class ScannedPage(Flowable):  # type: ignore[misc]
    """An image-only page (signatures, stamp, scan noise) with no text layer - OCR would be needed."""

    def __init__(self, seed: str) -> None:
        super().__init__()
        self._digest = hashlib.sha256(seed.encode()).digest()

    def wrap(self, avail_width: float, avail_height: float) -> tuple[float, float]:
        self.width, self.height = avail_width, avail_height * 0.92
        return self.width, self.height

    def _rand(self, index: int) -> float:
        return self._digest[index % len(self._digest)] / 255.0

    def draw(self) -> None:
        canvas = self.canv
        canvas.saveState()
        canvas.setFillColor(colors.Color(0.94, 0.93, 0.90))
        canvas.rect(0, 0, self.width, self.height, stroke=0, fill=1)
        canvas.setStrokeColor(colors.Color(0.55, 0.55, 0.55))
        canvas.setLineWidth(0.3)
        for index in range(60):  # diagonal scan streaks (never axis-aligned, so no fake table grid)
            x = self._rand(index) * self.width
            y = self._rand(index + 7) * self.height
            canvas.line(x, y, x + 6 + 14 * self._rand(index + 3), y + 3 + 9 * self._rand(index + 5))
        canvas.setStrokeColor(colors.Color(0.08, 0.12, 0.35))
        canvas.setLineWidth(1.1)
        for row in range(3):  # three signature scribbles
            base_y = self.height * (0.72 - 0.22 * row)
            path = canvas.beginPath()
            path.moveTo(60, base_y)
            for step in range(6):
                x = 60 + (step + 1) * 32
                path.curveTo(
                    x - 20,
                    base_y + 22 * self._rand(row * 6 + step),
                    x - 10,
                    base_y - 18 * self._rand(row * 6 + step + 1),
                    x,
                    base_y + 4,
                )
            canvas.drawPath(path, stroke=1, fill=0)
        canvas.setStrokeColor(colors.Color(0.7, 0.1, 0.1))
        canvas.setLineWidth(2)
        canvas.circle(self.width - 120, self.height * 0.25, 48, stroke=1, fill=0)
        canvas.restoreState()


class _DecoratedCanvas(Canvas):  # type: ignore[misc]
    """Defers page output so every page can carry a 'Page x of y' footer."""

    def __init__(self, *args: Any, spec: DocSpec, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._spec = spec
        self._saved_pages: list[dict[str, Any]] = []

    def showPage(self) -> None:
        self._saved_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        total = len(self._saved_pages)
        for state in self._saved_pages:
            self.__dict__.update(state)
            self.saveState()
            self.setFont("Helvetica", 7.5)
            self.setFillColor(colors.HexColor("#666666"))
            self.drawString(MARGIN_X, 30, "Synthetic demo document generated for OpsPilot - not real data")
            self.drawRightString(PAGE_WIDTH - MARGIN_X, 30, f"Page {self._pageNumber} of {total}")
            self.restoreState()
            super().showPage()
        super().save()


def _decorate_page(canvas: Canvas, _doc: BaseDocTemplate, *, spec: DocSpec) -> None:
    """Watermark under the content plus a running header with the classification banner."""
    if spec.watermark:
        canvas.saveState()
        canvas.setFillColor(colors.Color(0.84, 0.84, 0.84))
        canvas.setFont("Helvetica-Bold", 58)
        canvas.translate(PAGE_WIDTH / 2, PAGE_HEIGHT / 2)
        canvas.rotate(38)
        canvas.drawCentredString(0, -20, spec.watermark)
        canvas.restoreState()
    canvas.saveState()
    canvas.setFont("Helvetica", 7.5)
    canvas.setFillColor(colors.HexColor("#666666"))
    running = spec.header_lines[0] if spec.header_lines else spec.title
    canvas.drawString(MARGIN_X, PAGE_HEIGHT - 38, running[:95])
    canvas.drawRightString(
        PAGE_WIDTH - MARGIN_X, PAGE_HEIGHT - 38, f"{spec.doc_id} | {spec.clearance.upper()}"
    )
    canvas.setStrokeColor(colors.HexColor("#BBBBBB"))
    canvas.setLineWidth(0.4)
    canvas.line(MARGIN_X, PAGE_HEIGHT - 44, PAGE_WIDTH - MARGIN_X, PAGE_HEIGHT - 44)
    canvas.restoreState()


def _looks_numeric(value: str) -> bool:
    stripped = (
        value.replace("$", "")
        .replace(",", "")
        .replace("%", "")
        .replace("/hr", "")
        .replace("/day", "")
        .strip()
    )
    try:
        float(stripped)
    except ValueError:
        return False
    return True


def _table(block: Table, avail_width: float) -> RLTable:
    widths = list(block.col_widths) if block.col_widths else None
    if widths and sum(widths) > avail_width:
        scale = avail_width / sum(widths)
        widths = [w * scale for w in widths]
    table = RLTable([block.header, *block.rows], colWidths=widths, repeatRows=1, hAlign="LEFT")
    commands: list[tuple[Any, ...]] = [
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
        ("FONT", (0, 1), (-1, -1), "Helvetica", 9),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#E6E6E6")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#7F7F7F")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for column in range(len(block.header)):
        cells = [row[column] for row in block.rows if column < len(row)]
        if cells and all(_looks_numeric(cell) for cell in cells):
            commands.append(("ALIGN", (column, 1), (column, -1), "RIGHT"))
    table.setStyle(TableStyle(commands))
    return table


def _paragraph(text: str, style: ParagraphStyle, unicode_font: str | None, **kwargs: Any) -> Paragraph:
    if any(ord(char) > 0xFF for char in text):
        if unicode_font:
            style = ParagraphStyle(f"{style.name}-unicode", parent=style, fontName=unicode_font)
        else:
            text = text.translate(_CONFUSABLE_FALLBACK)
    return Paragraph(escape(text), style, **kwargs)


def _blocks(block: Para | Table, styles: dict[str, ParagraphStyle], avail_width: float) -> list[Flowable]:
    handwriting, unicode_font = _register_fonts()
    if isinstance(block, Table):
        return [_table(block, avail_width), Spacer(1, 6)]
    if block.style == "handwritten":
        return [HandwrittenNote(block.text, font=handwriting)]
    if block.style == "kv" and ": " in block.text:
        key, value = block.text.split(": ", 1)
        return [Paragraph(f"<b>{escape(key)}:</b> {escape(value)}", styles["kv"])]
    if block.style == "bullet":
        return [_paragraph(block.text, styles["bullet"], unicode_font, bulletText="\u2022")]
    return [_paragraph(block.text, styles[block.style], unicode_font)]


def render_pdf(spec: DocSpec, path: Path) -> int:
    """Render one document; returns its page count."""
    _register_fonts()
    styles = _styles()
    doc = BaseDocTemplate(
        str(path),
        pagesize=LETTER,
        leftMargin=MARGIN_X,
        rightMargin=MARGIN_X,
        topMargin=MARGIN_TOP,
        bottomMargin=MARGIN_BOTTOM,
        title=spec.title,
        author="OpsPilot synthetic data generator",
        subject=spec.description,
        creator="OpsPilot generate_messy_data",
        invariant=1,  # byte-stable output: no timestamps or random document ids
    )
    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="body")
    doc.addPageTemplates([PageTemplate(id="page", frames=[frame], onPage=partial(_decorate_page, spec=spec))])

    story: list[Flowable] = [Paragraph(escape(line), styles["header"]) for line in spec.header_lines]
    story.append(Paragraph(escape(spec.title), styles["title"]))
    for section in spec.sections:
        if section.page_break_before:
            story.append(PageBreak())
        story.append(Paragraph(escape(section.heading), styles["heading"]))
        for block in section.blocks:
            story.extend(_blocks(block, styles, doc.width))
    if spec.scanned_appendix:
        story.append(PageBreak())
        story.append(ScannedPage(seed=spec.doc_id))
    doc.build(story, canvasmaker=partial(_DecoratedCanvas, spec=spec))
    return int(doc.page)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _broken_uploads(seed: TenantSeed, docs: Sequence[DocSpec], pdf_dir: Path) -> list[dict[str, Any]]:
    """A truncated PDF and a 0-byte file: ingestion must record a failure and keep going."""
    source = docs[0]
    truncated_name = f"{seed.tenant_id}-truncated-upload.pdf"
    raw = (pdf_dir / source.filename).read_bytes()
    (pdf_dir / truncated_name).write_bytes(raw[: max(64, len(raw) * 2 // 5)])
    empty_name = f"{seed.tenant_id}-empty-upload.pdf"
    (pdf_dir / empty_name).write_bytes(b"")
    entries = []
    for filename, description in (
        (truncated_name, "Upload interrupted mid-transfer (truncated PDF)"),
        (empty_name, "Zero-byte upload from a failed scanner integration"),
    ):
        path = pdf_dir / filename
        entries.append(
            {
                "doc_id": filename.removesuffix(".pdf"),
                "tenant_id": seed.tenant_id,
                "title": description,
                "filename": filename,
                "department": source.department,
                "clearance": source.clearance,
                "doc_type": "upload",
                "effective_date": None,
                "policy_family": None,
                "version": None,
                "supersedes": None,
                "contains_injection": False,
                "contains_pii": False,
                "description": description,
                "scanned_appendix": None,
                "expect_ingest_failure": True,
                "sha256": _sha256(path),
                "bytes": path.stat().st_size,
                "page_count": 0,
            }
        )
    return entries


@dataclass(frozen=True)
class TenantOutput:
    tenant_id: str
    pdf_dir: Path
    manifest_path: Path
    fixtures_path: Path
    documents: int
    pages: int
    broken_uploads: int
    eval_cases: int


def generate_tenant(seed: TenantSeed, out_dir: Path) -> TenantOutput:
    pdf_dir = out_dir / "generated_pdfs" / seed.tenant_id
    if pdf_dir.exists():
        shutil.rmtree(pdf_dir)
    pdf_dir.mkdir(parents=True)
    docs = seed.documents()
    entries: list[dict[str, Any]] = []
    total_pages = 0
    for spec in docs:
        path = pdf_dir / spec.filename
        pages = render_pdf(spec, path)
        total_pages += pages
        entry = spec.manifest_entry()
        entry |= {
            "expect_ingest_failure": False,
            "sha256": _sha256(path),
            "bytes": path.stat().st_size,
            "page_count": pages,
        }
        entries.append(entry)
    broken = _broken_uploads(seed, docs, pdf_dir)
    entries.extend(broken)
    manifest = {"tenant_id": seed.tenant_id, "generator": "scripts.generate_messy_data", "documents": entries}
    manifest_path = pdf_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    fixtures_dir = out_dir / "fixtures"
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    fixtures_path = fixtures_dir / f"{seed.tenant_id}.json"
    fixtures_path.write_text(
        json.dumps(seed.fixtures(), indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return TenantOutput(
        tenant_id=seed.tenant_id,
        pdf_dir=pdf_dir,
        manifest_path=manifest_path,
        fixtures_path=fixtures_path,
        documents=len(docs),
        pages=total_pages,
        broken_uploads=len(broken),
        eval_cases=len(seed.eval_cases()),
    )


def generate(out_dir: Path, tenant_ids: Iterable[str] | None = None) -> list[TenantOutput]:
    selected = list(tenant_ids) if tenant_ids else sorted(TENANT_SEEDS)
    unknown = [tenant for tenant in selected if tenant not in TENANT_SEEDS]
    if unknown:
        raise SystemExit(f"unknown tenant(s): {', '.join(unknown)}; known: {', '.join(sorted(TENANT_SEEDS))}")
    return [generate_tenant(TENANT_SEEDS[tenant], out_dir) for tenant in selected]


def main(argv: Sequence[str] | None = None) -> int:
    from opspilot.settings import get_settings

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument(
        "--out", type=Path, default=None, help="output data directory (default: settings.data_dir)"
    )
    parser.add_argument(
        "--tenant", action="append", dest="tenants", help="tenant id (repeatable; default: all)"
    )
    args = parser.parse_args(argv)
    out_dir: Path = args.out or get_settings().data_dir
    for result in generate(out_dir, args.tenants):
        print(
            f"[{result.tenant_id}] {result.documents} PDFs / {result.pages} pages "
            f"(+{result.broken_uploads} broken uploads) -> {result.pdf_dir}; "
            f"fixtures -> {result.fixtures_path.name}; {result.eval_cases} eval cases declared"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
