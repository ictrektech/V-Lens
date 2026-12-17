import { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Button,
  Collapse,
  Input,
  Modal,
  Popconfirm,
  Space,
  Upload,
  message,
} from 'antd';
import { UploadOutlined } from '@ant-design/icons';
import type { UploadFile } from 'antd/es/upload/interface';
import {
  disableReimbursementTemplate,
  downloadBlankTemplate,
  extractApiErrorMessage,
  listReimbursementTemplates,
  publishReimbursementTemplate,
  recognizeTemplateMapping,
  uploadReimbursementTemplate,
} from '../../services/api';
import {
  TEMPLATE_HEADER_FIELD_LABELS,
  TEMPLATE_ROW_COLUMN_LABELS,
  type TemplateMapping,
  type TemplateRecognizeResponse,
  type TemplateStatus,
} from '../../types/reimbursementForm';
import type { FormTemplateSummary } from '../../types/reimbursementForm';
import styles from './TemplateManageModal.module.css';

const STATUS_META: Record<TemplateStatus, { label: string }> = {
  draft: { label: '草稿' },
  published: { label: '已启用' },
  disabled: { label: '已停用' },
};

// 明细列按数据来源归类展示：发票里读得到 → 自动带出；读不到 → 人工填写
const AUTO_ROW_KEYS = ['date', 'applicant', 'amount', 'tax'];
const MANUAL_ROW_KEYS = ['summary', 'subject', 'project'];
const MANUAL_HEADER_KEYS = ['department', 'category', 'pages_text', 'loan', 'filler'];

const normalizeMapping = (raw: TemplateMapping): TemplateMapping => {
  const columns: Record<string, string> = {};
  for (const key of [...AUTO_ROW_KEYS, ...MANUAL_ROW_KEYS]) {
    const v = (raw.rows.columns[key] ?? '').trim().toUpperCase();
    if (v) columns[key] = v;
  }
  const header: Record<string, string> = {};
  for (const [key, coord] of Object.entries(raw.header)) {
    const v = (coord ?? '').trim().toUpperCase();
    if (v) header[key] = v;
  }
  const subjects = raw.subjects.map((s) => s.trim()).filter(Boolean);
  const subjectMapping: Record<string, string> = {};
  for (const [k, v] of Object.entries(raw.subject_mapping)) {
    if (k.trim() && v.trim() && subjects.includes(v.trim())) {
      subjectMapping[k.trim()] = v.trim();
    }
  }
  return {
    ...raw,
    sheet: raw.sheet.trim(),
    header,
    rows: {
      start: Math.max(1, Number(raw.rows.start) || 1),
      end: Math.max(Number(raw.rows.start) || 1, Number(raw.rows.end) || 1),
      columns,
    },
    readonly: raw.readonly.map((r) => r.trim().toUpperCase()).filter(Boolean),
    subjects,
    subject_mapping: subjectMapping,
    date_format: (raw.date_format || 'YYYY.M.D').trim(),
    page_text_template: raw.page_text_template?.trim() || null,
  };
};

interface TemplateManageModalProps {
  open: boolean;
  isAdmin?: boolean;
  onClose: () => void;
  onChanged: () => void;
}

