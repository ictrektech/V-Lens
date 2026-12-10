"""Pydantic schemas for reimbursement form templates and their cell mappings."""

import re
from typing import Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

_COORD_RE = re.compile(r"^\$?[A-Z]{1,3}\$?[0-9]{1,7}$")
_RANGE_RE = re.compile(
    r"^\$?[A-Z]{1,3}\$?[0-9]{1,7}:\$?[A-Z]{1,3}\$?[0-9]{1,7}$"
)

ROW_COLUMN_KEYS = ("date", "summary", "amount", "subject")
OPTIONAL_ROW_COLUMN_KEYS = ("applicant", "tax", "project")
HEADER_CELL_KEYS = (
    "department",
    "category",
    "pages_text",
    "loan",
    "filler",
    "fill_date",
    "project",
)


def _validate_cell(value: str) -> str:
    if not _COORD_RE.match(value):
        raise ValueError(f"非法单元格坐标：{value!r}")
    return value.replace("$", "")


class TemplateMappingSchema(BaseModel):
    """Cell mapping stored per template version. See docs/REIMBURSEMENT_TEMPLATE_DESIGN.md §3."""

    sheet: str = Field(..., min_length=1)
    header: Dict[str, str] = Field(default_factory=dict)
    rows: Dict[str, object] = Field(...)
    readonly: List[str] = Field(default_factory=list)
    subjects: List[str] = Field(default_factory=list)
    subject_mapping: Dict[str, str] = Field(default_factory=dict)
    date_format: str = "YYYY.M.D"
    page_text_template: Optional[str] = None
    uppercase_cell: Optional[str] = None

    @field_validator("header")
    @classmethod
    def _check_header(cls, value: Dict[str, str]) -> Dict[str, str]:
        for key, coord in value.items():
            if key not in HEADER_CELL_KEYS:
                raise ValueError(f"未知表头字段：{key!r}")
            _validate_cell(coord)
        return value

    @field_validator("rows")
    @classmethod
    def _check_rows(cls, value: Dict[str, object]) -> Dict[str, object]:
        columns = value.get("columns")
        if not isinstance(columns, dict):
            raise ValueError("rows.columns 必须是对象")
        for key in ROW_COLUMN_KEYS:
            if not columns.get(key):
                raise ValueError(f"rows.columns 缺少必需列：{key}")
        for key, col in columns.items():
            if key not in ROW_COLUMN_KEYS + OPTIONAL_ROW_COLUMN_KEYS:
                raise ValueError(f"未知明细列：{key!r}")
            if not re.match(r"^[A-Z]{1,3}$", str(col)):
                raise ValueError(f"非法列字母：{col!r}")
        start, end = value.get("start"), value.get("end")
        if not isinstance(start, int) or not isinstance(end, int) or start < 1 or end < start:
            raise ValueError("rows.start/end 非法")
        if end - start + 1 > 200:
            raise ValueError("明细区最多 200 行")
        return value

    @field_validator("readonly")
    @classmethod
    def _check_readonly(cls, value: List[str]) -> List[str]:
        for entry in value:
            entry = entry.replace("$", "").upper()
            if not (_COORD_RE.match(entry) or _RANGE_RE.match(entry.replace("$", ""))):
                raise ValueError(f"非法只读区域：{entry!r}")
        return [entry.replace("$", "") for entry in value]

    @field_validator("uppercase_cell")
    @classmethod
    def _check_uppercase(cls, value: Optional[str]) -> Optional[str]:
        return _validate_cell(value) if value else value


class TemplateCreateResponse(BaseModel):
    id: int
    name: str
    version: Optional[str] = None
    status: str
    is_default: bool = False
    subjects: List[str] = []
    mapping: Optional[Dict[str, object]] = None


class TemplateMappingConfirmRequest(BaseModel):
    mapping: Dict[str, object]
    publish: bool = False


class TemplateRecognizeResponse(BaseModel):
    mapping: Dict[str, object]
    sheet: str
    warnings: List[str] = []


class FormHeaderInput(BaseModel):
    department: Optional[str] = Field(None, max_length=100)
    category: Optional[str] = Field(None, max_length=50)
    applicant: Optional[str] = Field(None, max_length=100)
    filler: Optional[str] = Field(None, max_length=100)
    project: Optional[str] = Field(None, max_length=200)
    loan: Optional[float] = Field(None, ge=0)
    pages_count: Optional[int] = Field(None, ge=0, le=999)
    fill_date: Optional[str] = None  # ISO date; defaults to today in service


class FormRowInput(BaseModel):
    """Row-level overrides keyed by invoice id (invoice_id must belong to the set)."""

    invoice_id: int
    summary: Optional[str] = Field(None, max_length=500)
    subject: Optional[str] = Field(None, max_length=100)
    project: Optional[str] = Field(None, max_length=200)
    amount: Optional[float] = Field(None, ge=0)
    tax: Optional[float] = Field(None, ge=0)
    include: bool = True  # False = skip this invoice


class FormPreviewRequest(BaseModel):
    template_id: int
    header: FormHeaderInput
    rows: List[FormRowInput] = Field(default_factory=list)


class FormExportRequest(FormPreviewRequest):
    allow_warnings: bool = False


class FormIssue(BaseModel):
    level: str  # "error" | "warning"
    code: str
    message: str


class FormRowResponse(BaseModel):
    invoice_id: int
    seq: int
    date: Optional[str] = None
    applicant: Optional[str] = None
    summary: Optional[str] = None
    amount: Optional[float] = None
    tax: Optional[float] = None
    subject: Optional[str] = None
    project: Optional[str] = None


class FormPreviewResponse(BaseModel):
    template_id: int
    template_name: str
    rows: List[FormRowResponse]
    issues: List[FormIssue]
    totals: Dict[str, float]


class FormExportCreatedResponse(BaseModel):
    export_id: int
    file_name: str
    row_count: int


class FormExportSummaryResponse(BaseModel):
    id: int
    template_id: int
    template_name: str
    file_name: str
    file_size: int
    row_count: int
    created_at: str
