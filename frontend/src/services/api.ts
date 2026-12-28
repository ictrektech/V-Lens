import axios from 'axios';
import { getVOSAccessToken } from './vosAuth';
import type {
  Invoice,
  InvoiceDetail,
  InvoiceFieldHistory,
  InvoiceListResponse,
  Statistics,
  UploadResponse,
  LLMStatusResponse,
  VSchedulerModelsResponse,
  LLMConfigRequest,
  LLMConfigTestRequest,
  LLMConfigResponse,
  LLMTestResponse,
  ModelsResponse,
  CheckIssue,
  ReimbursementSetSummary,
  ReimbursementSetDetail,
  OcrModelStatus,
  OcrModelCard,
} from '../types/invoice';
import type { DocumentOutput, DocumentResult, PolishResult } from '../types/document';
import type {
  FormExportCreated,
  FormExportPayload,
  FormExportRecord,
  FormOptionsResponse,
  FormPreviewPayload,
  FormPreviewResponse,
  TemplateCreateResponse,
  TemplateMapping,
  TemplateRecognizeResponse,
} from '../types/reimbursementForm';
import type {
  AuthMe,
  AutoOcrStatus,
  AvailableOcrNode,
  DeployWorkerRequest,
  NodesOverview,
  OcrNodesResponse,
  OcrRequestPayload,
} from '../types/nodes';

// Runtime application base path. Vite sets BASE_URL to '/' for local builds and
// to '/app/com.ictrek.v-lens/' for the VOS package.
export const appBasePath = import.meta.env.BASE_URL.replace(/\/$/, '');

