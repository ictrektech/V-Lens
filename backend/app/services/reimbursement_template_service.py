"""Reimbursement form template service: upload validation, LLM mapping recognition,
form row assembly, preview and export generation.

Design contract: docs/REIMBURSEMENT_TEMPLATE_DESIGN.md.
LLM runs exactly once per template (mapping draft); exports are pure code.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence

from openpyxl import load_workbook

from app.schemas.reimbursement_template import (
    FormHeaderInput,
    FormIssue,
    FormRowInput,
    TemplateMappingSchema,
)
from invoice_core.export.form import build_form_bytes
from invoice_core.export.excel import infer_category
from invoice_core.models import InvoiceRecord

logger = logging.getLogger(__name__)

MAX_TEMPLATE_BYTES = 10 * 1024 * 1024
_MAX_GRID_CELLS_PER_ROW = 30
_MAX_GRID_CELL_CHARS = 60

_SUBJECT_HINT_RE = re.compile(r"(科目|摘要|金额|税额|日期|报销人|部门|类别|项目|页)")


class TemplateValidationError(Exception):
    pass


def compute_template_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_template_bytes(data: bytes, file_name: str) -> None:
    if not file_name.lower().endswith(".xlsx"):
        raise TemplateValidationError("只支持 .xlsx 模板文件")
    if len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateValidationError("模板文件超过 10MB 上限")
    import io
    import zipfile

    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        names = zf.namelist()
    except Exception as exc:  # not a zip / corrupt
        raise TemplateValidationError("文件不是合法的 xlsx") from exc
    if any(name.startswith("xl/embeddings") or name.endswith("vbaProject.bin") for name in names):
        raise TemplateValidationError("模板不允许包含宏")
    try:
        wb = load_workbook(io.BytesIO(data), data_only=False)
    except Exception as exc:
        raise TemplateValidationError(f"模板无法解析：{exc}") from exc
    formula_cells = 0
    text_cells = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, 2000)):
            for cell in row:
                value = cell.value
                if value is None or str(value).strip() == "":
                    continue
                text_cells += 1
                if isinstance(value, str) and value.startswith("="):
                    formula_cells += 1
    if formula_cells == 0:
        # Image-only templates (a scan pasted into Excel) have no cell text;
        # the text grid fed to the LLM would be empty, so reject explicitly.
        if any(name.startswith("xl/media/") for name in names) and text_cells < 5:
            raise TemplateValidationError(
                "模板看起来是图片型模板（单元格中没有文字），暂不支持自动识别；"
                "请上传包含单元格文字和合计/大写公式的 .xlsx 模板"
            )
        raise TemplateValidationError(
            "模板未检测到公式：请先在 Excel 中补上合计/大写公式后再上传"
        )


def _load_sheet(data: bytes, sheet: str):
    import io

    wb = load_workbook(io.BytesIO(data))
    if sheet not in wb.sheetnames:
        raise TemplateValidationError(f"工作表不存在：{sheet!r}")
    return wb, wb[sheet]


def validate_mapping_against_workbook(
    mapping: TemplateMappingSchema,
    data: bytes,
) -> List[str]:
    """Structural validation against the actual workbook; returns warnings (non-blocking)."""
    import io

    warnings: List[str] = []
    wb = load_workbook(io.BytesIO(data))
    if mapping.sheet not in wb.sheetnames:
        raise TemplateValidationError(f"映射的工作表不存在：{mapping.sheet!r}")
    ws = wb[mapping.sheet]
    from openpyxl.utils import column_index_from_string

    max_row, max_col = ws.max_row, ws.max_column
    for key, coord in mapping.header.items():
        row = int(re.sub(r"[A-Z]", "", coord))
        col = column_index_from_string(re.sub(r"[0-9]", "", coord))
        if row > max_row or col > max_col:
            warnings.append(f"表头格 {key}={coord} 超出已用区域（R{max_row}×C{max_col}），请确认")

    rows_cfg = mapping.rows
    start, end = int(rows_cfg["start"]), int(rows_cfg["end"])  # type: ignore[arg-type]
    columns = rows_cfg["columns"]  # type: ignore[union-attr]
    for key in ("date", "summary", "amount", "subject"):
        col = column_index_from_string(str(columns[key]))
        if col > max_col or start > max_row:
            raise TemplateValidationError(f"明细列 {key}={columns[key]} 超出工作表范围")
        header_cell = ws.cell(row=max(1, start - 1), column=col).value
        if header_cell is not None and not _SUBJECT_HINT_RE.search(str(header_cell)):
            warnings.append(
                f"明细列 {key}={columns[key]} 上一行内容为 {header_cell!r}，与字段名不匹配，请确认"
            )

    formula_cells = 0
    for row in ws.iter_rows(min_row=1, max_row=min(max_row, 200)):
        for cell in row:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                formula_cells += 1
    if formula_cells == 0:
        warnings.append("模板中未检测到任何公式，合计/汇总将不会自动计算")
    readonly_set = set(mapping.readonly)
    for coord in list(mapping.header.values()) + [
        f"{col}{row}" for col in columns.values() for row in (start, end)
    ]:
        if coord in readonly_set:
            raise TemplateValidationError(f"可写坐标 {coord} 同时出现在只读区，映射冲突")
    return warnings


def extract_grid_text(data: bytes, sheet: Optional[str] = None, max_rows: int = 80) -> str:
    """Render the workbook as a coordinate+content grid for the LLM mapping prompt.

    Formulas are kept visible (data_only=False) so the model can identify
    computed cells (totals/uppercase/summaries) and mark them readonly.
    Renders every worksheet (each with a sheet marker) because real company
    workbooks often put a instructions/cover sheet first — the model must see
    the actual form sheet, not just sheetnames[0].
    """
    import io

    wb = load_workbook(io.BytesIO(data), data_only=False)
    names = [sheet] if sheet else wb.sheetnames
    lines: List[str] = []
    for name in names:
        ws = wb[name]
        lines.append(f"【工作表：{name}】")
        merged = [str(r) for r in ws.merged_cells.ranges][:60]
        if merged:
            lines.append("合并单元格：" + ", ".join(merged))
        for row in ws.iter_rows(min_row=1, max_row=min(ws.max_row, max_rows), max_col=ws.max_column):
            cells = []
            for cell in row[: _MAX_GRID_CELLS_PER_ROW]:
                if cell.value is None or str(cell.value).strip() == "":
                    continue
                text = str(cell.value).replace("\n", "\\n")[:_MAX_GRID_CELL_CHARS]
                prefix = "公式 " if str(text).startswith("=") else ""
                cells.append(f'{cell.coordinate}={prefix}"{text}"')
            if cells:
                lines.append(" | ".join(cells))
    return "\n".join(lines)


RECOGNIZE_SYSTEM_PROMPT = """你是报销单 Excel 模板的字段映射助手。输入是一张 xlsx 的「坐标=内容」网格
（公式格以 `坐标=公式 "=..."` 标出）。你的任务是输出一个 JSON 映射，描述：哪个单元格/区域 ← 哪个业务数据源。
你绝不产出数字、绝不产出公式，只产出对应关系。

