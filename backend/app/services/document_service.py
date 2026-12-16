"""Generic document extraction: PDF text/tables/layout plus OCR for images.

The parsing primitives come from pdfplumber (``extract_text_lines`` and
``find_tables``) and the existing :class:`OCRService`; this module only
normalizes their output into the shared ``DocumentResult`` contract.
"""

from __future__ import annotations

import hashlib
import html
import logging
import mimetypes
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Iterable, List, Optional, Sequence, Set, Tuple

from PIL import Image

from app.schemas.document import (
    Block,
    DocumentMeta,
    DocumentResult,
    Page,
    Table,
    TableCell,
    TextLine,
)
from app.services.ocr_service import get_ocr_service
from app.services.table_layout_service import (
    LayoutRegion,
    detect_layout,
    recognize_table,
)

logger = logging.getLogger(__name__)

VALID_OUTPUTS = frozenset({"text", "tables", "fields", "layout"})
DEFAULT_OUTPUTS = frozenset({"text", "layout"})
IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png"})
PDF_OCR_DPI = 200
MIN_PDF_TEXT_CHARS = 20
BBOX_PRECISION = 4


class DocumentRequestError(ValueError):
    """The caller supplied an unsupported option or file type."""


class DocumentParseError(RuntimeError):
    """The document is valid enough to upload but could not be parsed."""


@dataclass
class _Line:
    """A text line with coordinates normalized to the page box."""

    text: str
    x0: float
    top: float
    x1: float
    bottom: float
    size: float
    confidence: Optional[float] = None

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.bottom - self.top)

    @property
    def center(self) -> Tuple[float, float]:
        return ((self.x0 + self.x1) / 2, (self.top + self.bottom) / 2)


@dataclass
class _ParsedDocument:
    pages: List[Page]
    tables: List[Table]
    engine: str
    warnings: List[str]


def normalize_outputs(raw: Iterable[str] | str | None) -> Set[str]:
    """Return the requested output projections, defaulting to text + layout."""
    if raw is None:
        return set(DEFAULT_OUTPUTS)
    values = raw.split(",") if isinstance(raw, str) else raw
    outputs = {str(value).strip().lower() for value in values if str(value).strip()}
    if not outputs:
        return set(DEFAULT_OUTPUTS)
    invalid = outputs - VALID_OUTPUTS
    if invalid:
        supported = ", ".join(sorted(VALID_OUTPUTS))
        raise DocumentRequestError(
            f"不支持的输出类型: {', '.join(sorted(invalid))}；可选: {supported}"
        )
    return outputs


def extract_document(
    content: bytes,
    filename: str,
    extension: str,
    outputs: Iterable[str] | str | None = None,
    ocr_model: str | None = None,
) -> DocumentResult:
    """Parse one PDF/JPG/JPEG/PNG into the shared document contract."""
    if not content:
        raise DocumentRequestError("文件内容为空")

    started = time.perf_counter()
    selected = normalize_outputs(outputs)
    ext = extension.strip().lower().lstrip(".")

    try:
        if ext == "pdf":
            parsed = _extract_pdf(content, selected, ocr_model)
        elif ext in IMAGE_EXTENSIONS:
            parsed = _extract_image(content, selected, ocr_model)
        else:
            raise DocumentRequestError(f"不支持的文件类型: {ext or 'unknown'}")
    except (DocumentRequestError, DocumentParseError):
        raise
    except Exception as exc:  # pdfplumber/Pillow errors are input problems, not 500s
        logger.exception("document parsing failed filename=%s ext=%s", filename, ext)
        raise DocumentParseError("文档解析失败，请确认文件未加密且格式正确") from exc

    pages = parsed.pages
    tables = parsed.tables
    engine = parsed.engine
    warnings = list(parsed.warnings)

    if "fields" in selected:
        fields: Optional[dict] = {}
        warnings.append("字段抽取需要大模型，当前版本暂未启用")
    else:
        fields = None

    if "tables" in selected and not tables:
        warnings.append("未识别到表格结构")

    text = _render_text(pages, tables) if "text" in selected else None
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    return DocumentResult(
        document_id=hashlib.sha256(content).hexdigest(),
        text=text,
        tables=tables if "tables" in selected else None,
        fields=fields,
        pages=pages,
        meta=DocumentMeta(
            filename=filename,
            content_type=_content_type(filename, ext),
            size_bytes=len(content),
            page_count=len(pages),
            engine=engine,
            elapsed_ms=elapsed_ms,
            outputs=sorted(selected),
            warnings=_dedupe(warnings),
        ),
    )


