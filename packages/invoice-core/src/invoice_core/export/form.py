"""Fill-in-place engine for user-provided reimbursement form templates.

The uploaded company xlsx is the canvas: only detail rows and header cells are
written; formulas, merged cells, data validation and print areas are preserved
untouched. Totals/uppercase/summaries stay owned by the template's formulas.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from io import BytesIO
from typing import Any, Mapping, Optional, Sequence

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from .excel import amount_to_chinese_upper

_CN_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_COORD_RE = re.compile(r"^([A-Z]{1,3})([0-9]{1,7})$")


class FormFillError(Exception):
    """Raised when the mapping or the fill values violate the template contract."""


def int_to_cn_digits(value: int) -> str:
    """2 -> 贰, 12 -> 壹贰 (digit-by-digit, as used for page counts)."""
    if value < 0:
        raise FormFillError("页数不能为负数")
    if value == 0:
        return "零"
    return "".join(_CN_DIGITS[int(d)] for d in str(value))


def _parse_coord(coord: str) -> tuple[int, int]:
    m = _COORD_RE.match(coord.strip().upper().replace("$", ""))
    if not m:
        raise FormFillError(f"非法单元格坐标：{coord!r}")
    return int(m.group(2)), column_index_from_string(m.group(1))


def _expand_readonly(readonly: Sequence[str]) -> set[tuple[int, int]]:
    cells: set[tuple[int, int]] = set()
    for entry in readonly or []:
        entry = entry.strip().upper().replace("$", "")
        if ":" in entry:
            start, end = entry.split(":", 1)
            r1, c1 = _parse_coord(start)
            r2, c2 = _parse_coord(end)
            for r in range(min(r1, r2), max(r1, r2) + 1):
                for c in range(min(c1, c2), max(c1, c2) + 1):
                    cells.add((r, c))
        else:
            cells.add(_parse_coord(entry))
    return cells


def _format_date(value: date, fmt: str) -> str:
    fmt = fmt or "YYYY.M.D"
    out = fmt.replace("YYYY", f"{value.year:04d}").replace("MM", f"{value.month:02d}")
    out = out.replace("M", str(value.month))
    out = out.replace("DD", f"{value.day:02d}").replace("D", str(value.day))
    return out


def _to_number(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (int, float)):
        return value
    return value


def _validate_mapping(mapping: Mapping[str, Any]) -> None:
    if not mapping.get("sheet"):
        raise FormFillError("映射缺少工作表名称")
    rows_cfg = mapping.get("rows") or {}
    cols = rows_cfg.get("columns") or {}
    for required in ("date", "summary", "amount", "subject"):
        if not cols.get(required):
            raise FormFillError(f"明细映射缺少必需列：{required}")
    start, end = rows_cfg.get("start"), rows_cfg.get("end")
    if not isinstance(start, int) or not isinstance(end, int) or start < 1 or end < start:
        raise FormFillError("明细区行范围非法")
    for coord in (mapping.get("header") or {}).values():
        _parse_coord(str(coord))
    for col in cols.values():
        column_index_from_string(str(col))


def build_form_bytes(
    template_bytes: bytes,
    mapping: Mapping[str, Any],
    header: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
) -> bytes:
    """Fill the template and return the resulting xlsx bytes.

    header keys (all optional unless the mapping declares the cell):
      department, category, pages_count, loan, filler, fill_date (date), project
    row keys: date, applicant, summary, amount, tax, subject, project
    """
    _validate_mapping(mapping)
    readonly = _expand_readonly(mapping.get("readonly") or [])

    wb = load_workbook(BytesIO(template_bytes))
    if mapping["sheet"] not in wb.sheetnames:
        raise FormFillError(f"工作表不存在：{mapping['sheet']!r}")
    ws = wb[mapping["sheet"]]

    # Merged ranges: writing a non-anchor cell raises AttributeError in openpyxl.
    _merged_non_anchor: set[tuple[int, int]] = set()
    for rng in ws.merged_cells.ranges:
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                if (r, c) != (rng.min_row, rng.min_col):
                    _merged_non_anchor.add((r, c))

    def _check_writeable(coord: str) -> tuple[int, int]:
        r, c = _parse_coord(coord)
        if (r, c) in readonly:
            raise FormFillError(f"坐标 {coord} 属于只读区（公式/汇总/审批），禁止写入")
        if (r, c) in _merged_non_anchor:
            raise FormFillError(f"坐标 {coord} 位于合并单元格的非锚点位置，请把映射指向合并区左上角")
        return r, c

    def _write(coord: str, value: Any) -> None:
        r, c = _check_writeable(coord)
        ws.cell(row=r, column=c).value = value

    # --- header cells ---
    header_cfg: Mapping[str, str] = mapping.get("header") or {}
    for key in ("department", "category", "loan", "filler", "project"):
        if header.get(key) is not None and key in header_cfg:
            _write(
                header_cfg[key],
                _to_number(header[key]) if key == "loan" else str(header[key]),
            )

    fill_date = header.get("fill_date")
    if fill_date and "fill_date" in header_cfg:
        if not isinstance(fill_date, date):
            try:
                fill_date = date.fromisoformat(str(fill_date)[:10])
            except ValueError as exc:
                raise FormFillError(f"填单日期无法解析：{fill_date!r}") from exc
        _write(header_cfg["fill_date"], _format_date(fill_date, "YYYY 年 M 月 D 日"))

    pages_count = header.get("pages_count")
    if pages_count is not None and "pages_text" in header_cfg:
        template_text: Optional[str] = mapping.get("page_text_template")
        if pages_count == "":
            text_value = ""
        elif template_text and pages_count != "":
            pages_count = int(pages_count)
            text_value = template_text.replace("{pages_cn}", int_to_cn_digits(pages_count)).replace(
                "{pages}", str(pages_count)
            )
        else:
            text_value = str(pages_count)
        _write(header_cfg["pages_text"], text_value)

    # --- detail rows: clear mapped columns first (wipes sample data), then write ---
    rows_cfg = mapping["rows"]
    cols: Mapping[str, str] = rows_cfg["columns"]
    start, end = int(rows_cfg["start"]), int(rows_cfg["end"])
    capacity = end - start + 1
    if len(rows) > capacity:
        raise FormFillError(f"明细行数 {len(rows)} 超过模板容量 {capacity} 行，请拆批导出")

    col_indexes = {key: column_index_from_string(str(col)) for key, col in cols.items()}
    for r in range(start, end + 1):
        for key, c in col_indexes.items():
            if (r, c) in readonly:
                raise FormFillError(f"明细区列覆盖只读坐标（第 {r} 行），请修正映射")
            if (r, c) in _merged_non_anchor:
                raise FormFillError(
                    f"明细列 {key!r}（第 {r} 行）落在合并单元格的非锚点位置，"
                    "请把映射指向合并区左上角列"
                )
            # openpyxl's cell(value=None) is a no-op; assign .value explicitly to clear.
            ws.cell(row=r, column=c).value = None

    date_fmt = mapping.get("date_format") or "YYYY.M.D"
    for offset, row_data in enumerate(rows):
        r = start + offset
        for key, c in col_indexes.items():
            value = row_data.get(key)
            if value is None or value == "":
                continue
            if key in ("amount", "tax"):
                number = _to_number(value)
                if number is None:
                    continue
                ws.cell(row=r, column=c).value = number
            elif key == "date":
                if isinstance(value, date):
                    ws.cell(row=r, column=c).value = _format_date(value, date_fmt)
                else:
                    text = str(value)
                    try:
                        d = date.fromisoformat(text[:10])
                        ws.cell(row=r, column=c).value = _format_date(d, date_fmt)
                    except ValueError:
                        # Already a display string rendered by the caller.
                        ws.cell(row=r, column=c).value = text
            else:
                ws.cell(row=r, column=c).value = str(value)

    # Optional static-uppercase cell: only written when mapping declares it explicitly.
    uppercase_cell = mapping.get("uppercase_cell")
    if uppercase_cell and header.get("total_with_tax") is not None:
        total = Decimal(str(header["total_with_tax"]))
        _write(uppercase_cell, amount_to_chinese_upper(total))

    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def build_blank_template_bytes(template_bytes: bytes, mapping: Mapping[str, Any]) -> bytes:
    """Template with sample data cleared — used for the blank-template download."""
    _validate_mapping(mapping)
    readonly = _expand_readonly(mapping.get("readonly") or [])

    def _coord_of(value: str) -> tuple[int, int]:
        return _parse_coord(value)

    writable_coords = [
        _coord_of(str(coord)) for coord in (mapping.get("header") or {}).values()
    ]
    rows_cfg = mapping.get("rows") or {}
    cols = rows_cfg.get("columns") or {}
    start, end = int(rows_cfg.get("start", 0)), int(rows_cfg.get("end", 0))
    from openpyxl.utils import column_index_from_string

    for col in cols.values():
        c = column_index_from_string(str(col))
        writable_coords.extend((r, c) for r in range(start, end + 1))
    if readonly.intersection(writable_coords):
        raise FormFillError("只读区覆盖表头/明细坐标，无法生成空白模板")

    # Clear header sample values (department/category/pages/loan/filler/fill_date).
    cleared_header = {key: "" for key in (mapping.get("header") or {})}
    cleared_header["pages_count"] = "" if "pages_text" in (mapping.get("header") or {}) else None
    cleared_header["fill_date"] = None
    cleared_header["loan"] = None
    return build_form_bytes(template_bytes, mapping, header=cleared_header, rows=[])
