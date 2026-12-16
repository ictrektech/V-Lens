"""Tests for the generic document extraction service."""

from __future__ import annotations

from io import BytesIO

import pytest
from PIL import Image

import app.services.document_service as document_service
from app.schemas.document import Table, TableCell
from app.services.document_service import (
    DocumentRequestError,
    extract_document,
    normalize_outputs,
)
from app.services.table_layout_service import LayoutRegion
from _pdf_factory import make_blank_pdf, make_rotated_pdf, make_table_pdf


class _FakeOCR:
    def __init__(self, items):
        self.items = items
        self.calls = 0

    def process_image(self, image_data: bytes, ocr_model: str | None = None):
        self.calls += 1
        text = "\n".join(item["text"] for item in self.items)
        return text, 0.9, self.items


def _image_bytes(width: int = 200, height: int = 100) -> bytes:
    image = Image.new("RGB", (width, height), "white")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_extracts_pdf_text_tables_and_title():
    result = extract_document(
        make_table_pdf(),
        "report.pdf",
        "pdf",
        {"text", "tables", "layout"},
    )

    assert len(result.pages) == 1
    page = result.pages[0]
    assert page.unit == "pt"
    assert page.width == pytest.approx(612.0)
    assert page.height == pytest.approx(792.0)
    assert result.meta.engine == "pdfplumber"

    assert result.text is not None
    assert "Annual Report 2026" in result.text
    assert "This is a simple document." in result.text
    assert "Monitor\t10\t1200.00" in result.text

    assert any(block.type == "title" and block.text == "Annual Report 2026" for block in page.blocks)
    assert any(block.type == "text" and "simple document" in block.text for block in page.blocks)

    assert result.tables is not None
    assert len(result.tables) == 1
    table = result.tables[0]
    assert table.n_rows == 3
    assert table.n_cols == 3
    assert table.bbox == pytest.approx([72 / 612, 152 / 792, 372 / 612, 242 / 792], abs=1e-3)
    assert "<td>Item</td>" in (table.html or "")

    cells = {(cell.row, cell.col): cell for cell in table.cells}
    assert cells[(0, 0)].text == "Item"
    assert cells[(1, 0)].text == "Monitor"
    assert cells[(2, 2)].text == "150.00"
    assert cells[(2, 2)].bbox == pytest.approx(
        [272 / 612, 212 / 792, 372 / 612, 242 / 792],
        abs=1e-3,
    )

    table_blocks = [block for block in page.blocks if block.type == "table"]
    assert len(table_blocks) == 1
    assert table_blocks[0].table_id == table.id


def test_scanned_pdf_falls_back_to_ocr(monkeypatch):
    fake_ocr = _FakeOCR(
        [
            {
                "text": "Scanned Title",
                "confidence": 0.98,
                "bbox": [[100, 100], [500, 100], [500, 160], [100, 160]],
            },
            {
                "text": "Scanned body",
                "confidence": 0.9,
                "bbox": [[100, 200], [500, 200], [500, 240], [100, 240]],
            },
        ]
    )
    monkeypatch.setattr(document_service, "get_ocr_service", lambda: fake_ocr)

    result = extract_document(make_blank_pdf(), "scan.pdf", "pdf", {"text", "layout"})

    assert fake_ocr.calls == 1
    assert result.meta.engine == "pdfplumber+ocr"
    assert result.meta.warnings
    assert "OCR" in result.meta.warnings[0]
    assert result.text == "Scanned Title\nScanned body"
    assert result.pages[0].blocks[0].type == "title"


def test_image_ocr_normalizes_boxes(monkeypatch):
    fake_ocr = _FakeOCR(
        [
            {
                "text": "Hello",
                "confidence": 0.95,
                "bbox": [[10, 10], [60, 10], [60, 30], [10, 30]],
            }
        ]
    )
    monkeypatch.setattr(document_service, "get_ocr_service", lambda: fake_ocr)

    result = extract_document(_image_bytes(200, 100), "photo.png", "png", {"text", "layout"})

    assert result.meta.engine == "ocr"
    assert result.pages[0].unit == "px"
    assert result.pages[0].width == pytest.approx(200.0)
    assert result.text == "Hello"
    line = result.pages[0].blocks[0].lines[0]
    assert line.bbox == pytest.approx([0.05, 0.1, 0.3, 0.3], abs=1e-4)
    assert line.confidence == pytest.approx(0.95)