def _extract_pdf(content: bytes, outputs: Set[str], ocr_model: str | None = None) -> _ParsedDocument:
    import pdfplumber

    pages: List[Page] = []
    tables: List[Table] = []
    warnings: List[str] = []
    used_ocr = False
    used_layout = False
    used_table = False
    use_layout = "layout" in outputs or "tables" in outputs
    use_tables = "tables" in outputs or "layout" in outputs

    with pdfplumber.open(BytesIO(content)) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            width = float(page.width or 0)
            height = float(page.height or 0)
            if width <= 0 or height <= 0:
                warnings.append(f"第 {page_number} 页尺寸无效，已跳过")
                continue

            text_lines = _pdf_text_lines(page, width, height)
            text_chars = sum(len(line.text) for line in text_lines)

            if text_chars < MIN_PDF_TEXT_CHARS:
                ocr_lines, page_image, ocr_text = _ocr_pdf_page(content, page_number, ocr_model)
                if (ocr_lines or ocr_text) and page_image is not None:
                    used_ocr = True
                    text_lines = ocr_lines
                    warnings.append(f"第 {page_number} 页无可用文字层，已使用 OCR")
                    layout_result = (
                        _layout_ocr_blocks(text_lines, page_image, page_number, use_tables)
                        if use_layout and text_lines
                        else None
                    )
                    if layout_result is not None:
                        blocks, page_tables, page_used_table = layout_result
                        used_layout = True
                        used_table = used_table or page_used_table
                    elif text_lines:
                        page_tables = []
                        blocks = _build_blocks(text_lines, [], [], page_number)
                    else:
                        page_tables = []
                        blocks = [_text_only_block(ocr_text, page_number)]
                        if use_layout:
                            warnings.append(f"第 {page_number} 页 OCR 无坐标，仅返回文本")
                else:
                    page_tables = _pdf_tables(page, page_number, width, height)
                    figure_boxes = _pdf_figures(page, width, height)
                    blocks = _build_blocks(
                        text_lines,
                        page_tables,
                        figure_boxes,
                        page_number,
                    )
                    warnings.append(f"第 {page_number} 页无文字且 OCR 未识别到内容")
            else:
                page_tables = _pdf_tables(page, page_number, width, height)
                figure_boxes = _pdf_figures(page, width, height)
                blocks = _build_blocks(
                    text_lines,
                    page_tables,
                    figure_boxes,
                    page_number,
                )

            tables.extend(page_tables)
            pages.append(
                Page(
                    page=page_number,
                    width=round(width, 2),
                    height=round(height, 2),
                    unit="pt",
                    blocks=blocks,
                )
            )

    engine = "pdfplumber"
    if used_ocr:
        engine += "+ocr"
    if used_layout:
        engine += "+layout"
    if used_table:
        engine += "+table"
    return _ParsedDocument(
        pages=pages,
        tables=tables,
        engine=engine,
        warnings=warnings,
    )


def _extract_image(content: bytes, outputs: Set[str], ocr_model: str | None = None) -> _ParsedDocument:
    try:
        image = Image.open(BytesIO(content))
        image.load()
    except Exception as exc:
        raise DocumentParseError("图片无法打开，请确认格式正确") from exc

    width, height = image.size
    ocr_text, _confidence, items = get_ocr_service().process_image(content, ocr_model)
    lines = [line for line in (_line_from_ocr(item, width, height) for item in items) if line]

    warnings: List[str] = []
    if not lines and not ocr_text.strip():
        warnings.append("OCR 未识别到文字")

    use_layout = "layout" in outputs or "tables" in outputs
    use_tables = "tables" in outputs or "layout" in outputs
    layout_result = (
        _layout_ocr_blocks(lines, image, 1, use_tables) if use_layout and lines else None
    )

    if layout_result is not None:
        blocks, tables, used_table = layout_result
        engine = "ocr+layout" + ("+table" if used_table else "")
    elif lines:
        blocks = _build_blocks(lines, [], [], 1)
        tables = []
        engine = "ocr"
    else:
        # Vision-language OCR returns text without per-line boxes.  Keep the
        # text as one block instead of dropping the whole page.
        blocks = [_text_only_block(ocr_text, 1)]
        tables = []
        engine = "ocr"
        if use_layout and ocr_text.strip():
            warnings.append("OCR 无坐标信息，仅返回文本")

    return _ParsedDocument(
        pages=[
            Page(page=1, width=float(width), height=float(height), unit="px", blocks=blocks)
        ],
        tables=tables,
        engine=engine,
        warnings=warnings,
    )


