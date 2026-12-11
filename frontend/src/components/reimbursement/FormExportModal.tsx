import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AutoComplete,
  Button,
  Checkbox,
  DatePicker,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Spin,
  Table,
  Tooltip,
  message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { CaretDownOutlined, QuestionCircleOutlined } from '@ant-design/icons';
import dayjs, { Dayjs } from 'dayjs';
import {
  createFormExport,
  downloadFormExportFile,
  extractApiErrorMessage,
  getFormOptions,
  previewFormExport,
} from '../../services/api';
import type {
  FormIssue,
  FormOptionsResponse,
  FormPreviewResponse,
  FormRowOverride,
  FormTemplateSummary,
} from '../../types/reimbursementForm';
import type { ReimbursementSetDetail } from '../../types/invoice';
import styles from './FormExportModal.module.css';

const CATEGORY_OPTIONS = ['研发', '生产制造', '销售', '管理'].map((c) => ({ label: c, value: c }));

/** 建议项 + 可自由输入的下拉框：点击箭头展开建议列表，也可直接键入任意值 */
export function FreeEntryAutoComplete({
  value,
  onChange,
  options,
  placeholder,
  small,
}: {
  value?: string | null;
  onChange?: (v: string | null) => void;
  options: { label: string; value: string }[];
  placeholder?: string;
  small?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const trimmed = value?.trim();
  const mergedOptions =
    trimmed && !options.some((o) => o.value === trimmed)
      ? [{ label: `自定义：${trimmed}`, value: trimmed }, ...options]
      : options;
  const suffix = (
    <CaretDownOutlined
      style={{ color: '#bfbfbf', cursor: 'pointer' }}
      onMouseDown={(e) => e.preventDefault()}
      onClick={() => setOpen((o) => !o)}
    />
  );
  return (
    <AutoComplete
      style={{ width: '100%' }}
      value={value ?? ''}
      onChange={(v: string) => onChange?.(v || null)}
      options={mergedOptions}
      placeholder={placeholder}
      defaultActiveFirstOption={false}
      open={open}
      onOpenChange={setOpen}
      onFocus={() => setOpen(true)}
      onBlur={() => setOpen(false)}
      filterOption={(input, option) =>
        (option?.value ?? '').toString().toLowerCase().includes(input.toLowerCase())
      }
    >
      <Input size={small ? 'small' : 'middle'} suffix={suffix} />
    </AutoComplete>
  );
}

const formatAmount = (val: number | null | undefined): string => {
  if (val == null) return '-';
  return '¥' + val.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
};

interface FormExportModalProps {
  open: boolean;
  set: ReimbursementSetDetail | null;
  onClose: () => void;
  onExported: () => void;
}

interface RowEditState {
  summary?: string | null;
  subject?: string | null;
  project?: string | null;
  amount?: number | null;
}

function FormExportModal({ open, set, onClose, onExported }: FormExportModalProps) {
  const [form] = Form.useForm();
  const [options, setOptions] = useState<FormOptionsResponse | null>(null);
  const [optionsLoading, setOptionsLoading] = useState(false);
  const [optionsError, setOptionsError] = useState<string | null>(null);
  const [templateId, setTemplateId] = useState<number | null>(null);
  const [preview, setPreview] = useState<FormPreviewResponse | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [edits, setEdits] = useState<Record<number, RowEditState>>({});
  const [headerVersion, setHeaderVersion] = useState(0);
  const [allowWarnings, setAllowWarnings] = useState(false);
  const [exporting, setExporting] = useState(false);
  const previewSeq = useRef(0);

  const templates: FormTemplateSummary[] = options?.templates ?? [];
  const activeTemplate = templates.find((t) => t.id === templateId) ?? null;
  const hasError = (preview?.issues ?? []).some((i) => i.level === 'error');
  const warnings = (preview?.issues ?? []).filter((i) => i.level === 'warning');

  const buildHeaderPayload = useCallback(() => {
    const values = form.getFieldsValue(true);
    const asText = (v: unknown) => {
      const s = typeof v === 'string' ? v.trim() : '';
      return s || undefined;
    };
    return {
      department: asText(values.department),
      category: asText(values.category),
      applicant: asText(values.applicant),
      filler: asText(values.filler),
      project: asText(values.project),
      loan: typeof values.loan === 'number' ? values.loan : undefined,
      pages_count: typeof values.pages_count === 'number' ? values.pages_count : undefined,
      fill_date:
        values.fill_date && typeof values.fill_date === 'object' && 'format' in values.fill_date
          ? (values.fill_date as Dayjs).format('YYYY-MM-DD')
          : undefined,
    };
  }, [form]);

  // 弹窗打开：拉模板列表 + 默认表头
  useEffect(() => {
    if (!open || !set) return;
    setOptions(null);
    setOptionsError(null);
    setPreview(null);
    setEdits({});
    setTemplateId(null);
    setAllowWarnings(false);
    setOptionsLoading(true);
    getFormOptions(set.id)
      .then((data) => {
        setOptions(data);
        const preferred = data.templates.find((t) => t.is_default) ?? data.templates[0] ?? null;
        setTemplateId(preferred ? preferred.id : null);
        const dh = data.header_defaults ?? data.default_header ?? {};
        form.setFieldsValue({
          department: dh.department ?? '',
          category: dh.category ?? undefined,
          applicant: dh.applicant ?? '',
          filler: dh.filler ?? dh.applicant ?? '',
          project: dh.project ?? set.description ?? '',
          loan: dh.loan ?? 0,
          pages_count: dh.pages_count ?? undefined,
          fill_date: dh.fill_date ? dayjs(dh.fill_date) : dayjs(),
        });
        setHeaderVersion((v) => v + 1);
      })
      .catch((error) => {
        setOptionsError(extractApiErrorMessage(error, '模板配置加载失败，请联系管理员'));
      })
      .finally(() => setOptionsLoading(false));
  }, [open, set, form]);

  // 表头/模板/行覆盖变化 → 防抖自动重新预览（预览与导出共用后端组装逻辑）
  useEffect(() => {
    if (!open || !set || templateId == null) return;
    const seq = ++previewSeq.current;
    const timer = window.setTimeout(async () => {
      setPreviewing(true);
      try {
        const rows: FormRowOverride[] = Object.entries(edits).map(([inv, e]) => ({
          invoice_id: Number(inv),
          summary: e.summary ?? undefined,
          subject: e.subject ?? undefined,
          project: e.project ?? undefined,
          amount: e.amount ?? undefined,
        }));
        const data = await previewFormExport(set.id, {
          template_id: templateId,
          header: buildHeaderPayload(),
          rows,
        });
        if (seq === previewSeq.current) setPreview(data);
      } catch (error) {
        if (seq === previewSeq.current) {
          setPreview(null);
          message.error(extractApiErrorMessage(error, '预览失败'));
        }
      } finally {
        if (seq === previewSeq.current) setPreviewing(false);
      }
    }, 500);
    return () => window.clearTimeout(timer);
  }, [open, set, templateId, edits, headerVersion, buildHeaderPayload]);

  const setEdit = (invoiceId: number, patch: RowEditState) => {
    setEdits((prev) => ({ ...prev, [invoiceId]: { ...prev[invoiceId], ...patch } }));
  };

  const handleDownload = async () => {
    if (!set || templateId == null) return;
    try {
      await form.validateFields();
    } catch {
      return;
    }
    setExporting(true);
    try {
      const rows: FormRowOverride[] = Object.entries(edits).map(([inv, e]) => ({
        invoice_id: Number(inv),
        summary: e.summary ?? undefined,
        subject: e.subject ?? undefined,
        project: e.project ?? undefined,
        amount: e.amount ?? undefined,
      }));
      const created = await createFormExport(set.id, {
        template_id: templateId,
        header: buildHeaderPayload(),
        rows,
        allow_warnings: allowWarnings,
      });
      const filename = await downloadFormExportFile(set.id, created.export_id, created.file_name);
      message.success(`报销单已生成：${filename}`);
      onExported();
      onClose();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '生成报销单失败'));
    } finally {
      setExporting(false);
    }
  };

  const columns: ColumnsType<FormPreviewResponse['rows'][number]> = useMemo(
    () => [
      { title: '#', dataIndex: 'seq', width: 40 },
      {
        title: '日期',
        dataIndex: 'date',
        width: 78,
        render: (v: string | null) => <span className={styles.mutedCell}>{v || '-'}</span>,
      },
      {
        title: '报销人',
        dataIndex: 'applicant',
        width: 88,
        ellipsis: true,
        render: (v: string | null) => <span className={styles.mutedCell}>{v || '-'}</span>,
      },
      {
        title: '摘要',
        dataIndex: 'summary',
        render: (_: unknown, row) => (
          <Input
            size="small"
            variant="borderless"
            placeholder={row.summary || '填写摘要'}
            value={edits[row.invoice_id]?.summary ?? ''}
            onChange={(e) => setEdit(row.invoice_id, { summary: e.target.value || null })}
          />
        ),
      },
      {
        title: (
          <span>
            科目
            <Tooltip title="可选模板科目，也支持自定义：直接输入即可">
              <QuestionCircleOutlined style={{ marginLeft: 4, color: '#bfbfbf' }} />
            </Tooltip>
          </span>
        ),
        dataIndex: 'subject',
        width: 150,
        render: (_: unknown, row) => (
          <FreeEntryAutoComplete
            small
            options={(activeTemplate?.subjects ?? []).map((s) => ({ label: s, value: s }))}
            placeholder="选择科目，或输入自定义"
            value={edits[row.invoice_id]?.subject !== undefined
              ? edits[row.invoice_id]?.subject
              : row.subject ?? undefined}
            onChange={(v) => setEdit(row.invoice_id, { subject: v })}
          />
        ),
      },
      {
        title: '金额',
        dataIndex: 'amount',
        width: 118,
        align: 'right',
        render: (_: unknown, row) => (
          <InputNumber
            size="small"
            variant="borderless"
            style={{ width: '100%', textAlign: 'right' }}
            min={0}
            precision={2}
            value={edits[row.invoice_id]?.amount ?? row.amount ?? null}
            onChange={(v) => setEdit(row.invoice_id, { amount: typeof v === 'number' ? v : null })}
          />
        ),
      },
      {
        title: '含税额',
        dataIndex: 'tax',
        width: 92,
        align: 'right',
        render: (v: number | null) =>
          v ? <span className="tabular">{formatAmount(v)}</span> : <span className={styles.mutedCell}>-</span>,
      },
      {
        title: '项目',
        dataIndex: 'project',
        width: 128,
        render: (_: unknown, row) => (
          <Input
            size="small"
            variant="borderless"
            placeholder={row.project || '可选'}
            value={edits[row.invoice_id]?.project ?? ''}
            onChange={(e) => setEdit(row.invoice_id, { project: e.target.value || null })}
          />
        ),
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [edits, activeTemplate],
  );

  const renderIssues = () => {
    if (!preview) return null;
    const errors = preview.issues.filter((i: FormIssue) => i.level === 'error');
    if (errors.length > 0) {
      return (
        <div className={`${styles.issuesBlock} ${styles.issuesBlockErrors}`}>
          {errors.length} 项阻断，修正后才能下载报销单
          <ul className={styles.issuesList}>
            {errors.map((i, idx) => (
              <li key={`${i.code}-${idx}`}>
                <span className={styles.issueCode}>{i.code}</span>
                {i.message}
              </li>
            ))}
          </ul>
        </div>
      );
    }
    if (warnings.length > 0) {
      return (
        <div className={`${styles.issuesBlock} ${styles.issuesBlockWarnings}`}>
          {warnings.length} 项预警，核对后可继续导出
          <ul className={styles.issuesList}>
            {warnings.map((i, idx) => (
              <li key={`${i.code}-${idx}`}>
                <span className={styles.issueCode}>{i.code}</span>
                {i.message}
              </li>
            ))}
          </ul>
          <Checkbox
            className={styles.warnConfirm}
            checked={allowWarnings}
            onChange={(e) => setAllowWarnings(e.target.checked)}
          >
            我已确认上述预警，继续导出
          </Checkbox>
        </div>
      );
    }
    return <div className={styles.okBlock}>校验通过，可直接下载报销单。</div>;
  };

  return (
    <Modal
      title="生成报销单"
      open={open}
      onCancel={onClose}
      width={920}
      destroyOnClose
      footer={
        templates.length === 0
          ? null
          : [
              <Button key="cancel" onClick={onClose}>
                取消
              </Button>,
              <Button
                key="download"
                type="primary"
                loading={exporting}
                disabled={!preview || hasError || (warnings.length > 0 && !allowWarnings)}
                onClick={handleDownload}
                data-testid="form-export-download-btn"
              >
                下载报销单
              </Button>,
            ]
      }
    >
      {optionsLoading ? (
        <div style={{ padding: '48px 0', textAlign: 'center' }}>
          <Spin />
        </div>
      ) : optionsError ? (
        <div className={`${styles.issuesBlock} ${styles.issuesBlockErrors}`}>{optionsError}</div>
      ) : templates.length === 0 ? (
        <div style={{ padding: '32px 0', textAlign: 'center', color: 'var(--text-muted)', fontSize: 13 }}>
          暂无可用报销单模板，请联系管理员上传并启用。
        </div>
      ) : (
        <div className={styles.wrap}>
          <div className={styles.section}>
            <div className={styles.sectionTitle}>
              模板
              <span className={styles.sectionMeta}>{activeTemplate?.version || ''}</span>
            </div>
            <Select
              style={{ width: 360 }}
              value={templateId ?? undefined}
              onChange={(v) => setTemplateId(v)}
              options={templates.map((t) => ({
                label: t.version ? `${t.name}（${t.version}）` : t.name,
                value: t.id,
              }))}
            />
          </div>

          <div className={styles.section}>
            <div className={styles.sectionTitle}>表头</div>
            <Form form={form} layout="vertical" onValuesChange={() => setHeaderVersion((v) => v + 1)}>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', columnGap: 12 }}>
                <Form.Item
                  name="department"
                  label="报销部门"
                  rules={[{ required: true, message: '请填写报销部门' }]}
                >
                  <Input placeholder="例如：研发一部" />
                </Form.Item>
                <Form.Item
                  name="category"
                  label="类别"
                  extra="支持自定义：不在列表中的类别直接输入即可"
                  rules={[{ required: true, message: '请选择类别' }]}
                >
                  <FreeEntryAutoComplete
                    options={CATEGORY_OPTIONS}
                    placeholder="选择类别，或输入自定义"
                  />
                </Form.Item>
                <Form.Item
                  name="applicant"
                  label="报销人"
                  rules={[{ required: true, message: '请填写报销人' }]}
                >
                  <Input placeholder="报销人姓名" />
                </Form.Item>
                <Form.Item
                  name="filler"
                  label="填单人"
                  rules={[{ required: true, message: '请填写填单人' }]}
                >
                  <Input placeholder="默认同报销人" />
                </Form.Item>
                <Form.Item name="project" label="项目编号/名称">
                  <Input placeholder="可选" />
                </Form.Item>
                <Form.Item name="loan" label="原借款">
                  <InputNumber style={{ width: '100%' }} min={0} precision={2} placeholder="0" />
                </Form.Item>
                <Form.Item
                  name="pages_count"
                  label="附件页数"
                  rules={[{ required: true, message: '请填写附件页数' }]}
                >
                  <InputNumber style={{ width: '100%' }} min={1} precision={0} />
                </Form.Item>
                <Form.Item
                  name="fill_date"
                  label="填单日期"
                  rules={[{ required: true, message: '请选择填单日期' }]}
                >
                  <DatePicker style={{ width: '100%' }} allowClear={false} />
                </Form.Item>
              </div>
            </Form>
          </div>

          <div className={styles.section}>
            <div className={styles.sectionTitle}>
              明细行
              <span className={styles.sectionMeta}>
                {preview ? `${preview.rows.length} 行` : '加载中…'}
                {previewing ? ' · 重新校验中' : ''}
              </span>
              <span className={styles.customHint}>科目、类别支持自定义：直接输入任意文字即可</span>
            </div>
            <Table
              rowKey="invoice_id"
              size="small"
              columns={columns}
              dataSource={preview?.rows ?? []}
              pagination={false}
              scroll={{ y: 280 }}
              locale={{ emptyText: '当前报销集暂无发票' }}
            />
            {preview && (
              <div className={styles.totalsRow}>
                <span>
                  合计金额 <b className="tabular">{formatAmount(preview.totals.amount)}</b>
                </span>
                <span>
                  税额 <b className="tabular">{formatAmount(preview.totals.tax)}</b>
                </span>
                <span>
                  原借款 <b className="tabular">{formatAmount(preview.totals.loan)}</b>
                </span>
                <span>
                  应退/补 <b className="tabular">{formatAmount(preview.totals.due)}</b>
                </span>
              </div>
            )}
          </div>

          {renderIssues()}
        </div>
      )}
    </Modal>
  );
}

export default FormExportModal;