输出 JSON 必须严格符合以下结构（不要输出任何其他文字）：
{
  "sheet": "工作表名",
  "header": {
    "department": "报销部门格", "category": "类别格", "pages_text": "单据页数格",
    "loan": "原借款格", "filler": "填单人格", "fill_date": "填单日期格"
  },
  "rows": {
    "start": 明细起始行号, "end": 明细结束行号,
    "columns": {
      "date": "日期列字母", "applicant": "报销人列字母", "summary": "摘要列字母",
      "amount": "金额列字母", "tax": "含税额/税额列字母", "subject": "报销科目列字母",
      "project": "项目列字母"
    }
  },
  "readonly": ["公式格/汇总区/审批签字区坐标或区域"],
  "subjects": ["模板中出现的全部报销科目名"],
  "subject_mapping": {"内置发票分类": "模板科目名"},
  "date_format": "YYYY.M.D",
  "page_text_template": "页数格的整格文字模板，用 {pages_cn} 占位中文页数，没有则填 null"
}

判定规则：
- 明细区 = 有序号预填/空行、且列头（日期/摘要/金额/科目…）在其上一行的区域；end 是明细区最后一行，不是合计行。
- 含公式的格（网格中标注 `公式`）一律进 readonly；合计、人民币大写、按科目/报销人汇总、审批意见、签字区也进 readonly。
- header 里找不到的格就省略该键；columns 里找不到的列就省略该键。
- subjects 收集模板中出现的所有科目/费用类别名称（如 差旅费、业务招待费）。
- subject_mapping 必须给出：把下列内置发票分类尽可能映射到 subjects 里的科目名
  （交通出行、餐饮美食、酒店住宿、办公用品、电子设备与耗材、通讯与网络、云服务与软件订阅、快递物流、会议与培训、其他）。
  只输出 subjects 里存在的科目名；没有合理对应的分类不要硬编。