def _layout_ocr_blocks(
    lines: Sequence[_Line],
    image: Image.Image,
    page_number: int,
    use_tables: bool,
) -> Optional[Tuple[List[Block], List[Table], bool]]:
    """Group OCR lines by detected layout regions; optionally recognize tables."""
    try:
        regions = detect_layout(image)
    except Exception:
        logger.exception("layout detection failed page=%s", page_number)
        return None
    if not regions:
        return None

    width, height = image.size
    used: Set[int] = set()
    blocks: List[Block] = []
    tables: List[Table] = []
    used_table = False

    def collect(region: LayoutRegion) -> List[_Line]:
        selected: List[_Line] = []
        for line in lines:
            if id(line) in used:
                continue
            center_x, center_y = line.center
            if _point_inside_bbox(region.bbox, center_x * width, center_y * height):
                selected.append(line)
        return selected

    # Tables/figures claim their text first; headers/footers are dropped from
    # the body. Text and title regions then consume whatever is left.
    priority = {"table": 0, "figure": 1, "skip": 2, "title": 3, "text": 4}
    for region in sorted(regions, key=lambda item: (priority.get(item.type, 5), -item.area)):
        region_lines = collect(region)
        if region.type in {"figure", "skip"}:
            used.update(id(line) for line in region_lines)

        bbox = _normalise_bbox(*region.bbox, width, height)
        if region.type == "skip":
            continue
        if region.type == "table":
            table_id = None
            if use_tables:
                pixel_lines = [
                    (_line_to_pixel_box(line, width, height), line.text, line.confidence or 0.0)
                    for line in region_lines
                ]
                table = recognize_table(
                    image,
                    region,
                    pixel_lines,
                    f"p{page_number}-t{len(tables) + 1}",
                )
                if table is not None:
                    tables.append(table)
                    table_id = table.id
                    used_table = True
                    used.update(id(line) for line in region_lines)
            else:
                # Layout-only callers still get the table bbox; keep its text
                # out of the surrounding text block to avoid duplication.
                used.update(id(line) for line in region_lines)
            blocks.append(Block(id="", type="table", bbox=bbox, table_id=table_id))
            continue
        if region.type == "figure":
            blocks.append(Block(id="", type="figure", bbox=bbox))
            continue
        if not region_lines:
            continue

        used.update(id(line) for line in region_lines)
        blocks.append(_make_text_block(region_lines, region.type, bbox))

    remaining = [line for line in lines if id(line) not in used]
    for group in _group_lines(remaining):
        blocks.append(_make_text_block(group, "text"))

    blocks.sort(key=lambda block: (block.bbox[1], block.bbox[0]))
    for index, block in enumerate(blocks, start=1):
        block.id = f"p{page_number}-b{index}"
    return blocks, tables, used_table


def _line_to_pixel_box(line: _Line, width: int, height: int) -> List[List[float]]:
    return [
        [line.x0 * width, line.top * height],
        [line.x1 * width, line.top * height],
        [line.x1 * width, line.bottom * height],
        [line.x0 * width, line.bottom * height],
    ]


def _point_inside_bbox(bbox: Sequence[float], x: float, y: float) -> bool:
    return bbox[0] <= x <= bbox[2] and bbox[1] <= y <= bbox[3]