function TemplateManageModal({ open, isAdmin = false, onClose, onChanged }: TemplateManageModalProps) {
  const [templates, setTemplates] = useState<FormTemplateSummary[]>([]);
  const [listLoading, setListLoading] = useState(false);
  const [file, setFile] = useState<UploadFile | null>(null);
  const [name, setName] = useState('');
  const [version, setVersion] = useState('');
  const [recognizing, setRecognizing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [mapping, setMapping] = useState<TemplateMapping | null>(null);
  const [mappingJsonText, setMappingJsonText] = useState('');
  const [recognizeWarnings, setRecognizeWarnings] = useState<string[]>([]);
  const [recognizeNotice, setRecognizeNotice] = useState<string | null>(null);

  const fetchTemplates = useCallback(async () => {
    setListLoading(true);
    try {
      const data = await listReimbursementTemplates();
      setTemplates(data);
    } catch (error) {
      message.error(extractApiErrorMessage(error, '模板列表加载失败'));
    } finally {
      setListLoading(false);
    }
  }, []);

  useEffect(() => {
    if (open) void fetchTemplates();
  }, [open, fetchTemplates]);

  const resetUpload = () => {
    setFile(null);
    setName('');
    setVersion('');
    setMapping(null);
    setMappingJsonText('');
    setRecognizeWarnings([]);
    setRecognizeNotice(null);
  };

  const handleRecognize = async () => {
    if (!file?.originFileObj) {
      message.warning('请先选择 .xlsx 模板文件');
      return;
    }
    setRecognizing(true);
    setRecognizeNotice(null);
    try {
      const result: TemplateRecognizeResponse = await recognizeTemplateMapping(file.originFileObj);
      const normalized = normalizeMapping(result.mapping);
      setMapping(normalized);
      setMappingJsonText(JSON.stringify(normalized, null, 2));
      setRecognizeWarnings(result.warnings ?? []);
      setRecognizeNotice('AI 已识别模板字段并归类，请确认下方清单后保存。');
      if (!name) setName(file.name.replace(/\.xlsx$/i, ''));
    } catch (error) {
      // 识别失败就老实报错，不再展开任何表单；需要手写映射时走高级入口
      message.error(extractApiErrorMessage(error, '识别失败'));
    } finally {
      setRecognizing(false);
    }
  };

  const applyMappingJson = () => {
    try {
      const parsed = JSON.parse(mappingJsonText) as TemplateMapping;
      const normalized = normalizeMapping(parsed);
      setMapping(normalized);
      setMappingJsonText(JSON.stringify(normalized, null, 2));
      message.success('映射 JSON 已应用');
    } catch {
      message.error('JSON 格式不合法，未应用');
    }
  };

  const handleSaveDraft = async () => {
    if (!file?.originFileObj) {
      message.warning('请先选择 .xlsx 模板文件');
      return;
    }
    if (!name.trim()) {
      message.warning('请填写模板名称');
      return;
    }
    setSaving(true);
    try {
      const created = await uploadReimbursementTemplate({
        file: file.originFileObj,
        name: name.trim(),
        version: version.trim() || undefined,
        mapping: mapping ? normalizeMapping(mapping) : null,
      });
      message.success(`模板「${created.name}」已保存为草稿，确认预览后可启用`);
      resetUpload();
      await fetchTemplates();
      onChanged();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '模板上传失败'));
    } finally {
      setSaving(false);
    }
  };

  const handlePublish = async (id: number) => {
    try {
      await publishReimbursementTemplate(id);
      message.success('模板已启用，导出时将默认使用该版本');
      await fetchTemplates();
      onChanged();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '启用失败'));
    }
  };

  const handleDisable = async (id: number) => {
    try {
      await disableReimbursementTemplate(id);
      message.success('模板已停用');
      await fetchTemplates();
      onChanged();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '停用失败'));
    }
  };

  const handleDownloadBlank = async (t: FormTemplateSummary) => {
    try {
      const filename = await downloadBlankTemplate(
        t.id,
        `${t.name}${t.version ? `_${t.version}` : ''}_空白模板.xlsx`,
      );
      message.success(`已下载：${filename}`);
    } catch (error) {
      message.error(extractApiErrorMessage(error, '空白模板下载失败'));
    }
  };

  const mappingValid =
    !!mapping &&
    mapping.sheet.trim() !== '' &&
    Object.keys(mapping.rows.columns).length >= 4 &&
    mapping.rows.end >= mapping.rows.start;

  return (
    <Modal
      title="报销单模板"
      open={open}
      onCancel={onClose}
      width={780}
      footer={null}
      destroyOnClose
    >
      <div className={styles.wrap}>
        <section className={styles.panel}>
          <div className={styles.panelHead}>
            <div>
              <div className={styles.panelTitle}>模板列表</div>
              <div className={styles.panelSub}>已启用模板对全员可用，草稿仅自己可见</div>
            </div>
            <span className={styles.countBadge}>{templates.length}</span>
          </div>
          {listLoading ? (
            <div className={styles.emptyState}>加载中…</div>
          ) : templates.length === 0 ? (
            <div className={styles.emptyState}>
              <div className={styles.emptyTitle}>还没有模板</div>
              <div className={styles.emptyDesc}>先在下方上传公司报销单 .xlsx 模板</div>
            </div>
          ) : (
            <div className={styles.templateList}>
              {templates.map((t) => (
                <div key={t.id} className={styles.templateRow} data-testid={`template-row-${t.id}`}>
                  <div className={styles.templateMain}>
                    <div className={styles.templateNameRow}>
                      <span className={styles.templateName}>{t.name}</span>
                      {t.version && <span className={styles.versionPill}>{t.version}</span>}
                    </div>
                    <div className={styles.templateMeta}>
                      <span className={`${styles.statusPill} ${styles[`status_${t.status}`]}`}>
                        {STATUS_META[t.status].label}
                      </span>
                      {t.is_default && <span className={styles.defaultPill}>默认</span>}
                      {t.status === 'draft' && !isAdmin && (
                        <span className={styles.selfOnlyHint}>仅自己可用</span>
                      )}
                    </div>
                  </div>
                  <Space size={6}>
                    {t.status === 'draft' && isAdmin && (
                      <Popconfirm
                        title="启用后所有用户导出时将默认使用该模板，确认启用？"
                        onConfirm={() => handlePublish(t.id)}
                        okText="启用"
                        cancelText="取消"
                      >
                        <Button size="small" type="primary">
                          启用
                        </Button>
                      </Popconfirm>
                    )}
                    {t.status === 'published' && (
                      <Popconfirm
                        title="停用后用户将无法选择该模板导出，确认？"
                        onConfirm={() => handleDisable(t.id)}
                        okText="停用"
                        cancelText="取消"
                      >
                        <Button size="small">停用</Button>
                      </Popconfirm>
                    )}
                    <Button size="small" onClick={() => handleDownloadBlank(t)}>
                      空白模板
                    </Button>
                  </Space>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className={styles.panel}>
          <div className={styles.panelHead}>
            <div>
              <div className={styles.panelTitle}>上传新模板</div>
              <div className={styles.panelSub}>
                模板需自带合计/大写公式；上传后为个人模板仅自己可用
                {isAdmin ? '，确认后可启用为全员共享' : ''}
              </div>
            </div>
          </div>
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Upload.Dragger
              accept=".xlsx"
              maxCount={1}
              beforeUpload={() => false}
              fileList={file ? [file] : []}
              onChange={({ fileList }) => {
                setFile(fileList[0] ?? null);
                setMapping(null);
                setRecognizeWarnings([]);
                setRecognizeNotice(null);
              }}
              className={styles.uploadDragger}
            >
              <div className={styles.uploadInner}>
                <span className={styles.uploadIcon}>
                  <UploadOutlined />
                </span>
                <span className={styles.uploadTitle}>
                  {file ? file.name : '点击或拖拽 .xlsx 模板文件到此处'}
                </span>
                <span className={styles.uploadHint}>仅支持 Excel .xlsx 模板</span>
              </div>
            </Upload.Dragger>
            <div className={styles.formRow}>
              <label className={styles.field}>
                <span className={styles.fieldLabel}>模板名称</span>
                <Input
                  placeholder="例如：费用报销单"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  maxLength={100}
                />
              </label>
              <label className={styles.field}>
                <span className={styles.fieldLabel}>版本说明（可选）</span>
                <Input
                  placeholder="例如：v2-2026Q1"
                  value={version}
                  onChange={(e) => setVersion(e.target.value)}
                  maxLength={50}
                />
              </label>
              <Button
                className={styles.recognizeBtn}
                loading={recognizing}
                onClick={handleRecognize}
                data-testid="template-recognize-btn"
              >
                AI 识别字段
              </Button>
            </div>

            {recognizeNotice && (
              <Alert type="info" showIcon message={recognizeNotice} />
            )}
            {recognizeWarnings.length > 0 && (
              <Alert
                type="warning"
                showIcon
                message="结构校验提示（不阻断保存，建议核对）"
                description={
                  <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                    {recognizeWarnings.map((w, i) => (
                      <li key={i}>{w}</li>
                    ))}
                  </ul>
                }
              />
            )}

            {mapping && (
              <>
                <div className={styles.miniLabel}>字段归类（AI 识别结果，确认后保存）</div>
                <div className={styles.classifyCard} data-testid="template-auto-fields">
                  <div className={styles.classifyTitle}>自动带出 · 发票里读得到</div>
                  <div className={styles.chipRow}>
                    {AUTO_ROW_KEYS.filter((k) => mapping.rows.columns[k]).map((k) => (
                      <span key={k} className={styles.chip}>
                        {TEMPLATE_ROW_COLUMN_LABELS[k]}
                        <b>{mapping.rows.columns[k]} 列</b>
                      </span>
                    ))}
                    {mapping.header.fill_date && (
                      <span className={styles.chip}>
                        {TEMPLATE_HEADER_FIELD_LABELS.fill_date}
                        <b>{mapping.header.fill_date}</b>
                      </span>
                    )}
                  </div>
                </div>
                <div className={styles.classifyCard} data-testid="template-manual-fields">
                  <div className={styles.classifyTitle}>人工填写 · 发票里读不到</div>
                  <div className={styles.chipRow}>
                    {MANUAL_ROW_KEYS.filter((k) => mapping.rows.columns[k]).map((k) => (
                      <span key={k} className={styles.chip}>
                        {TEMPLATE_ROW_COLUMN_LABELS[k]}
                        <b>{mapping.rows.columns[k]} 列</b>
                      </span>
                    ))}
                    {MANUAL_HEADER_KEYS.filter((k) => mapping.header[k]).map((k) => (
                      <span key={k} className={styles.chip}>
                        {TEMPLATE_HEADER_FIELD_LABELS[k]}
                        <b>{mapping.header[k]}</b>
                      </span>
                    ))}
                  </div>
                </div>
                <div className={styles.mappingMetaLine}>
                  工作表「{mapping.sheet || '未识别'}」 · 明细行 {mapping.rows.start}–{mapping.rows.end} ·
                  日期格式 {mapping.date_format || '未识别'} · 科目 {mapping.subjects.length} 个 · 只读区{' '}
                  {mapping.readonly.length} 处
                </div>

                <Collapse
                  ghost
                  items={[
                    {
                      key: 'json',
                      label: '高级：手写 / 微调映射 JSON',
                      children: (
                        <>
                          <Input.TextArea
                            rows={10}
                            value={mappingJsonText}
                            onChange={(e) => setMappingJsonText(e.target.value)}
                            spellCheck={false}
                          />
                          <div style={{ marginTop: 8, textAlign: 'right' }}>
                            <Button size="small" onClick={applyMappingJson}>
                              应用 JSON
                            </Button>
                          </div>
                        </>
                      ),
                    },
                  ]}
                />
              </>
            )}

            <div className={styles.footerRow}>
              <span className={styles.footerHint}>
                {file ? `已选择：${file.name}` : '选择模板文件并填写名称后可保存草稿'}
              </span>
              <Button
                type="primary"
                loading={saving}
                disabled={!file || !name.trim() || (!!mapping && !mappingValid)}
                onClick={handleSaveDraft}
                data-testid="template-save-draft-btn"
              >
                保存为草稿
              </Button>
            </div>
          </Space>
        </section>
      </div>
    </Modal>
  );
}

export default TemplateManageModal;