"""


def _extract_json_object(text: str) -> Dict[str, Any]:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM 返回内容中没有 JSON 对象")
    import json

    return json.loads(text[start : end + 1])


async def recognize_mapping(
    data: bytes,
    filename: str,
    llm_service,
) -> Dict[str, Any]:
    """One-shot LLM mapping recognition; returns a validated draft (not persisted)."""
    if not llm_service.is_available:
        raise TemplateValidationError("未配置大模型，无法自动识别模板字段；请手写映射 JSON 上传")

    grid = await asyncio.to_thread(extract_grid_text, data)
    last_error: Optional[Exception] = None
    for attempt in range(2):
        try:
            raw = await asyncio.to_thread(
                llm_service.complete,
                RECOGNIZE_SYSTEM_PROMPT,
                f"模板文件名：{filename}\n\n{grid}",
                # 推理型模型（如 deepseek-flash）会先消耗大量 token 思考，
                # 上限太小会导致 content 为空，必须留足思考 + 输出空间
                max_tokens=8000,
            )
            draft = _extract_json_object(raw)
            mapping = TemplateMappingSchema.model_validate(draft)
            # subject_mapping defaults to {} in the schema; an LLM draft missing
            # it is unusable (every row would need a manual subject). Treat it as
            # a recognition failure so the caller gets 422 and can hand-write it.
            if not mapping.subject_mapping:
                raise ValueError("LLM 草稿缺少 subject_mapping，无法自动套用科目")
            warnings = validate_mapping_against_workbook(mapping, data)
            result = mapping.model_dump()
            result["_warnings"] = warnings
            return result
        except TemplateValidationError:
            raise
        except Exception as exc:  # JSON/schema errors: retry once
            last_error = exc
            logger.warning("模板识别第 %d 次失败：%s", attempt + 1, exc)
    raise TemplateValidationError(f"大模型识别失败，请手写映射 JSON：{last_error}")


def _fmt_date(value: Optional[date], fmt: str) -> Optional[str]:
    if value is None:
        return None
    out = fmt.replace("YYYY", f"{value.year:04d}")
    out = out.replace("MM", f"{value.month:02d}").replace("M", str(value.month))
    out = out.replace("DD", f"{value.day:02d}").replace("D", str(value.day))
    return out


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _invoice_type_from_text(raw_text: Optional[str]) -> Optional[str]:
    """Best-effort invoice type from OCR text (invoice_type is not persisted).

    Returns None when the text carries no type evidence; callers keep the
    historical default for that case.
    """
    if not raw_text:
        return None
    if "专用发票" in raw_text:
        return "专用发票"
    if "普通发票" in raw_text:
        return "普通发票"
    return None


REQUIRED_HEADER_FIELDS = (
    ("department", "报销部门"),
    ("category", "类别"),
    ("applicant", "报销人"),
    ("filler", "填单人"),
    ("pages_count", "附件页数"),
    ("fill_date", "填单日期"),
)


def assemble_form_rows(
    records: Sequence[InvoiceRecord],
    mapping: TemplateMappingSchema,
    header: FormHeaderInput,
    row_overrides: Mapping[int, FormRowInput],
    check_issues: Sequence[Any] = (),
) -> tuple[List[Dict[str, Any]], List[FormIssue], Dict[str, float]]:
    """Shared by preview and export so the two can never diverge.

    row_overrides is keyed by invoice_id; include=False excludes the invoice.
    check_issues carries the reimbursement-set check-engine findings (duplicate
    hashes/numbers across sets, date windows, ...) so form export enforces the
    exact same financial gates as the generic Excel/PDF/ZIP export.
    """
    issues: List[FormIssue] = []
    capacity = int(mapping.rows["end"]) - int(mapping.rows["start"]) + 1  # type: ignore[arg-type]

    for field, label in REQUIRED_HEADER_FIELDS:
        value = getattr(header, field, None)
        if value is None or value == "":
            issues.append(FormIssue(
                level="error",
                code="HEADER_FIELD_REQUIRED",
                message=f"表头必填项「{label}」为空，请填写",
            ))

    active = [
        rec for rec in records
        if not (rec.invoice_id in row_overrides and not row_overrides[rec.invoice_id].include)
    ]
    if len(active) > capacity:
        issues.append(FormIssue(
            level="error",
            code="ROW_LIMIT_EXCEEDED",
            message=f"发票 {len(active)} 张，超过模板明细容量 {capacity} 行，请拆批导出",
        ))

    rows: List[Dict[str, Any]] = []
    total_amount = Decimal("0")
    total_tax = Decimal("0")
    seen_numbers: Dict[str, int] = {}
    seen_hashes: Dict[str, int] = {}
    for seq, rec in enumerate(active, start=1):
        override = row_overrides.get(rec.invoice_id) if rec.invoice_id is not None else None
        raw_amount = (
            override.amount if override and override.amount is not None
            else (rec.reimbursable_amount if rec.reimbursable_amount is not None else rec.total_with_tax)
        )
        amount = _decimal(raw_amount) or Decimal("0")
        subject = (override.subject if override and override.subject else None)
        category = rec.category or infer_category(rec)
        if not subject:
            subject = mapping.subject_mapping.get(category)
        if not subject:
            issues.append(FormIssue(
                level="error",
                code="SUBJECT_UNMAPPED",
                message=f"第 {seq} 行（{rec.seller_name or rec.item_name or '未知发票'}）"
                        f"分类「{category}」无法映射到模板科目，请手工指定",
            ))
        elif mapping.subjects and subject not in mapping.subjects:
            issues.append(FormIssue(
                level="warning",
                code="SUBJECT_NOT_ALLOWED",
                message=f"第 {seq} 行科目「{subject}」不在模板科目列表内，请确认",
            ))

        # J column (含税额，仅限专票): user override always wins. Otherwise fill
        # from parsed tax_amount, but warn when OCR text positively identifies
        # the invoice as 普通发票 (发票类型未入库，只能从 raw_text 判断)。
        type_evidence = _invoice_type_from_text(rec.raw_text)
        if override and override.tax is not None:
            tax_value = _decimal(override.tax)
        else:
            tax_value = _decimal(rec.tax_amount)
            if type_evidence == "普通发票" and tax_value and tax_value != 0:
                issues.append(FormIssue(
                    level="warning",
                    code="TAX_ON_NON_SPECIAL",
                    message=f"第 {seq} 行票面为普通发票但填有税额，请确认是否应计入含税额列，"
                            f"不需要可在行级覆盖中把税额清空",
                ))
        if tax_value is not None and tax_value != 0:
            total_tax += tax_value

        summary = (override.summary if override and override.summary else None) \
            or rec.item_name or category or ""

        if rec.invoice_number and re.match(r"^\d{20}$", rec.invoice_number):
            if rec.invoice_number in seen_numbers:
                issues.append(FormIssue(
                    level="error",
                    code="DUPLICATE_NUMBER",
                    message=f"第 {seq} 行发票号与第 {seen_numbers[rec.invoice_number]} 行重复",
                ))
            else:
                seen_numbers[rec.invoice_number] = seq

        if rec.file_sha256:
            if rec.file_sha256 in seen_hashes:
                issues.append(FormIssue(
                    level="error",
                    code="DUPLICATE_FILE",
                    message=f"第 {seq} 行文件与第 {seen_hashes[rec.file_sha256]} 行完全相同（重复上传）",
                ))
            else:
                seen_hashes[rec.file_sha256] = seq

        total_amount += amount
        rows.append({
            "invoice_id": rec.invoice_id,
            "seq": seq,
            "date": _fmt_date(rec.issue_date, mapping.date_format),
            "applicant": header.applicant or rec.buyer_name or "",
            "summary": summary,
            "amount": float(amount),
            "tax": float(tax_value) if tax_value is not None and tax_value != 0 else None,
            "subject": subject,
            "project": (override.project if override and override.project else None)
            or header.project or "",
        })

    # Pass through the set check-engine findings (cross-set duplicates, stale
    # invoices, ...). Their seqs refer to the snapshot order.
    seq_to_invoice = {rec.seq: rec.invoice_id for rec in records}
    row_number_by_invoice = {row["invoice_id"]: row["seq"] for row in rows}
    for issue in check_issues:
        level = "error" if getattr(issue, "level", "warning") == "error" else "warning"
        seqs = list(getattr(issue, "seqs", None) or [])
        # An issue may reference a seq excluded by the caller (include=False);
        # drop those before sorting (sorted() cannot compare None with int).
        row_nums = sorted(
            n for n in (row_number_by_invoice.get(seq_to_invoice.get(s)) for s in seqs)
            if n is not None
        )
        suffix = f"（第 {','.join(str(n) for n in row_nums)} 行）" if row_nums else ""
        issues.append(FormIssue(
            level=level,
            code=f"CHECK_{getattr(issue, 'code', 'UNKNOWN')}",
            message=f"{getattr(issue, 'message', '')}{suffix}",
        ))

    loan = Decimal(str(header.loan)) if header.loan is not None else Decimal("0")
    totals = {
        "amount": float(total_amount),
        "tax": float(total_tax),
        "rows": float(len(rows)),
        "loan": float(loan),
        # Positive = 应退款 (loan exceeds expense), negative = 应补款.
        "due": float(loan - total_amount),
    }
    return rows, issues, totals


def build_form_export_file(
    template_bytes: bytes,
    mapping: Mapping[str, Any],
    header: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
) -> bytes:
    return build_form_bytes(template_bytes, mapping, header=header, rows=rows)
