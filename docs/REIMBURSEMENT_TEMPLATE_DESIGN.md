# V-Lens 报销单模板 — 设计思路（后端）

状态：已实现（后端 P0+P1 识别，2026-12-10）
需求文档：`docs/REIMBURSEMENT_TEMPLATE_PRD.md`
样例模板：《费用报销单模板一.xlsx》（含完整公式：合计 SUM、按科目 SUMIF、按报销人去重汇总、大写 `[DBNum2]`）

## 1. 核心原则

1. **填空式，不复刻式**：用户上传的原 xlsx 就是画布。只往明细行和头部格子写值，公式、合并单元格、数据验证、打印区、样式原样保留，Excel/WPS 打开时自行重算。合计/汇总/大写金额完全由模板公式承担，代码不重复实现。
2. **LLM 只在配置时登场一次**：上传模板时，LLM 把 xlsx 网格翻译成映射 JSON 草稿；上传者在界面确认后才入库。导出运行时零 LLM 调用。
3. **LLM 不产出数字**：只产出「哪个格子 ← 哪个数据源」。所有金额由代码从发票数据取出（核定实报优先，否则价税合计），公式区由 Excel 算。
4. **映射是唯一写入依据**：映射只读区（公式/汇总/审批签字）禁止写入；写入前逐格校验。

## 2. 模块划分

```
packages/invoice-core/src/invoice_core/export/form.py   纯填充引擎（无 DB 依赖，可单测）
backend/app/schemas/reimbursement_template.py           映射 JSON schema（pydantic）+ 校验
backend/app/services/reimbursement_template_service.py  上传校验 / LLM 识别 / 行组装 / 预览
backend/app/routers/reimbursement_templates.py          模板 CRUD + 识别接口
backend/app/routers/reimbursement_sets.py               追加 form-options / form-preview / form-export / 导出记录
backend/app/models/reimbursement_template.py            两张表（create_all 自动建表，无迁移脚本）
```

依赖方向：router → service → (schema, invoice-core form, llm_service)。填充引擎放 invoice-core 与 excel.py 同层，不依赖 FastAPI。

## 3. 映射 JSON schema（存储于 `reimbursement_templates.mapping_json`）

```json
{
  "sheet": "报销单模板一",
  "header": {
    "department": "M1", "category": "M2", "pages_text": "L3",
    "loan": "C25", "filler": "J34", "fill_date": "L34"
  },
  "rows": {
    "start": 5, "end": 24,
    "columns": {
      "date": "B", "applicant": "C", "summary": "D", "amount": "I",
      "tax": "J", "subject": "K", "project": "L"
    }
  },
  "readonly": ["I25", "J25", "C26", "I26", "B28:J33", "K28:K33"],
  "subjects": ["差旅费", "业务招待费"],
  "date_format": "YYYY.M.D",
  "subject_mapping": {"交通出行": "差旅费", "餐饮美食": "业务招待费"}
}
```

- `readonly` 内的坐标/区域命中即拒绝写入（含合并单元格锚点）。
- `subjects` 是模板合法科目清单（数据验证列表的来源），科目校验以此为准。
- `subject_mapping`：内置分类 → 公司科目；行组装时自动套用，映射不到由行级覆盖或手选。

## 4. LLM 字段识别（一次调用）

1. openpyxl 读模板 → 构造网格文本：每行 `A4="序号" B4="日期" ...`（跳过全空行，截断超长单元格），附合并单元格清单。
2. `LLMService.complete(system, user)`（同步，`asyncio.to_thread` 包裹），system prompt 给出映射 schema 与判定规则（列表头认列、「标签：」认头部格、公式区进 readonly）。
3. 返回 JSON 按 pydantic schema 校验；坐标合法性（列字母 ≤ 模板最大列、行 ≤ 最大行）逐一检查；失败重试一次，仍失败返回 422，让用户手写映射。
4. **识别结果只作为草稿返回给前端确认，不直接入库**。

LLM 未配置时：识别接口返回 400「未配置大模型，请手写映射 JSON 上传」，不阻塞上传流程。

## 5. 行组装（预览与导出共用，`assemble_form_rows`）

输入 `SetSnapshot`（复用 `load_set_snapshot(include_blobs=False)`）+ 表头 + 行覆盖：

| 模板列 | 来源 |
|---|---|
| date | `issue_date`，按映射 `date_format` 渲染（默认 `YYYY.M.D`） |
| applicant | 表头报销人 |
| summary | 行覆盖 > `item_name` > `category` 兜底 |
| amount | `reimbursable_amount` 优先，否则 `total_with_tax` |
| tax | 仅 `invoice_type` 含「专用」时填 `tax_amount`，否则空 |
| subject | 行覆盖 > `subject_mapping[category]`；解析不到报 issue |
| project | 表头项目 / 行级覆盖 |

输出 `FormRow` 列表 + `issues`（error/warning 两级）。校验规则实现 T7 的后端子集：行数 > 明细区容量阻断；科目不在 `subjects` 阻断；普票填税额阻断；票内重复票号阻断（查重仍由现有 checks 负责）。