def render_document_page(
    content: bytes,
    extension: str,
    page_number: int = 1,
    dpi: int = 120,
) -> bytes:
    """Render one page to PNG for the frontend bbox overlay."""
    ext = extension.strip().lower().lstrip(".")
    if page_number < 1:
        raise DocumentRequestError("页码必须从 1 开始")

    if ext == "pdf":
        from invoice_core.parsers.pdf_text import render_pdf_pages

        images = render_pdf_pages(
            content,
            dpi=max(72, min(200, dpi)),
            first_page=page_number,
            last_page=page_number,
        )
        if not images:
            raise DocumentRequestError(f"页码超出范围: {page_number}")
        image = images[0]
    elif ext in IMAGE_EXTENSIONS:
        if page_number != 1:
            raise DocumentRequestError("图片只有第 1 页")
        try:
            image = Image.open(BytesIO(content))
            image.load()
            image = image.convert("RGB")
        except Exception as exc:
            raise DocumentParseError("图片无法打开，请确认格式正确") from exc
    else:
        raise DocumentRequestError(f"不支持的文件类型: {ext or 'unknown'}")

    if image.width > 1600:
        ratio = 1600 / image.width
        image = image.resize(
            (1600, max(1, int(image.height * ratio))),
            Image.Resampling.LANCZOS,
        )

    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def _pdf_text_lines(page, width: float, height: float) -> List[_Line]:
    """Read text lines through pdfplumber; coordinates are normalized in-place."""
    try:
        raw_lines = page.extract_text_lines(return_chars=True) or []
    except Exception as exc:
        logger.debug("pdfplumber extract_text_lines failed: %s", exc)
        return []

    lines: List[_Line] = []
    for item in raw_lines:
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            x0 = float(item["x0"])
            top = float(item["top"])
            x1 = float(item["x1"])
            bottom = float(item["bottom"])
        except (KeyError, TypeError, ValueError):
            continue

        chars = item.get("chars") or []
        if chars:
            upright = sum(1 for char in chars if isinstance(char, dict) and char.get("upright"))
            if upright / len(chars) < 0.8:
                # Rotated page headers/watermarks read as vertical noise.
                continue
        sizes = [
            float(char["size"])
            for char in chars
            if isinstance(char, dict) and char.get("size") is not None
        ]
        size = _median(sizes) if sizes else max(bottom - top, 1.0)
        bbox = _normalise_bbox(x0, top, x1, bottom, width, height)
        lines.append(
            _Line(
                text=text,
                x0=bbox[0],
                top=bbox[1],
                x1=bbox[2],
                bottom=bbox[3],
                size=round(size / height, 6) if height else 0.0,
            )
        )
    return lines


def _ocr_pdf_page(
    pdf_content: bytes,
    page_number: int,
    ocr_model: str | None = None,
) -> Tuple[List[_Line], Optional[Image.Image], str]:
    from invoice_core.parsers.pdf_text import render_pdf_pages

    images = render_pdf_pages(
        pdf_content,
        dpi=PDF_OCR_DPI,
        first_page=page_number,
        last_page=page_number,
    )
    if not images:
        return [], None, ""

    image = images[0]
    width, height = image.size
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    text, _confidence, items = get_ocr_service().process_image(buffer.getvalue(), ocr_model)
    lines = [line for line in (_line_from_ocr(item, width, height) for item in items) if line]
    return lines, image, text


def _text_only_block(text: str, page_number: int) -> Block:
    """Whole-page text block for OCR backends that return no line boxes."""
    return Block(
        id=f"p{page_number}-b1",
        type="text",
        bbox=[0.0, 0.0, 1.0, 1.0],
        text=text.strip(),
        lines=[],
    )


def _line_from_ocr(item: dict, width: int, height: int) -> Optional[_Line]:
    text = str(item.get("text") or "").strip()
    if not text or width <= 0 or height <= 0:
        return None

    points = []
    for point in item.get("bbox") or []:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            try:
                points.append((float(point[0]), float(point[1])))
            except (TypeError, ValueError):
                continue

    if points:
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        x0, x1, top, bottom = min(xs), max(xs), min(ys), max(ys)
    else:
        try:
            x0 = float(item["min_x"])
            x1 = float(item["max_x"])
            top = float(item["min_y"])
            bottom = float(item["max_y"])
        except (KeyError, TypeError, ValueError):
            return None

    bbox = _normalise_bbox(x0, top, x1, bottom, width, height)
    confidence = item.get("confidence")
    if confidence is not None:
        confidence = float(confidence)
        if confidence > 1.0:
            confidence /= 100.0
        confidence = max(0.0, min(1.0, confidence))
    return _Line(
        text=text,
        x0=bbox[0],
        top=bbox[1],
        x1=bbox[2],
        bottom=bbox[3],
        size=round(bbox[3] - bbox[1], 6),
        confidence=round(confidence, 4) if confidence is not None else None,
    )