const api = axios.create({
  baseURL: `${appBasePath}/api`,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Attach the current VOS identity. Outside the VOS portal this resolves to null
// immediately, so local development keeps working unchanged.
api.interceptors.request.use(async (config) => {
  const token = await getVOSAccessToken();
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Health check
export const healthCheck = async () => {
  const response = await api.get('/health');
  return response.data;
};

// Progress of the one-time GPU OCR model download, shown on first login
export const getOcrModelStatus = async (): Promise<OcrModelStatus> => {
  const response = await api.get('/ocr/model-status');
  return response.data;
};

export const getOcrModelCards = async (): Promise<OcrModelCard[]> => {
  const response = await api.get('/ocr/models');
  return response.data.models;
};

export const preparePrimaryOcrModel = async (): Promise<OcrModelStatus> => {
  const response = await api.post('/ocr/model/prepare');
  return response.data;
};

// Upload invoices
export const uploadInvoices = async (files: File[]): Promise<UploadResponse[]> => {
  const formData = new FormData();
  files.forEach((file) => {
    formData.append('files', file);
  });

  const response = await api.post('/invoices/upload', formData, {
    headers: {
      'Content-Type': 'multipart/form-data',
    },
  });
  return response.data;
};

// List invoices
export interface ListParams {
  page?: number;
  page_size?: number;
  q?: string;
  status?: string;
  status_group?: string;
  owner?: string;
  buyer_name?: string;
  category?: string;
  duplicate_only?: boolean;
  start_date?: string;
  end_date?: string;
  date_from?: string;
  date_to?: string;
}

export const listInvoices = async (params: ListParams = {}): Promise<InvoiceListResponse> => {
  const response = await api.get('/invoices', { params });
  return response.data;
};

// Get invoice detail
export const getInvoice = async (id: number): Promise<InvoiceDetail> => {
  const response = await api.get(`/invoices/${id}`);
  return response.data;
};

// Get invoice file URL (inline preview by default; pass { download: true } for attachment)
export const getInvoiceFileUrl = (
  id: number,
  options?: { inline?: boolean; download?: boolean }
): string => {
  if (options?.download) {
    return `${appBasePath}/api/invoices/${id}/file?download=1`;
  }
  return `${appBasePath}/api/invoices/${id}/file?inline=1`;
};

// Update invoice (PUT)
export const updateInvoice = async (
  id: number,
  data: Partial<Invoice>
): Promise<Invoice> => {
  const response = await api.put(`/invoices/${id}`, data);
  return response.data;
};

// Patch invoice (PATCH)
export const patchInvoice = async (
  id: number,
  data: Partial<Invoice>
): Promise<Invoice> => {
  const response = await api.patch(`/invoices/${id}`, data);
  return response.data;
};

// Demo seed helpers
export const seedDemoInvoices = async (): Promise<{
  seeded: boolean;
  count: number;
  invoice_ids: number[];
  message: string;
}> => {
  const response = await api.post('/invoices/demo-seed');
  return response.data;
};

export const clearDemoInvoices = async (): Promise<{
  deleted_count: number;
  message: string;
}> => {
  const response = await api.delete('/invoices/demo-seed');
  return response.data;
};

// Batch update
export const batchUpdateInvoices = async (
  invoiceIds: number[],
  status?: string,
  owner?: string
): Promise<{ message: string; updated_count: number }> => {
  const response = await api.post('/invoices/batch-update', {
    invoice_ids: invoiceIds,
    status,
    owner,
  });
  return response.data;
};

// Delete invoice
export const deleteInvoice = async (id: number): Promise<void> => {
  await api.delete(`/invoices/${id}`);
};

// Batch delete invoices
export const batchDeleteInvoices = async (
  invoiceIds: number[]
): Promise<{ message: string; deleted_count: number }> => {
  const response = await api.post('/invoices/batch-delete', {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

// Get statistics (backward-compatible signature)
export const getStatistics = async (
  invoiceIds?: number[],
  status?: string,
  owner?: string
): Promise<Statistics> => {
  const params: Record<string, string> = {};
  if (invoiceIds && invoiceIds.length > 0) {
    params.invoice_ids = invoiceIds.join(',');
  }
  if (status) {
    params.status = status;
  }
  if (owner) {
    params.owner = owner;
  }

  const response = await api.get('/invoices/statistics', { params });
  return response.data;
};

// Get full filtered statistics
export const getFilteredStatistics = async (
  params: Omit<ListParams, 'page' | 'page_size'> & { invoice_ids?: number[] } = {}
): Promise<Statistics> => {
  const query: Record<string, string | boolean> = {};
  if (params.invoice_ids && params.invoice_ids.length > 0) {
    query.invoice_ids = params.invoice_ids.join(',');
  }
  if (params.q) query.q = params.q;
  if (params.status) query.status = params.status;
  if (params.status_group) query.status_group = params.status_group;
  if (params.owner) query.owner = params.owner;
  if (params.buyer_name) query.buyer_name = params.buyer_name;
  if (params.category) query.category = params.category;
  if (params.duplicate_only) query.duplicate_only = true;
  if (params.start_date) query.start_date = params.start_date;
  if (params.end_date) query.end_date = params.end_date;

  const response = await api.get('/invoices/statistics', { params: query });
  return response.data;
};

// Resolve parsing diff
export const resolveDiff = async (
  invoiceId: number,
  diffId: number,
  source: 'ocr' | 'llm' | 'custom',
  customValue?: string
): Promise<{ message: string; field_name: string; final_value: string; all_resolved: boolean }> => {
  const response = await api.post(`/invoices/${invoiceId}/diffs/${diffId}/resolve`, {
    source,
    custom_value: customValue,
  });
  return response.data;
};

// Confirm invoice
export const confirmInvoice = async (
  invoiceId: number
): Promise<{ message: string; resolved_count: number }> => {
  const response = await api.post(`/invoices/${invoiceId}/confirm`);
  return response.data;
};

// Invoice field proofreading history, undo and restore-original
export const getInvoiceHistory = async (
  invoiceId: number
): Promise<InvoiceFieldHistory[]> => {
  const response = await api.get(`/invoices/${invoiceId}/history`);
  return response.data;
};

export const undoLastInvoiceChange = async (
  invoiceId: number
): Promise<{ message: string; history_id: number; field_name: string; field_value: string | null }> => {
  const response = await api.post(`/invoices/${invoiceId}/undo`);
  return response.data;
};

export const undoInvoiceHistory = async (
  invoiceId: number,
  historyId: number
): Promise<{ message: string; history_id: number; field_name: string; field_value: string | null }> => {
  const response = await api.post(`/invoices/${invoiceId}/history/${historyId}/undo`);
  return response.data;
};

export const restoreOriginalRecognition = async (
  invoiceId: number
): Promise<{ message: string; changed_fields: string[]; changed_count: number }> => {
  const response = await api.post(`/invoices/${invoiceId}/restore-original`);
  return response.data;
};

export const deleteInvoiceHistory = async (
  invoiceId: number,
  historyIds: number[]
): Promise<{ message: string; deleted_count: number; deleted_ids: number[] }> => {
  const response = await api.post(`/invoices/${invoiceId}/history/delete`, {
    history_ids: historyIds,
  });
  return response.data;
};

// Re-process invoice (run OCR/LLM again); the payload pins Auto or one model
export const reprocessInvoice = async (
  invoiceId: number,
  selection?: OcrRequestPayload,
): Promise<{ message: string; invoice_id: number; ocr_node?: string | null }> => {
  const response = await api.post(`/invoices/${invoiceId}/process`, {
    ocr_mode: selection?.ocr_mode || '',
    ocr_model: selection?.ocr_model || '',
    ocr_node: selection?.ocr_node || '',
  });
  return response.data;
};

// Batch reprocess invoices (clear old results and re-run OCR/LLM)
export const batchReprocessInvoices = async (
  invoiceIds: number[],
  selection?: OcrRequestPayload,
): Promise<{ message: string; count: number }> => {
  const response = await api.post('/invoices/batch-reprocess', {
    invoice_ids: invoiceIds,
    ocr_mode: selection?.ocr_mode || '',
    ocr_model: selection?.ocr_model || '',
    ocr_node: selection?.ocr_node || '',
  });
  return response.data;
};

// Running OCR worker nodes for per-invoice selection (user-level)
export const listAvailableOcrNodes = async (): Promise<AvailableOcrNode[]> => {
  const response = await api.get('/nodes/available');
  return response.data.nodes ?? [];
};

// Local Auto routing: installed models, roles and the current choice.
export const getAutoOcrStatus = async (): Promise<AutoOcrStatus> => {
  const response = await api.get('/ocr/auto');
  return response.data;
};

// LLM Configuration APIs

export const getLLMStatus = async (): Promise<LLMStatusResponse> => {
  const response = await api.get('/settings/llm/status');
  return response.data;
};

export const getVSchedulerModels = async (): Promise<VSchedulerModelsResponse> => {
  const response = await api.get('/settings/v-scheduler/models');
  return response.data;
};

export const configureLLM = async (
  config: LLMConfigRequest,
  configToken?: string
): Promise<LLMConfigResponse> => {
  const response = await api.post('/settings/llm/configure', config, {
    headers: configToken ? { 'X-LLM-Config-Token': configToken } : undefined,
  });
  return response.data;
};

export const disableLLM = async (configToken?: string): Promise<LLMConfigResponse> => {
  const response = await api.post(
    '/settings/llm/disable',
    {},
    {
      headers: configToken ? { 'X-LLM-Config-Token': configToken } : undefined,
    }
  );
  return response.data;
};

export const testLLMConnection = async (): Promise<LLMTestResponse> => {
  const response = await api.post('/settings/llm/test');
  return response.data;
};

export const testLLMConfig = async (
  config: LLMConfigTestRequest,
  configToken?: string
): Promise<{ success: boolean; message: string; response_time_ms?: number }> => {
  const response = await api.post('/settings/llm/test-config', config, {
    headers: configToken ? { 'X-LLM-Config-Token': configToken } : undefined,
  });
  return response.data;
};

export const getAvailableModels = async (
  provider?: string,
  visionOnly: boolean = false
): Promise<ModelsResponse> => {
  const params: Record<string, string | boolean> = {};
  if (provider) {
    params.provider = provider;
  }
  if (visionOnly) {
    params.vision_only = true;
  }
  const response = await api.get('/settings/models', { params });
  return response.data;
};

// Reimbursement Sets APIs

export class ReimbursementExportError extends Error {
  status: number;
  code?: string;
  issues: CheckIssue[];

  constructor(message: string, status: number, code?: string, issues: CheckIssue[] = []) {
    super(message);
    this.name = 'ReimbursementExportError';
    this.status = status;
    this.code = code;
    this.issues = issues;
  }
}

export const extractApiErrorMessage = (error: unknown, fallback: string): string => {
  if (axios.isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    if (typeof detail === 'string' && detail.trim()) {
      return detail;
    }
    if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
      return detail.message;
    }
  }
  if (error instanceof Error && error.message) {
    return error.message;
  }
  return fallback;
};

export const listReimbursementSets = async (): Promise<ReimbursementSetSummary[]> => {
  const response = await api.get('/reimbursement-sets');
  return response.data;
};

export const createReimbursementSet = async (payload: {
  name: string;
  description?: string;
  invoice_ids?: number[];
}): Promise<ReimbursementSetDetail> => {
  const response = await api.post('/reimbursement-sets', payload);
  return response.data;
};

export const getReimbursementSet = async (id: number): Promise<ReimbursementSetDetail> => {
  const response = await api.get(`/reimbursement-sets/${id}`);
  return response.data;
};

export const updateReimbursementSet = async (
  id: number,
  payload: { name?: string; description?: string | null }
): Promise<ReimbursementSetSummary> => {
  const response = await api.patch(`/reimbursement-sets/${id}`, payload);
  return response.data;
};

export const deleteReimbursementSet = async (id: number): Promise<void> => {
  await api.delete(`/reimbursement-sets/${id}`);
};

export const addItemsToReimbursementSet = async (
  id: number,
  invoiceIds: number[]
): Promise<ReimbursementSetDetail> => {
  const response = await api.post(`/reimbursement-sets/${id}/items`, {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

export const removeItemFromReimbursementSet = async (
  id: number,
  invoiceId: number
): Promise<ReimbursementSetDetail> => {
  const response = await api.delete(`/reimbursement-sets/${id}/items/${invoiceId}`);
  return response.data;
};

export const reorderReimbursementSetItems = async (
  id: number,
  invoiceIds: number[]
): Promise<ReimbursementSetDetail> => {
  const response = await api.put(`/reimbursement-sets/${id}/items/order`, {
    invoice_ids: invoiceIds,
  });
  return response.data;
};

const _parseDownloadFilename = (disposition: string | undefined, fallback: string): string => {
  if (!disposition) return fallback;
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;\n]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim());
    } catch {
      return utf8Match[1].trim();
    }
  }
  const plainMatch = disposition.match(/filename="?([^";\n]+)"?/i);
  if (plainMatch?.[1]) {
    return plainMatch[1].trim();
  }
  return fallback;
};

export const exportReimbursementSet = async (
  id: number,
  format: 'excel' | 'pdf' | 'zip',
  setName?: string
): Promise<string> => {
  const extMap: Record<'excel' | 'pdf' | 'zip', string> = {
    excel: 'xlsx',
    pdf: 'pdf',
    zip: 'zip',
  };
  const fallbackName = `${setName || `reimbursement_set_${id}`}.${extMap[format]}`;

  try {
    const response = await api.get(`/reimbursement-sets/${id}/export/${format}`, {
      responseType: 'blob',
    });
    const filename = _parseDownloadFilename(response.headers['content-disposition'], fallbackName);
    const blob = response.data instanceof Blob ? response.data : new Blob([response.data]);
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => {
      window.URL.revokeObjectURL(url);
    }, 1000);
    return filename;
  } catch (error) {
    if (axios.isAxiosError(error) && error.response) {
      const status = error.response.status;
      const data = error.response.data;
      let messageText = `导出失败（HTTP ${status}）`;
      let code: string | undefined;
      let issues: CheckIssue[] = [];

      if (data instanceof Blob) {
        try {
          const text = await data.text();
          const parsed = JSON.parse(text);
          const detail = parsed?.detail;
          if (typeof detail === 'string') {
            messageText = detail;
          } else if (detail && typeof detail === 'object') {
            if (typeof detail.message === 'string') messageText = detail.message;
            if (typeof detail.code === 'string') code = detail.code;
            if (Array.isArray(detail.issues)) issues = detail.issues;
          }
        } catch {
          // Non-JSON error body; keep fallback status message
        }
      } else if (data?.detail) {
        const detail = data.detail;
        if (typeof detail === 'string') {
          messageText = detail;
        } else if (typeof detail === 'object') {
          if (typeof detail.message === 'string') messageText = detail.message;
          if (typeof detail.code === 'string') code = detail.code;
          if (Array.isArray(detail.issues)) issues = detail.issues;
        }
      }

      throw new ReimbursementExportError(messageText, status, code, issues);
    }
    throw new ReimbursementExportError('导出失败，请检查网络连接后重试', 0);
  }
};

const _asBlob = (data: unknown): Blob =>
  data instanceof Blob ? data : new Blob([data as BlobPart]);

/**
 * Fetch an invoice file with the VOS bearer token and return an object URL.
 * Needed because <iframe>/<img>/window.open cannot attach Authorization headers.
 */
export const fetchInvoiceFileObjectUrl = async (
  id: number,
  mode: 'inline' | 'download',
): Promise<string> => {
  const response = await api.get(`/invoices/${id}/file`, {
    params: mode === 'download' ? { download: 1 } : { inline: 1 },
    responseType: 'blob',
  });
  return URL.createObjectURL(_asBlob(response.data));
};

export const exportInvoicesFile = async (
  format: 'excel' | 'csv',
  params: Record<string, string>,
): Promise<void> => {
  const response = await api.get(`/invoices/export/${format}`, {
    params,
    responseType: 'blob',
  });
  const filename = _parseDownloadFilename(
    response.headers['content-disposition'],
    `invoices.${format === 'excel' ? 'xlsx' : 'csv'}`,
  );
  const url = URL.createObjectURL(_asBlob(response.data));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
};

// ---------------------------------------------------------------------------
// 报销单模板与模板化导出（docs/REIMBURSEMENT_TEMPLATE_DESIGN.md §8）
// ---------------------------------------------------------------------------

const _triggerBlobDownload = (
  response: { headers: unknown; data: unknown },
  fallbackName: string,
): string => {
  const headers = response.headers as Record<string, unknown> | undefined;
  const disposition = headers?.['content-disposition'];
  const filename = _parseDownloadFilename(
    typeof disposition === 'string' ? disposition : undefined,
    fallbackName,
  );
  const url = URL.createObjectURL(_asBlob(response.data));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
};

/** 模板列表 + 默认表头（生成报销单弹窗的初始化数据） */
export const getFormOptions = async (setId: number): Promise<FormOptionsResponse> => {
  const response = await api.get(`/reimbursement-sets/${setId}/form-options`);
  return response.data;
};

/** 预览（不生成文件），返回行 + 校验问题 + 合计 */
export const previewFormExport = async (
  setId: number,
  payload: FormPreviewPayload,
): Promise<FormPreviewResponse> => {
  const response = await api.post(`/reimbursement-sets/${setId}/form-preview`, payload);
  return response.data;
};

/** 生成报销单文件并落导出记录 */
export const createFormExport = async (
  setId: number,
  payload: FormExportPayload,
): Promise<FormExportCreated> => {
  const response = await api.post(`/reimbursement-sets/${setId}/form-export`, payload);
  return response.data;
};

export const listFormExports = async (setId: number): Promise<FormExportRecord[]> => {
  const response = await api.get(`/reimbursement-sets/${setId}/form-exports`);
  return response.data;
};

export const downloadFormExportFile = async (
  setId: number,
  exportId: number,
  fallbackName: string,
): Promise<string> => {
  const response = await api.get(`/reimbursement-sets/${setId}/form-exports/${exportId}/file`, {
    responseType: 'blob',
  });
  return _triggerBlobDownload(response, fallbackName);
};

export const deleteFormExport = async (setId: number, exportId: number): Promise<void> => {
  await api.delete(`/reimbursement-sets/${setId}/form-exports/${exportId}`);
};

/** 下载空白模板（清空示例数据，不含任何发票信息） */
export const downloadBlankTemplate = async (
  templateId: number,
  fallbackName: string,
): Promise<string> => {
  const response = await api.get(`/reimbursement-templates/${templateId}/file`, {
    params: { blank: true },
    responseType: 'blob',
  });
  return _triggerBlobDownload(response, fallbackName);
};

// 模板管理（管理员）

export const listReimbursementTemplates = async (): Promise<FormOptionsResponse['templates']> => {
  // 管理端需要看到本租户草稿（发布入口在草稿行上）；后端按租户隔离草稿。
  const response = await api.get('/reimbursement-templates', { params: { include_drafts: 1 } });
  return response.data;
};

export const uploadReimbursementTemplate = async (input: {
  file: File;
  name: string;
  version?: string;
  mapping?: TemplateMapping | null;
}): Promise<TemplateCreateResponse> => {
  const form = new FormData();
  form.append('file', input.file);
  form.append('name', input.name);
  if (input.version) form.append('version', input.version);
  if (input.mapping) form.append('mapping_json', JSON.stringify(input.mapping));
  const response = await api.post('/reimbursement-templates', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 120_000,
  });
  return response.data;
};

/** LLM 一次性识别映射草稿（不入库，仅供确认） */
export const recognizeTemplateMapping = async (
  file: File,
): Promise<TemplateRecognizeResponse> => {
  const form = new FormData();
  form.append('file', file);
  const response = await api.post('/reimbursement-templates/recognize', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 180_000,
  });
  return response.data;
};

export const confirmTemplateMapping = async (
  templateId: number,
  mapping: TemplateMapping,
  publish = false,
): Promise<TemplateCreateResponse> => {
  const response = await api.post(`/reimbursement-templates/${templateId}/mapping`, {
    mapping,
    publish,
  });
  return response.data;
};

export const publishReimbursementTemplate = async (templateId: number): Promise<void> => {
  await api.post(`/reimbursement-templates/${templateId}/publish`);
};

export const disableReimbursementTemplate = async (templateId: number): Promise<void> => {
  await api.post(`/reimbursement-templates/${templateId}/disable`);
};

export const extractDocument = async (
  file: File,
  outputs: DocumentOutput[],
  ocrNode?: string,
): Promise<DocumentResult> => {
  const form = new FormData();
  form.append('file', file);
  form.append('outputs', outputs.join(','));
  if (ocrNode) form.append('ocr_node', ocrNode);
  const response = await api.post('/documents/extract', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 300_000,
  });
  return response.data;
};

