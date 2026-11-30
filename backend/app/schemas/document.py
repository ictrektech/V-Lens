"""Schemas for the generic document extraction API.

Bounding boxes are normalized to ``[0, 1]`` with the origin at the top-left
corner. ``Page.width`` / ``Page.height`` keep the source unit (PDF points or
image pixels) so callers can still render an overlay at full resolution.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class TextLine(BaseModel):
    text: str
    bbox: List[float] = Field(description="[x0, y0, x1, y1], normalized to 0..1")
    confidence: Optional[float] = None


class TableCell(BaseModel):
    row: int
    col: int
    rowspan: int = 1
    colspan: int = 1
    bbox: Optional[List[float]] = None
    text: str = ""


class Table(BaseModel):
    id: str
    bbox: Optional[List[float]] = None
    n_rows: int = 0
    n_cols: int = 0
    cells: List[TableCell] = Field(default_factory=list)
    html: Optional[str] = None


class Block(BaseModel):
    id: str
    type: str = Field(description="title | text | table | figure")
    bbox: List[float] = Field(description="[x0, y0, x1, y1], normalized to 0..1")
    text: str = ""
    lines: List[TextLine] = Field(default_factory=list)
    table_id: Optional[str] = None


class Page(BaseModel):
    page: int
    width: float
    height: float
    unit: str = Field(description="Source unit: 'pt' for PDF, 'px' for images")
    blocks: List[Block] = Field(default_factory=list)


class DocumentMeta(BaseModel):
    filename: str
    content_type: str
    size_bytes: int
    page_count: int
    engine: str
    bbox_unit: str = "normalized"
    elapsed_ms: int
    outputs: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class DocumentResult(BaseModel):
    document_id: str
    text: Optional[str] = None
    tables: Optional[List[Table]] = None
    fields: Optional[Dict[str, Any]] = None
    pages: List[Page] = Field(default_factory=list)
    meta: DocumentMeta


class PolishRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    mode: str = "clean"


class PolishResponse(BaseModel):
    text: str
    changed: bool
    provider: Optional[str] = None
    model: Optional[str] = None
    chunks: int = 0
    warnings: List[str] = Field(default_factory=list)
    elapsed_ms: int = 0
