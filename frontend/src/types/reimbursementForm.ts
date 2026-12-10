/**
 * 报销单模板与模板化导出类型。
 * 与 backend/app/schemas/reimbursement_template.py 及
 * docs/REIMBURSEMENT_TEMPLATE_DESIGN.md §3/§8 对齐。
 */

export type TemplateStatus = 'draft' | 'published' | 'disabled';

export interface FormTemplateSummary {
  id: number;
  name: string;
  version: string | null;
  status: TemplateStatus;
  is_default: boolean;
  subjects: string[];
  subject_mapping?: Record<string, string>;
}

/** GET /reimbursement-sets/{id}/form-options 返回：模板列表 + 默认表头 */
export interface FormOptionsResponse {
  templates: FormTemplateSummary[];
  /** 后端当前契约字段名；default_header 为兼容旧版的别名。 */
  header_defaults?: {
    department?: string | null;
    category?: string | null;
    applicant?: string | null;
    filler?: string | null;
    project?: string | null;
    loan?: number | null;
    pages_count?: number | null;
    fill_date?: string | null;
  };
  default_header?: {
    department?: string | null;
    category?: string | null;
    applicant?: string | null;
    filler?: string | null;
    project?: string | null;
    loan?: number | null;
    pages_count?: number | null;
    fill_date?: string | null;
  };
}

export interface FormHeaderPayload {
  department?: string;
  category?: string;
  applicant?: string;
  filler?: string;
  project?: string;
  loan?: number;
  pages_count?: number;
  fill_date?: string;
}

/** 行级覆盖，键为发票 id；字段缺省表示沿用后端默认解析 */
export interface FormRowOverride {
  invoice_id: number;
  summary?: string | null;
  subject?: string | null;
  project?: string | null;
  amount?: number | null;
}

export interface FormPreviewPayload {
  template_id: number;
  header: FormHeaderPayload;
  rows: FormRowOverride[];
}

export interface FormExportPayload extends FormPreviewPayload {
  allow_warnings: boolean;
}

export interface FormIssue {
  level: 'error' | 'warning' | string;
  code: string;
  message: string;
}

export interface FormRowResolved {
  invoice_id: number;
  seq: number;
  date: string | null;
  applicant: string | null;
  summary: string | null;
  amount: number | null;
  tax: number | null;
  subject: string | null;
  project: string | null;
}

export interface FormPreviewResponse {
  template_id: number;
  template_name: string;
  rows: FormRowResolved[];
  issues: FormIssue[];
  totals: Record<string, number>;
}

export interface FormExportCreated {
  export_id: number;
  file_name: string;
  row_count: number;
}

export interface FormExportRecord {
  id: number;
  template_id: number;
  template_name: string;
  file_name: string;
  file_size: number;
  row_count: number;
  created_at: string;
}

/** 模板映射 JSON（TemplateMappingSchema 的前端镜像） */
export interface TemplateMapping {
  sheet: string;
  header: Record<string, string>;
  rows: {
    start: number;
    end: number;
    columns: Record<string, string>;
  };
  readonly: string[];
  subjects: string[];
  subject_mapping: Record<string, string>;
  date_format?: string;
  page_text_template?: string | null;
  uppercase_cell?: string | null;
}

export interface TemplateRecognizeResponse {
  mapping: TemplateMapping;
  sheet: string;
  warnings: string[];
}

export interface TemplateCreateResponse {
  id: number;
  name: string;
  version: string | null;
  status: TemplateStatus;
  subjects: string[];
  mapping: TemplateMapping | null;
}

/** 表头字段 → 中文标签（映射编辑器共用） */
export const TEMPLATE_HEADER_FIELD_LABELS: Record<string, string> = {
  department: '报销部门',
  category: '类别',
  pages_text: '附件页数',
  loan: '原借款',
  filler: '填单人',
  fill_date: '填单日期',
};

export const TEMPLATE_ROW_COLUMN_LABELS: Record<string, string> = {
  date: '日期',
  applicant: '报销人',
  summary: '摘要',
  amount: '金额',
  tax: '含税额',
  subject: '报销科目',
  project: '项目',
};

/** 与后端识别 prompt 中的内置发票分类保持一致 */
export const BUILTIN_CATEGORIES = [
  '交通出行',
  '餐饮美食',
  '酒店住宿',
  '办公用品',
  '电子设备与耗材',
  '通讯与网络',
  '云服务与软件订阅',
  '快递物流',
  '会议与培训',
  '其他',
];
