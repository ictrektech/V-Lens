"""ONNX layout detection and table structure recognition.

Wraps RapidLayout (PP-DocLayout/CDLA) and RapidTable (SLANet-plus). Both models
are bundled in the wheels and run on CPU through onnxruntime, so the backend
does not need torch or PaddleX for scanned tables.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

from app.schemas.document import Table, TableCell

logger = logging.getLogger(__name__)

LAYOUT_MODEL = "pp_layout_cdla"
TABLE_MODEL = "slanet-plus"

# Keep the shared contract small: title/text/table/figure. Captions and
# references stay text; page headers/footers are dropped from the body.
LABEL_TO_BLOCK_TYPE = {
    "title": "title",
    "text": "text",
    "table": "table",
    "figure": "figure",
    "figure_caption": "text",
    "table_caption": "text",
    "reference": "text",
    "equation": "text",
    "header": "skip",
    "footer": "skip",
}

_layout_engine = None
_table_engine = None
_engine_lock = threading.Lock()


@dataclass(frozen=True)
class LayoutRegion:
    """A detected layout region in page pixels."""

    type: str
    bbox: Tuple[float, float, float, float]
    score: float

    @property
    def area(self) -> float:
        return max(0.0, self.bbox[2] - self.bbox[0]) * max(0.0, self.bbox[3] - self.bbox[1])


def get_layout_engine():
    """Lazily create the shared RapidLayout engine."""
    global _layout_engine
    if _layout_engine is None:
        with _engine_lock:
            if _layout_engine is None:
                from rapid_layout import RapidLayout

                _layout_engine = RapidLayout(model_type=LAYOUT_MODEL)
    return _layout_engine


def get_table_engine():
    """Lazily create the shared RapidTable engine."""
    global _table_engine
    if _table_engine is None:
        with _engine_lock:
            if _table_engine is None:
                from rapid_table import RapidTable

                _table_engine = RapidTable(model_type=TABLE_MODEL)
    return _table_engine


def detect_layout(image: Image.Image) -> List[LayoutRegion]:
    """Return layout regions in page pixels, top-to-bottom."""
    engine = get_layout_engine()
    boxes, scores, labels, _elapsed = engine(np.array(image.convert("RGB")))
    if boxes is None or labels is None:
        return []

    width, height = image.size
    regions: List[LayoutRegion] = []
    for box, score, label in zip(boxes, scores if scores is not None else [], labels):
        block_type = LABEL_TO_BLOCK_TYPE.get(str(label))
        if not block_type:
            continue
        try:
            x0, y0, x1, y1 = (float(value) for value in box[:4])
        except (TypeError, ValueError):
            continue
        x0 = max(0.0, min(width, x0))
        x1 = max(0.0, min(width, x1))
        y0 = max(0.0, min(height, y0))
        y1 = max(0.0, min(height, y1))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        regions.append(
            LayoutRegion(
                type=block_type,
                bbox=(x0, y0, x1, y1),
                score=float(score),
            )
        )

    regions.sort(key=lambda region: (region.bbox[1], region.bbox[0]))
    return regions


def recognize_table(
    image: Image.Image,
    region: LayoutRegion,
    ocr_lines: Sequence[Tuple[Sequence[Sequence[float]], str, float]],
    table_id: str,
) -> Optional[Table]:
    """Recognize one table region and return its cells in page coordinates.

    ``ocr_lines`` must contain four-point boxes in page pixels, as returned by
    the OCR backend. They are translated into the cropped table image before
    being handed to RapidTable.
    """
    width, height = image.size
    x0, y0, x1, y1 = region.bbox
    left, top = int(max(0, x0)), int(max(0, y0))
    right, bottom = int(min(width, x1)), int(min(height, y1))
    if right - left < 8 or bottom - top < 8:
        return None

    local_ocr: List[Tuple[List[List[float]], str, float]] = []
    for box, text, score in ocr_lines:
        points = [
            (float(point[0]), float(point[1]))
            for point in box
            if isinstance(point, (list, tuple)) and len(point) >= 2
        ]
        if not points:
            continue
        center_x = sum(point[0] for point in points) / len(points)
        center_y = sum(point[1] for point in points) / len(points)
        if not (x0 <= center_x <= x1 and y0 <= center_y <= y1):
            continue
        local_ocr.append(
            (
                [[point[0] - left, point[1] - top] for point in points],
                text,
                score,
            )
        )

    if not local_ocr:
        return None

    try:
        engine = get_table_engine()
        raw_html, cell_boxes, logic_points, _elapsed = engine(
            np.array(image.crop((left, top, right, bottom)).convert("RGB")),
            ocr_result=local_ocr,
            return_logic_points=True,
        )
    except Exception:
        logger.exception("table recognition failed region=%s", region.bbox)
        return None

    if cell_boxes is None or logic_points is None or len(cell_boxes) == 0:
        return None

    texts = _parse_html_cells(raw_html)
    cells: List[TableCell] = []
    for index, (box, logic) in enumerate(zip(cell_boxes, logic_points)):
        coordinates = [float(value) for value in np.asarray(box).reshape(-1)]
        if len(coordinates) < 8:
            continue
        xs = coordinates[0::2]
        ys = coordinates[1::2]
        cell_left = max(0.0, min(width, min(xs) + left))
        cell_right = max(0.0, min(width, max(xs) + left))
        cell_top = max(0.0, min(height, min(ys) + top))
        cell_bottom = max(0.0, min(height, max(ys) + top))
        if cell_right - cell_left < 1 or cell_bottom - cell_top < 1:
            continue

        try:
            row_start, row_end, col_start, col_end = (int(value) for value in logic[:4])
        except (TypeError, ValueError):
            continue

        cells.append(
            TableCell(
                row=row_start,
                col=col_start,
                rowspan=max(1, row_end - row_start + 1),
                colspan=max(1, col_end - col_start + 1),
                bbox=_normalise_box(cell_left, cell_top, cell_right, cell_bottom, width, height),
                text=texts[index] if index < len(texts) else "",
            )
        )

    if not cells:
        return None

    n_rows = max(cell.row + cell.rowspan for cell in cells)
    n_cols = max(cell.col + cell.colspan for cell in cells)
    return Table(
        id=table_id,
        bbox=_normalise_box(*region.bbox, width, height),
        n_rows=n_rows,
        n_cols=n_cols,
        cells=cells,
        html=_table_only(raw_html),
    )


class _TableCellParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cells: List[str] = []
        self._buffer: Optional[List[str]] = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "td":
            self._buffer = []
        elif tag == "br" and self._buffer is not None:
            self._buffer.append("\n")

    def handle_data(self, data: str) -> None:
        if self._buffer is not None:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._buffer is not None:
            self.cells.append("".join(self._buffer).strip())
            self._buffer = None


def _parse_html_cells(raw_html: str) -> List[str]:
    parser = _TableCellParser()
    parser.feed(raw_html)
    return parser.cells


def _table_only(raw_html: str) -> str:
    start = raw_html.find("<table")
    end = raw_html.rfind("</table>")
    if start == -1 or end == -1:
        return raw_html
    return raw_html[start : end + len("</table>")]


def _normalise_box(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    width: int,
    height: int,
) -> List[float]:
    if width <= 0 or height <= 0:
        return [0.0, 0.0, 0.0, 0.0]
    return [
        round(max(0.0, min(1.0, x0 / width)), 4),
        round(max(0.0, min(1.0, y0 / height)), 4),
        round(max(0.0, min(1.0, x1 / width)), 4),
        round(max(0.0, min(1.0, y1 / height)), 4),
    ]


__all__ = [
    "LABEL_TO_BLOCK_TYPE",
    "LAYOUT_MODEL",
    "TABLE_MODEL",
    "LayoutRegion",
    "detect_layout",
    "get_layout_engine",
    "get_table_engine",
    "recognize_table",
]
