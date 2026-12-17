"""Layout-aware PDF extraction into citation-ready chunks.

Every chunk keeps `(page_number, section)` so answers can cite `(doc_id, page_number, section,
exact_quote)`. The extractor is deliberately defensive about real-world mess:

* glyphs rotated by more than ~10 degrees (diagonal watermarks, stamps) are dropped from the text
  layer; slightly skewed annotations are kept and read in content-stream order
* running headers / footers (classification banners, "Page x of y") are removed by page band
* headings are detected from font metrics (size relative to body text, or short all-bold lines)
* ruled tables become their own chunks, rendered as `| cell | cell |` rows with the header row
  repeated in every chunk of a split table; single-cell "tables" (boxed stamps) stay plain text
* concealed text (white fill or a font below 5pt) is kept - it is exactly what an attacker hides -
  but reported as a document warning; downstream injection screening runs on it at query time
* pages without a text layer (scans) and unreadable / truncated / empty files produce warnings or a
  failed status instead of an exception that would abort a batch ingest
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pdfplumber

ROTATION_LIMIT = 0.18  # |sin(angle)| above which glyphs are treated as watermark / stamp
HEADER_BAND = 0.075  # top 7.5% of the page
FOOTER_BAND = 0.93  # bottom 7% of the page
MICRO_FONT_PT = 5.0
DEFAULT_MAX_CHARS = 900
DEFAULT_MAX_PAGES = 2000  # a PDF claiming more pages is refused before any page is parsed
_BOLD_MARKERS = ("bold", "black", "heavy", "semibold", "demi")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
_CID = re.compile(r"\(cid:\d+\)")
_BULLET_PREFIX = re.compile(r"^(?:\(cid:\d+\)|[•◦▪‣●⁃])\s*")


@dataclass
class _Line:
    page: int
    top: float
    bottom: float
    text: str
    size: float
    bold: bool
    concealed: bool
    bullet: bool = False


@dataclass
class _TableBlock:
    page: int
    top: float
    bottom: float
    rows: list[list[str]]


@dataclass(frozen=True)
class ChunkDraft:
    page_number: int
    section: str
    chunk_index: int
    content: str
    kind: Literal["text", "table"]


@dataclass
class ExtractionResult:
    page_count: int
    chunks: list[ChunkDraft] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _is_bold(fontname: str) -> bool:
    name = fontname.lower()
    return any(marker in name for marker in _BOLD_MARKERS)


def _is_white(color: Any) -> bool:
    if color is None:
        return False
    values = color if isinstance(color, list | tuple) else [color]
    numeric = [float(v) for v in values if isinstance(v, int | float)]
    # Gray (1 component) or RGB (3); CMYK white is all zeros (4 components).
    if len(numeric) == 4:
        return all(v <= 0.02 for v in numeric)
    return bool(numeric) and all(v >= 0.97 for v in numeric)


def _clean_cell(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _inside(word: dict[str, Any], bbox: tuple[float, float, float, float]) -> bool:
    x0, top, x1, bottom = bbox
    cx = (float(word["x0"]) + float(word["x1"])) / 2
    cy = (float(word["top"]) + float(word["bottom"])) / 2
    return x0 <= cx <= x1 and top <= cy <= bottom


def _normalize_line(line: _Line) -> tuple[_Line, int]:
    """List markers become a bullet flag; other unmapped glyph codes `(cid:N)` are removed and counted."""
    text = line.text
    match = _BULLET_PREFIX.match(text)
    if match:
        line.bullet = True
        text = text[match.end() :]
    cleaned, removed = _CID.subn("", text)
    line.text = re.sub(r"\s{2,}", " ", cleaned).strip()
    return line, removed


def _group_lines(words: Sequence[dict[str, Any]], page_number: int) -> list[_Line]:
    """Group words (in content-stream order) into visual lines; tolerant of slightly skewed text."""
    lines: list[list[dict[str, Any]]] = []
    for word in words:
        if lines:
            previous = lines[-1][-1]
            tolerance = max(1.5, 0.5 * min(float(word["size"]), float(previous["size"])))
            same_row = abs(float(word["top"]) - float(previous["top"])) <= tolerance
            moving_right = float(word["x0"]) >= float(previous["x1"]) - 1.0
            if same_row and moving_right:
                lines[-1].append(word)
                continue
        lines.append([word])
    result: list[_Line] = []
    for group in lines:
        sizes: Counter[float] = Counter()
        for word in group:
            sizes[round(float(word["size"]), 1)] += len(word["text"])
        result.append(
            _Line(
                page=page_number,
                top=min(float(w["top"]) for w in group),
                bottom=max(float(w["bottom"]) for w in group),
                text=" ".join(str(w["text"]) for w in group),
                size=sizes.most_common(1)[0][0],
                bold=all(_is_bold(str(w["fontname"])) for w in group),
                concealed=all(
                    float(w["size"]) < MICRO_FONT_PT or _is_white(w.get("non_stroking_color")) for w in group
                ),
            )
        )
    return result


def _extract_page(page: Any, page_number: int, warnings: list[str]) -> list[_Line | _TableBlock]:
    rotated = 0

    def keep(obj: dict[str, Any]) -> bool:
        nonlocal rotated
        if obj.get("object_type") != "char":
            return True
        matrix = obj.get("matrix") or (1, 0, 0, 1, 0, 0)
        if abs(float(matrix[1])) > ROTATION_LIMIT or abs(float(matrix[2])) > ROTATION_LIMIT:
            rotated += 1
            return False
        return True

    filtered = page.filter(keep)
    height = float(page.height)
    tables: list[_TableBlock] = []
    table_boxes: list[tuple[float, float, float, float]] = []
    for table in filtered.find_tables():
        rows = [[_clean_cell(cell) for cell in row] for row in table.extract()]
        rows = [row for row in rows if any(row)]
        if len(rows) < 2 or max(len(row) for row in rows) < 2:
            continue  # boxed stamp / callout, not a data table: keep its words as text
        x0, top, x1, bottom = (float(v) for v in table.bbox)
        table_boxes.append((x0, top, x1, bottom))
        tables.append(_TableBlock(page=page_number, top=top, bottom=bottom, rows=rows))

    # `size` is deliberately not an extra_attr: pdfminer reports the *rotated bounding-box* height as
    # the size of skewed glyphs, which differs per glyph and would split skewed words letter by letter.
    words = filtered.extract_words(
        use_text_flow=True,
        keep_blank_chars=False,
        extra_attrs=["fontname", "non_stroking_color"],
        return_chars=True,
    )
    for word in words:
        word["size"] = round(min(float(char["size"]) for char in word.pop("chars")), 1)
    body_words = [
        word
        for word in words
        if float(word["top"]) >= height * HEADER_BAND
        and float(word["bottom"]) <= height * FOOTER_BAND
        and not any(_inside(word, box) for box in table_boxes)
    ]
    lines: list[_Line] = []
    unmapped = 0
    for raw_line in _group_lines(body_words, page_number):
        line, removed = _normalize_line(raw_line)
        unmapped += removed
        if line.text:
            lines.append(line)
    concealed = sum(1 for line in lines if line.concealed)
    if unmapped:
        warnings.append(
            f"page {page_number}: removed {unmapped} unmapped glyph code(s) (font without ToUnicode map)"
        )
    if rotated:
        warnings.append(f"page {page_number}: dropped {rotated} rotated glyphs (watermark/stamp)")
    if concealed:
        warnings.append(
            f"page {page_number}: {concealed} line(s) of concealed text (white or <{MICRO_FONT_PT:g}pt font) kept for screening"
        )
    if not lines and not tables:
        warnings.append(
            f"page {page_number}: no extractable text layer (image-only or scanned page; OCR not configured)"
        )
    blocks: list[_Line | _TableBlock] = [*lines, *tables]
    blocks.sort(key=lambda block: block.top)
    return blocks


def _split_long(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    pieces: list[str] = []
    current = ""
    for sentence in _SENTENCE_BREAK.split(text):
        while len(sentence) > max_chars:  # pathological sentence: hard wrap on whitespace
            cut = sentence.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            if current:
                pieces.append(current)
                current = ""
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        candidate = f"{current} {sentence}".strip() if current else sentence
        if len(candidate) > max_chars and current:
            pieces.append(current)
            current = sentence
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces


def _table_chunks(rows: list[list[str]], max_chars: int) -> list[str]:
    rendered = ["| " + " | ".join(row) + " |" for row in rows]
    header, body = rendered[0], rendered[1:]
    chunks: list[str] = []
    current = [header]
    for row in body:
        if len("\n".join([*current, row])) > max_chars and len(current) > 1:
            chunks.append("\n".join(current))
            current = [header]
        current.append(row)
    chunks.append("\n".join(current))
    return chunks


def _body_size(lines: Iterable[_Line]) -> float:
    weights: Counter[float] = Counter()
    for line in lines:
        if not line.concealed:
            weights[line.size] += len(line.text)
    return weights.most_common(1)[0][0] if weights else 10.0


def _is_heading(line: _Line, body_size: float) -> bool:
    """Bold + larger than body, title-sized, or a short all-bold line. Large *regular* text (e.g. a
    handwritten annotation) is not a heading."""
    text = line.text.strip()
    if not text or line.concealed or len(text) > 100 or text.endswith((".", ";", ",")):
        return False  # sentences (e.g. a bold "RESUBMITTED - SECOND NOTICE." stamp) are body text
    if line.size >= body_size + 4.0:
        return True
    if line.bold and line.size >= body_size + 1.0:
        return True
    return line.bold and len(text) <= 80 and not text.endswith(":") and line.size >= body_size - 0.5


def build_chunks(
    blocks: Sequence[_Line | _TableBlock], max_chars: int = DEFAULT_MAX_CHARS
) -> list[ChunkDraft]:
    """Assemble lines into paragraphs and paragraphs into page-local, section-scoped chunks."""
    body_size = _body_size(block for block in blocks if isinstance(block, _Line))
    drafts: list[tuple[int, str, str, Literal["text", "table"]]] = []
    section = "Header"
    paragraphs: list[str] = []
    buffer: list[_Line] = []
    page_of_buffer = 0

    def flush_paragraph() -> None:
        nonlocal buffer
        if buffer:
            text = " ".join(line.text for line in buffer).strip()
            paragraphs.append(f"• {text}" if buffer[0].bullet else text)
            buffer = []

    def flush_chunk() -> None:
        nonlocal paragraphs
        flush_paragraph()
        current = ""
        for paragraph in paragraphs:
            for piece in _split_long(paragraph, max_chars):
                candidate = f"{current}\n{piece}" if current else piece
                if len(candidate) > max_chars and current:
                    drafts.append((page_of_buffer, section, current, "text"))
                    current = piece
                else:
                    current = candidate
        if current:
            drafts.append((page_of_buffer, section, current, "text"))
        paragraphs = []

    for block in blocks:
        if isinstance(block, _TableBlock):
            flush_chunk()
            for content in _table_chunks(block.rows, max_chars):
                drafts.append((block.page, section, content, "table"))
            continue
        if block.page != page_of_buffer:
            flush_chunk()
            page_of_buffer = block.page
        if _is_heading(block, body_size):
            flush_chunk()
            section = block.text.strip()
            continue
        if buffer:
            previous = buffer[-1]
            gap = block.top - previous.bottom
            if (
                block.bullet
                or gap > 0.8 * max(previous.size, 1.0)
                or abs(block.size - previous.size) >= 1.0
                or block.concealed != previous.concealed
            ):
                flush_paragraph()
        buffer.append(block)
    flush_chunk()
    return [
        ChunkDraft(page_number=page, section=sec, chunk_index=index, content=content, kind=kind)
        for index, (page, sec, content, kind) in enumerate(drafts)
    ]


def extract_pdf(
    path: Path, *, max_chars: int = DEFAULT_MAX_CHARS, max_pages: int = DEFAULT_MAX_PAGES
) -> ExtractionResult:
    if not path.is_file():
        return ExtractionResult(page_count=0, error=f"file not found: {path.name}")
    if path.stat().st_size == 0:
        return ExtractionResult(page_count=0, error="empty file (0 bytes)")
    warnings: list[str] = []
    blocks: list[_Line | _TableBlock] = []
    try:
        with pdfplumber.open(path) as pdf:
            page_count = len(pdf.pages)
            if page_count > max_pages:
                return ExtractionResult(
                    page_count=page_count, error=f"too many pages: {page_count} (limit {max_pages})"
                )
            for number, page in enumerate(pdf.pages, start=1):
                blocks.extend(_extract_page(page, number, warnings))
    except Exception as exc:  # pdfminer raises a zoo of exception types on corrupt input
        return ExtractionResult(page_count=0, error=f"unreadable PDF ({type(exc).__name__}): {exc}"[:500])
    if page_count == 0:
        return ExtractionResult(page_count=0, error="PDF has no pages")
    chunks = build_chunks(blocks, max_chars=max_chars)
    if not chunks:
        return ExtractionResult(
            page_count=page_count, warnings=warnings, error="no extractable text in any page"
        )
    return ExtractionResult(page_count=page_count, chunks=chunks, warnings=warnings)