def test_image_layout_groups_ocr_lines_and_recognizes_tables(monkeypatch):
    fake_ocr = _FakeOCR(
        [
            {
                "text": "HEADER",
                "confidence": 0.99,
                "bbox": [[10, 2], [190, 2], [190, 8], [10, 8]],
            },
            {
                "text": "Title",
                "confidence": 0.98,
                "bbox": [[20, 15], [180, 15], [180, 30], [20, 30]],
            },
            {
                "text": "Body",
                "confidence": 0.95,
                "bbox": [[20, 55], [180, 55], [180, 70], [20, 70]],
            },
            {
                "text": "Cell",
                "confidence": 0.93,
                "bbox": [[20, 140], [180, 140], [180, 160], [20, 160]],
            },
        ]
    )
    monkeypatch.setattr(document_service, "get_ocr_service", lambda: fake_ocr)
    monkeypatch.setattr(
        document_service,
        "detect_layout",
        lambda image: [
            LayoutRegion(type="skip", bbox=(0, 0, 200, 10), score=0.9),
            LayoutRegion(type="title", bbox=(10, 10, 190, 40), score=0.9),
            LayoutRegion(type="text", bbox=(10, 50, 190, 90), score=0.8),
            LayoutRegion(type="table", bbox=(10, 120, 190, 190), score=0.9),
            LayoutRegion(type="figure", bbox=(10, 220, 90, 280), score=0.8),
        ],
    )
    fake_table = Table(
        id="p1-t1",
        bbox=[0.05, 0.4, 0.95, 0.63],
        n_rows=1,
        n_cols=1,
        cells=[TableCell(row=0, col=0, bbox=[0.1, 0.45, 0.9, 0.55], text="Cell")],
        html="<table><tr><td>Cell</td></tr></table>",
    )
    monkeypatch.setattr(document_service, "recognize_table", lambda *args, **kwargs: fake_table)

    result = extract_document(
        _image_bytes(200, 300),
        "scan.png",
        "png",
        {"text", "tables", "layout"},
    )

    assert result.meta.engine == "ocr+layout+table"
    assert result.text is not None
    assert "HEADER" not in result.text
    assert "Title\nBody" in result.text
    assert "Cell" in result.text
    assert result.tables == [fake_table]

    page = result.pages[0]
    assert [block.type for block in page.blocks] == ["title", "text", "table", "figure"]
    table_block = next(block for block in page.blocks if block.type == "table")
    assert table_block.table_id == "p1-t1"

    layout_only = extract_document(
        _image_bytes(200, 300),
        "scan.png",
        "png",
        {"text", "layout"},
    )
    assert layout_only.tables is None
    assert layout_only.text is not None and "Cell" in layout_only.text


def test_output_projection_keeps_raw_parse_available():
    pdf = make_table_pdf()

    text_only = extract_document(pdf, "report.pdf", "pdf", {"text"})
    assert text_only.text is not None
    assert text_only.tables is None
    assert text_only.fields is None
    assert text_only.pages  # layout is always the source of truth

    tables_only = extract_document(pdf, "report.pdf", "pdf", {"tables"})
    assert tables_only.text is None
    assert tables_only.tables is not None

    fields_only = extract_document(pdf, "report.pdf", "pdf", {"fields"})
    assert fields_only.fields == {}
    assert fields_only.text is None
    assert any("字段抽取" in warning for warning in fields_only.meta.warnings)


def test_rotated_page_header_is_ignored():
    result = extract_document(make_rotated_pdf(), "rotated.pdf", "pdf", {"text"})
    assert result.text == "Normal line with enough text for the text layer."
    assert "ROTATED" not in result.text


def test_invalid_outputs_and_empty_content_are_request_errors():
    with pytest.raises(DocumentRequestError):
        normalize_outputs("text,nope")
    with pytest.raises(DocumentRequestError):
        extract_document(b"", "empty.pdf", "pdf", {"text"})


class _TextOnlyOCR:
    def process_image(self, image_data: bytes, ocr_model: str | None = None):
        return "OCR 全文\n第二行", None, []


def test_image_ocr_without_boxes_keeps_text(monkeypatch):
    monkeypatch.setattr(document_service, "get_ocr_service", lambda: _TextOnlyOCR())
    result = extract_document(_image_bytes(200, 100), "photo.png", "png", {"text"})
    assert result.text == "OCR 全文\n第二行"
    assert result.pages[0].blocks[0].type == "text"
    assert result.pages[0].blocks[0].text == "OCR 全文\n第二行"


def test_scanned_pdf_ocr_without_boxes_keeps_text(monkeypatch):
    monkeypatch.setattr(document_service, "get_ocr_service", lambda: _TextOnlyOCR())
    result = extract_document(make_blank_pdf(), "scan.pdf", "pdf", {"text"})
    assert result.meta.engine == "pdfplumber+ocr"
    assert "OCR 全文" in (result.text or "")
