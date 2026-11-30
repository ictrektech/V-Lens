"""Tests for the RapidLayout/RapidTable adapter."""

from __future__ import annotations

import numpy as np
from PIL import Image

import app.services.table_layout_service as table_layout_service
from app.services.table_layout_service import (
    LayoutRegion,
    detect_layout,
    recognize_table,
)


class _FakeLayoutEngine:
    def __call__(self, image):
        return (
            np.array(
                [
                    [0, 0, 50, 10],
                    [10, 20, 100, 80],
                    [100, 50, 150, 90],
                ],
                dtype=float,
            ),
            np.array([0.9, 0.8, 0.7]),
            ["header", "text", "table"],
            0.01,
        )


class _FakeTableEngine:
    def __call__(self, image, ocr_result=None, return_logic_points=False):
        raw_html = (
            "<html><body><table>"
            '<tr><td rowspan="2">A</td><td>B</td></tr>'
            "<tr><td>C</td></tr>"
            "</table></body></html>"
        )
        boxes = np.array(
            [
                [5, 5, 50, 5, 50, 40, 5, 40],
                [55, 5, 95, 5, 95, 20, 55, 20],
                [55, 25, 95, 25, 95, 40, 55, 40],
            ],
            dtype=float,
        )
        logic = [[0, 1, 0, 0], [0, 0, 1, 1], [1, 1, 1, 1]]
        return raw_html, boxes, logic, 0.01


def test_detect_layout_maps_labels_and_drops_header(monkeypatch):
    monkeypatch.setattr(table_layout_service, "get_layout_engine", lambda: _FakeLayoutEngine())

    regions = detect_layout(Image.new("RGB", (200, 100), "white"))

    assert [region.type for region in regions] == ["skip", "text", "table"]
    assert regions[1].bbox == (10.0, 20.0, 100.0, 80.0)
    assert regions[1].score == 0.8


def test_recognize_table_parses_cells_spans_and_normalized_boxes(monkeypatch):
    monkeypatch.setattr(table_layout_service, "get_table_engine", lambda: _FakeTableEngine())

    image = Image.new("RGB", (100, 100), "white")
    region = LayoutRegion(type="table", bbox=(0, 0, 100, 100), score=0.9)
    ocr_lines = [
        ([[5, 5], [50, 5], [50, 40], [5, 40]], "A", 0.9),
        ([[55, 5], [95, 5], [95, 20], [55, 20]], "B", 0.9),
        ([[55, 25], [95, 25], [95, 40], [55, 40]], "C", 0.9),
    ]

    table = recognize_table(image, region, ocr_lines, "p1-t1")

    assert table is not None
    assert table.n_rows == 2
    assert table.n_cols == 2
    assert table.bbox == [0.0, 0.0, 1.0, 1.0]
    assert table.html is not None and table.html.startswith("<table>")
    assert "<html>" not in table.html

    cells = {(cell.row, cell.col): cell for cell in table.cells}
    assert cells[(0, 0)].text == "A"
    assert cells[(0, 0)].rowspan == 2
    assert cells[(0, 0)].bbox == [0.05, 0.05, 0.5, 0.4]
    assert cells[(0, 1)].text == "B"
    assert cells[(1, 1)].text == "C"
    assert cells[(1, 1)].colspan == 1


def test_recognize_table_without_ocr_lines_returns_none():
    image = Image.new("RGB", (100, 100), "white")
    region = LayoutRegion(type="table", bbox=(0, 0, 100, 100), score=0.9)

    assert recognize_table(image, region, [], "p1-t1") is None