预览 = 行组装 + issues 的 JSON；导出 = 同一次组装的结果写入文件，保证「预览对、导出错」不可能发生。

## 6. 填充引擎（`export/form.py`）

```python
def build_form_bytes(template_bytes, mapping, header, rows) -> bytes
```

1. `load_workbook(BytesIO(template_bytes))`（保留公式，非 `data_only`）。
2. 清空明细区旧行内容（防示例数据残留），按 `rows` 逐行写；空行写空串。
3. 头部格写入：页数按映射 `pages_text` 模板整格替换；原借款数值；填单日期按 `YYYY 年 M 月 D 日`。
4. 写入前对每个目标坐标做 readonly/合并区检查，命中抛 `FormFillError`（路由转 500/400）。
5. `save` 到 BytesIO 返回。全程不动 `readonly` 与任何公式格。

大写金额：模板公式自动算（样例空白版已有 `[DBNum2]` 公式）；若映射把大写格声明为 header 普通格，则由引擎用 excel.py 现成转换器写静态文本。

## 7. 数据模型

```python
class ReimbursementTemplate(Base):
    id, name, version, sheet_name
    file_data = Column(LargeBinary)        # 原始 xlsx（已清示例数据）
    file_sha256, file_size
    mapping_json = Column(JSON)
    subjects_json = Column(JSON)           # 冗余存储，校验用
    status = Column(Enum(draft/published/disabled))
    is_default = Column(Boolean)
    user_id = Column(String(100), index=True)
    created_at / updated_at

class ReimbursementFormExport(Base):
    id, set_id(FK), template_id(FK)
    header_json = Column(JSON)             # 表头快照
    rows_json = Column(JSON)               # 行快照（含 invoice_id）
    issues_json = Column(JSON)
    file_data = Column(LargeBinary)        # 生成的 xlsx，可重下
    file_sha256, file_size, status
    user_id = Column(String(100), index=True)
    created_at
```

两张表经 `Base.metadata.create_all` 自动创建（仓库无 alembic，`database.py:146`）；无列迁移需求。两表都带 `user_id`，走 `tenant_filter`。

## 8. API

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/reimbursement-templates` | 登录 | 已发布模板列表 |
| POST | `/api/reimbursement-templates` | admin | 上传 xlsx + name/version（+可选手写 mapping_json），校验后存草稿 |
| POST | `/api/reimbursement-templates/recognize` | admin | 上传 xlsx → LLM 映射草稿（不入库） |
| POST | `/api/reimbursement-templates/{id}/mapping` | admin | 确认/修正映射（校验通过后置 draft→可发布） |
| POST | `/api/reimbursement-templates/{id}/publish` | admin | 发布 |
| POST | `/api/reimbursement-templates/{id}/disable` | admin | 停用 |
| GET | `/api/reimbursement-templates/{id}/file` | admin | 下载空白模板（清示例数据后原样） |
| GET | `/api/reimbursement-sets/{id}/form-options` | 登录 | 模板列表 + 默认表头 |
| POST | `/api/reimbursement-sets/{id}/form-preview` | 登录 | 预览 JSON + issues |
| POST | `/api/reimbursement-sets/{id}/form-export` | 登录 | 组装+填充+落导出记录，返回 id |
| GET | `/api/reimbursement-sets/{id}/form-exports` | 登录 | 记录列表 |
| GET | `/api/reimbursement-sets/{id}/form-exports/{eid}/file` | 登录 | 重下 xlsx |
| DELETE | `/api/reimbursement-sets/{id}/form-exports/{eid}` | 登录 | 删除记录 |

现有 `export/excel|pdf|zip` 不动。

## 9. 边界与取舍

- **明细行数上限**：报销集票数 > 明细区行数（样例 20）→ 阻断并提示拆批；不做自动加行/复制 sheet。
- **多 sheet**：映射固定一个工作表；其余 sheet 原样保留（如「合并粘贴示例」说明页）。
- **摘要**：P0 取 `item_name`/分类兜底，前端逐行可改；LLM 生成摘要后置（开关，未实现）。
- **类别（研发/管理…）**：P0 作为表头必填项由用户选；不做推断。
- **并发导出**：各自独立记录，不修改报销集本身；填充引擎是纯函数无共享状态。
- **安全性**：只收 `.xlsx`（openpyxl 能解析 + 大小上限）；文件名沿用 `sanitize_zip_filename` 清洗；下载走租户过滤防 IDOR。

## 10. 测试

- `invoice-core` 单测：填充引擎（公式保留、readonly 拒写、示例数据清空、日期/大写格式、合并区写入报错）。
- 后端 API 测试（SQLite 内存库，沿用 `test_reimbursement_sets.py` 手法）：上传校验、识别降级（无 LLM）、发布流程、预览/导出/记录/重下/删除、租户隔离、行数/科目/税额校验。
- 手工验收：用真实《费用报销单模板一》导出后 Excel/WPS 打开，检查公式重算、大写金额、打印区、签字区空白。