export const previewDocumentPage = async (
  file: File,
  page: number,
): Promise<Blob> => {
  const form = new FormData();
  form.append('file', file);
  form.append('page', String(page));
  form.append('dpi', '120');
  const response = await api.post('/documents/preview', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    responseType: 'blob',
    timeout: 60_000,
  });
  return _asBlob(response.data);
};

export const polishDocumentText = async (
  text: string,
  mode: 'clean' = 'clean',
): Promise<PolishResult> => {
  const response = await api.post(
    '/documents/polish',
    { text, mode },
    { timeout: 180_000 },
  );
  return response.data;
};

// Node management (admin only)
export const getNodeAdminMe = async (): Promise<AuthMe> => {
  const response = await api.get('/nodes/me');
  return response.data;
};

export const getNodesOverview = async (): Promise<NodesOverview> => {
  const response = await api.get('/nodes/overview');
  return response.data;
};

export const deployWorkerNode = async (
  payload: DeployWorkerRequest,
): Promise<{ id: string; state: string }> => {
  const response = await api.post('/nodes/deployments', payload, {
    timeout: 60_000,
  });
  return response.data;
};

export const selectDefaultOcrNode = async (deploymentId: string): Promise<void> => {
  await api.put('/nodes/ocr-selection', { deployment_id: deploymentId }, { timeout: 60_000 });
};