def _pdf_tables(page, page_number: int, width: float, height: float) -> List[Table]:
    try:
        raw_tables = page.find_tables() or []
    except Exception as exc:
        logger.debug("pdfplumber find_tables failed on page %s: %s", page_number, exc)
        return []

    tables: List[Table] = []
    for index, raw_table in enumerate(raw_tables, start=1):
        try:
            rows = raw_table.extract() or []
            raw_rows = raw_table.rows or []
        except Exception as exc:
            logger.debug("pdfplumber table extract failed on page %s: %s", page_number, exc)
            continue
        if not rows:
            continue

        max_cols = max((len(row.cells) for row in raw_rows), default=0)
        if len(raw_rows) < 2 or max_cols < 2:
            continue

        cells: List[TableCell] = []
        for row_index, raw_row in enumerate(raw_rows):
            for col_index, cell_box in enumerate(raw_row.cells):
                if cell_box is None:
                    continue
                try:
                    x0, top, x1, bottom = (float(value) for value in cell_box)
                except (TypeError, ValueError):
                    continue
                cell_text = ""
                if row_index < len(rows) and col_index < len(rows[row_index]):
                    cell_text = str(rows[row_index][col_index] or "").strip()
                cells.append(
                    TableCell(
                        row=row_index,
                        col=col_index,
                        bbox=_normalise_bbox(x0, top, x1, bottom, width, height),
                        text=cell_text,
                    )
                )

        if not any(cell.text for cell in cells):
            continue

        try:
            x0, top, x1, bottom = (float(value) for value in raw_table.bbox)
        except (TypeError, ValueError):
            continue

        tables.append(
            Table(
                id=f"p{page_number}-t{index}",
                bbox=_normalise_bbox(x0, top, x1, bottom, width, height),
                n_rows=len(raw_rows),
                n_cols=max_cols,
                cells=cells,
                html=_table_html(rows),
            )
        )
    return tables