export const deleteWorkerNode = async (deploymentId: string): Promise<void> => {
  await api.delete(`/nodes/deployments/${encodeURIComponent(deploymentId)}`, {
    timeout: 60_000,
  });
};

export const prepareWorkerWeights = async (deploymentId: string): Promise<{ pushed: boolean; model_ready: boolean }> => {
  const response = await api.post(`/nodes/deployments/${encodeURIComponent(deploymentId)}/weights`, undefined, { timeout: 900_000 });
  return response.data;
};

export const checkWorkerNodeHealth = async (
  deploymentId: string,
): Promise<import('../types/nodes').OcrWorkerHealth> => {
  const response = await api.get(
    `/nodes/deployments/${encodeURIComponent(deploymentId)}/health`,
    { timeout: 15_000 },
  );
  return response.data;
};

export const stopWorkerNode = async (
  deploymentId: string,
): Promise<{ id: string; state: string }> => {
  const response = await api.post(
    `/nodes/deployments/${encodeURIComponent(deploymentId)}/stop`,
    {},
    { timeout: 60_000 },
  );
  return response.data;
};

export const startWorkerNode = async (
  deploymentId: string,
): Promise<{ id: string; state: string }> => {
  const response = await api.post(
    `/nodes/deployments/${encodeURIComponent(deploymentId)}/start`,
    {},
    { timeout: 60_000 },
  );
  return response.data;
};

export const getOcrNodeOptions = async (): Promise<OcrNodesResponse> => {
  const response = await api.get('/nodes/ocr-options');
  return response.data;
};

export const setOcrNodeSelection = async (
  deploymentId: string,
): Promise<{ deployment_id: string; model_id: string }> => {
  const response = await api.put('/nodes/ocr-selection', {
    deployment_id: deploymentId,
  });
  return response.data;
};

export default api;

export const getManagedOcrTargets = async (): Promise<import('../types/nodes').ManagedOcrTarget[]> => {
  const response = await api.get('/ocr/managed/targets');
  return response.data.targets;
};

export const prepareManagedOcr = async (
  nodeId: string,
  modelId: string,
  method?: 'nfs' | 'ssh' | 'download',
): Promise<void> => {
  await api.post(
    `/ocr/managed/${encodeURIComponent(nodeId)}/${encodeURIComponent(modelId)}/prepare`,
    undefined,
    method ? { params: { method } } : undefined,
  );
};

export const ensureManagedOcrRuntime = async (nodeId: string, mode: 'managed' | 'existing'): Promise<void> => {
  await api.put(`/ocr/managed/${encodeURIComponent(nodeId)}/runtime`, undefined, { params: { mode } });
};