def _pdf_figures(page, width: float, height: float) -> List[List[float]]:
    page_area = width * height
    if page_area <= 0:
        return []

    figures: List[List[float]] = []
    for image in getattr(page, "images", []) or []:
        try:
            x0 = float(image["x0"])
            top = float(image["top"])
            x1 = float(image["x1"])
            bottom = float(image["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if x1 - x0 < 20 or bottom - top < 20:
            continue
        if (x1 - x0) * (bottom - top) < page_area * 0.005:
            continue
        figures.append(_normalise_bbox(x0, top, x1, bottom, width, height))
    return figures


def _build_blocks(
    lines: Sequence[_Line],
    tables: Sequence[Table],
    figure_boxes: Sequence[List[float]],
    page_number: int,
) -> List[Block]:
    table_boxes = [table.bbox for table in tables if table.bbox]
    excluded = [*table_boxes, *figure_boxes]

    kept = [
        line
        for line in lines
        if not _point_inside_any(excluded, line.center[0], line.center[1])
    ]

    sizes = sorted(line.size for line in kept if line.size > 0)
    median_size = _median(sizes) if sizes else 0.0
    title_ids = {
        id(line)
        for line in kept
        if median_size > 0 and line.size >= median_size * 1.15 and line.top < 0.3
    }

    blocks: List[Block] = []
    title_lines = [line for line in kept if id(line) in title_ids]
    body_lines = [line for line in kept if id(line) not in title_ids]

    for group_type, group_lines in (
        ("title", title_lines),
        ("text", body_lines),
    ):
        for group in _group_lines(group_lines):
            blocks.append(_make_text_block(group, group_type))

    for table in tables:
        if not table.bbox:
            continue
        blocks.append(Block(id="", type="table", bbox=table.bbox, table_id=table.id))

    for bbox in figure_boxes:
        blocks.append(Block(id="", type="figure", bbox=bbox))

    blocks.sort(key=lambda block: (block.bbox[1], block.bbox[0]))
    for index, block in enumerate(blocks, start=1):
        block.id = f"p{page_number}-b{index}"
    return blocks


def _make_text_block(
    group: Sequence[_Line],
    block_type: str,
    bbox: Optional[List[float]] = None,
) -> Block:
    return Block(
        id="",
        type=block_type,
        bbox=bbox or _group_bbox(group),
        text="\n".join(line.text for line in group),
        lines=[
            TextLine(
                text=line.text,
                bbox=[line.x0, line.top, line.x1, line.bottom],
                confidence=line.confidence,
            )
            for line in group
        ],
    )


def _group_lines(lines: Sequence[_Line]) -> List[List[_Line]]:
    groups: List[List[_Line]] = []
    for line in sorted(lines, key=lambda item: (item.top, item.x0)):
        if not groups:
            groups.append([line])
            continue

        previous = groups[-1][-1]
        vertical_gap = line.top - previous.bottom
        horizontal_overlap = min(previous.x1, line.x1) - max(previous.x0, line.x0)
        same_column = (
            horizontal_overlap >= max(0.01, 0.3 * min(previous.width, line.width))
            or abs(line.x0 - previous.x0) <= 0.06
        )
        if vertical_gap <= max(0.008, 0.9 * previous.height) and same_column:
            groups[-1].append(line)
        else:
            groups.append([line])
    return groups


def _group_bbox(group: Sequence[_Line]) -> List[float]:
    return [
        round(min(line.x0 for line in group), BBOX_PRECISION),
        round(min(line.top for line in group), BBOX_PRECISION),
        round(max(line.x1 for line in group), BBOX_PRECISION),
        round(max(line.bottom for line in group), BBOX_PRECISION),
    ]


def _render_text(pages: Sequence[Page], tables: Sequence[Table]) -> str:
    tables_by_id = {table.id: table for table in tables}
    parts: List[str] = []
    for page in pages:
        for block in page.blocks:
            if block.type in {"title", "text"} and block.text:
                parts.append(block.text)
            elif block.type == "table" and block.table_id in tables_by_id:
                table_text = _table_text(tables_by_id[block.table_id])
                if table_text:
                    parts.append(table_text)
    return "\n".join(parts)


def _table_text(table: Table) -> str:
    rows: dict[int, List[TableCell]] = {}
    for cell in table.cells:
        rows.setdefault(cell.row, []).append(cell)
    lines = []
    for row_index in sorted(rows):
        cells = sorted(rows[row_index], key=lambda cell: cell.col)
        lines.append("\t".join(cell.text for cell in cells))
    return "\n".join(lines)


def _table_html(rows: Sequence[Sequence[object]]) -> str:
    parts = ["<table>"]
    for row in rows:
        parts.append("<tr>")
        for value in row:
            cell = "" if value is None else html.escape(str(value))
            parts.append(f"<td>{cell}</td>")
        parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def _normalise_bbox(
    x0: float,
    top: float,
    x1: float,
    bottom: float,
    width: float,
    height: float,
) -> List[float]:
    if width <= 0 or height <= 0:
        return [0.0, 0.0, 0.0, 0.0]
    return [
        round(_clamp(x0 / width), BBOX_PRECISION),
        round(_clamp(top / height), BBOX_PRECISION),
        round(_clamp(x1 / width), BBOX_PRECISION),
        round(_clamp(bottom / height), BBOX_PRECISION),
    ]


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _point_inside_any(boxes: Sequence[Sequence[float]], x: float, y: float) -> bool:
    return any(box[0] <= x <= box[2] and box[1] <= y <= box[3] for box in boxes)


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _content_type(filename: str, extension: str) -> str:
    guessed, _encoding = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    if extension == "pdf":
        return "application/pdf"
    if extension in {"jpg", "jpeg"}:
        return "image/jpeg"
    if extension == "png":
        return "image/png"
    return "application/octet-stream"


def _dedupe(items: Sequence[str]) -> List[str]:
    result: List[str] = []
    for item in items:
        if item and item not in result:
            result.append(item)
    return result


__all__ = [
    "DocumentParseError",
    "DocumentRequestError",
    "VALID_OUTPUTS",
    "extract_document",
    "normalize_outputs",
    "render_document_page",
]
