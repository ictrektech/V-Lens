import { useEffect, useRef, useState } from 'react';
import { Switch, message } from 'antd';
import {
  appBasePath,
  extractApiErrorMessage,
  extractDocument,
  getLLMStatus,
  polishDocumentText,
  previewDocumentPage,
} from '../services/api';
import type { LLMStatusResponse } from '../types/invoice';
import type {
  DocumentBlock,
  DocumentOutput,
  DocumentResult,
} from '../types/document';
import DocumentCanvas from '../components/doc/DocumentCanvas';
import ResultInspector, {
  type InspectorTab,
} from '../components/doc/ResultInspector';
import {
  IconCheck,
  IconClose,
  IconFile,
  IconLayout,
  IconPlug,
  IconScan,
  IconSpark,
  IconTable,
  IconText,
  IconUpload,
} from '../components/doc/DocIcons';
import styles from './ExtractPage.module.css';

const MAX_FILE_SIZE = 10 * 1024 * 1024;
const MAX_POLISH_CHARS = 20_000;
const ALLOWED_EXTENSIONS = ['pdf', 'jpg', 'jpeg', 'png'];

const OUTPUT_OPTIONS: {
  key: DocumentOutput;
  title: string;
  desc: string;
  tag: string;
  icon: typeof IconText;
}[] = [
  {
    key: 'text',
    title: '纯文本',
    desc: '按阅读顺序输出正文，保留段落',
    tag: 'OCR',
    icon: IconText,
  },
  {
    key: 'tables',
    title: '结构化表格',
    desc: '行列、单元格与合并关系',
    tag: 'SLANet',
    icon: IconTable,
  },
  {
    key: 'layout',
    title: '坐标与版面',
    desc: '标题、正文、表格、图片 + bbox',
    tag: 'Layout',
    icon: IconLayout,
  },
];

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function fileExtension(name: string): string {
  return name.includes('.') ? name.split('.').pop()?.toLowerCase() || '' : '';
}

export default function ExtractPage() {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const previewCacheRef = useRef<Map<number, string>>(new Map());
  const previewRequestRef = useRef(0);

  const [file, setFile] = useState<File | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [outputs, setOutputs] = useState<Record<DocumentOutput, boolean>>({
    text: true,
    tables: true,
    layout: true,
  });
  const [polishEnabled, setPolishEnabled] = useState(false);
  const [llmStatus, setLlmStatus] = useState<LLMStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<DocumentResult | null>(null);
  const [rawText, setRawText] = useState('');
  const [polishedText, setPolishedText] = useState('');
  const [polishing, setPolishing] = useState(false);
  const [polishWarnings, setPolishWarnings] = useState<string[]>([]);
  const [tab, setTab] = useState<InspectorTab>('text');
  const [pageNumber, setPageNumber] = useState(1);
  const [previewUrl, setPreviewUrl] = useState('');
  const [previewLoading, setPreviewLoading] = useState(false);
  const [activeBlockId, setActiveBlockId] = useState<string | null>(null);
  const [focusTableId, setFocusTableId] = useState<string | null>(null);

  const canPolish = Boolean(llmStatus?.is_configured);
  const providerLabel = canPolish
    ? llmStatus?.active_provider_display || llmStatus?.active_provider || 'AI 润色'
    : 'AI 未配置';
  const pageCount = result?.meta.page_count || 1;
  const currentPage = result?.pages[pageNumber - 1];
  const selectedOutputs = (Object.keys(outputs) as DocumentOutput[]).filter(
    (key) => outputs[key],
  );

  useEffect(() => {
    void (async () => {
      try {
        setLlmStatus(await getLLMStatus());
      } catch {
        // The page still works for local extraction without an LLM.
      }
    })();
  }, []);

  useEffect(() => {
    const cache = previewCacheRef.current;
    return () => {
      cache.forEach((url) => URL.revokeObjectURL(url));
      cache.clear();
    };
  }, []);

  const revokePreviews = () => {
    previewRequestRef.current += 1;
    previewCacheRef.current.forEach((url) => URL.revokeObjectURL(url));
    previewCacheRef.current.clear();
    setPreviewUrl('');
    setPreviewLoading(false);
  };

  const handleFile = (nextFile: File | undefined | null) => {
    if (!nextFile) return;
    const extension = fileExtension(nextFile.name);
    if (!ALLOWED_EXTENSIONS.includes(extension)) {
      message.error('只支持 PDF、JPG、JPEG、PNG');
      return;
    }
    if (nextFile.size > MAX_FILE_SIZE) {
      message.error('文件超过 10MB');
      return;
    }
    revokePreviews();
    setFile(nextFile);
    setResult(null);
    setRawText('');
    setPolishedText('');
    setPolishWarnings([]);
    setError(null);
    setPageNumber(1);
    setActiveBlockId(null);
    setFocusTableId(null);
  };

  const loadPreview = async (sourceFile: File, targetPage: number) => {
    const cached = previewCacheRef.current.get(targetPage);
    if (cached) {
      setPreviewUrl(cached);
      return;
    }

    const requestId = ++previewRequestRef.current;
    setPreviewLoading(true);
    try {
      const blob = await previewDocumentPage(sourceFile, targetPage);
      const url = URL.createObjectURL(blob);
      if (requestId !== previewRequestRef.current) {
        URL.revokeObjectURL(url);
        return;
      }
      previewCacheRef.current.set(targetPage, url);
      setPreviewUrl(url);
    } catch (previewError) {
      if (requestId === previewRequestRef.current) {
        message.error(extractApiErrorMessage(previewError, '页面预览生成失败'));
      }
    } finally {
      if (requestId === previewRequestRef.current) {
        setPreviewLoading(false);
      }
    }
  };

  const runPolish = async (sourceText?: string) => {
    const text = (sourceText ?? rawText).trim();
    if (!text) {
      message.warning('没有可润色的文本');
      return;
    }
    if (text.length > MAX_POLISH_CHARS) {
      message.warning(`文本超过 ${MAX_POLISH_CHARS} 字，请分段润色`);
      return;
    }
    if (!canPolish) {
      message.warning('请先在引擎与设置中配置大模型');
      return;
    }

    setPolishing(true);
    try {
      const polished = await polishDocumentText(text, 'clean');
      setPolishedText(polished.text);
      setPolishWarnings(polished.warnings);
      if (polished.changed) {
        message.success('文本已保守润色');
      } else {
        message.info('文本无需改动');
      }
    } catch (polishError) {
      message.error(extractApiErrorMessage(polishError, '文本润色失败'));
    } finally {
      setPolishing(false);
    }
  };

  const handleExtract = async () => {
    if (!file) {
      message.warning('请先选择文件');
      return;
    }
    if (selectedOutputs.length === 0) {
      message.warning('至少选择一种输出');
      return;
    }

    setLoading(true);
    setError(null);
    setResult(null);
    setRawText('');
    setPolishedText('');
    setPolishWarnings([]);
    setPreviewUrl('');
    setPageNumber(1);
    setActiveBlockId(null);
    setFocusTableId(null);

    try {
      const nextResult = await extractDocument(file, selectedOutputs);
      setResult(nextResult);
      setRawText(nextResult.text ?? '');
      setFocusTableId(nextResult.tables?.[0]?.id ?? null);
      setTab(nextResult.tables?.length ? 'tables' : 'text');
      void loadPreview(file, 1);
      message.success(`解析完成 · ${nextResult.meta.page_count} 页`);

      if (polishEnabled && nextResult.text) {
        void runPolish(nextResult.text);
      }
    } catch (extractError) {
      const detail = extractApiErrorMessage(extractError, '文档解析失败');
      setError(detail);
      message.error(detail);
    } finally {
      setLoading(false);
    }
  };

  const handlePageChange = (nextPage: number) => {
    if (!file) return;
    const clamped = Math.max(1, Math.min(pageCount, nextPage));
    setPageNumber(clamped);
    setActiveBlockId(null);
    void loadPreview(file, clamped);
  };

  const handleSelectBlock = (block: DocumentBlock) => {
    setActiveBlockId(block.id);
    if (block.type === 'table') {
      setTab('tables');
      if (block.table_id) setFocusTableId(block.table_id);
      return;
    }
    if (block.type === 'figure') {
      setTab('layout');
      return;
    }
    setTab('text');
  };

  const copyText = (text: string, label = '文本') => {
    if (!text) return;
    void navigator.clipboard
      .writeText(text)
      .then(() => message.success(`${label}已复制`))
      .catch(() => message.error('复制失败'));
  };

  const downloadBlob = (blob: Blob, name: string) => {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const downloadText = () => {
    const text = polishedText || rawText;
    if (!text) return;
    const base = (result?.meta.filename || 'document').replace(/\.[^.]+$/, '');
    downloadBlob(new Blob([text], { type: 'text/plain;charset=utf-8' }), `${base}.txt`);
  };

  const downloadJson = () => {
    if (!result) return;
    const base = (result.meta.filename || 'document').replace(/\.[^.]+$/, '');
    downloadBlob(
      new Blob([JSON.stringify(result, null, 2)], { type: 'application/json;charset=utf-8' }),
      `${base}.json`,
    );
  };

  const copyMcpEndpoint = () => {
    const endpoint = `${window.location.origin}${appBasePath}/mcp`;
    void navigator.clipboard
      .writeText(endpoint)
      .then(() => message.success('MCP 端点已复制'))
      .catch(() => message.error('复制失败'));
  };

  const toggleOutput = (key: DocumentOutput) => {
    setOutputs((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const togglePolish = (checked: boolean) => {
    if (checked && !canPolish) {
      message.warning('请先在引擎与设置中配置大模型');
      return;
    }
    setPolishEnabled(checked);
  };

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <div className={styles.headerCopy}>
          <div className={styles.eyebrow}>GENERAL DOCUMENT INTAKE · 基础能力</div>
          <h1 className={styles.title}>文档提取</h1>
          <p className={styles.subtitle}>
            PDF、扫描件、图片 → 文本、表格、坐标与版面。发票识别保持独立，互不影响。
          </p>
        </div>
        <div className={styles.headerActions}>
          <button
            type="button"
            className={styles.mcpPill}
            onClick={copyMcpEndpoint}
            title="复制 MCP 端点，供 VOS 应用调用"
          >
            <IconPlug size={13} />
            MCP
            <span className={styles.mono}>/mcp</span>
          </button>
          <span className={`${styles.aiPill} ${canPolish ? '' : styles.aiPillMuted}`}>
            <IconSpark size={13} />
            {providerLabel}
          </span>
        </div>
      </header>

      <div className={styles.workspace}>
        <aside className={styles.controlCard}>
          <div className={styles.controlSection}>
            <div className={styles.sectionHead}>
              <span className={styles.step}>01</span>
              <div>
                <h2 className={styles.sectionTitle}>选择文档</h2>
                <p className={styles.sectionDesc}>单文件最大 10MB</p>
              </div>
            </div>

            <input
              ref={fileInputRef}
              type="file"
              accept=".pdf,.jpg,.jpeg,.png"
              hidden
              onChange={(event) => {
                handleFile(event.target.files?.[0]);
                event.target.value = '';
              }}
            />

            {file ? (
              <div className={styles.fileCard}>
                <div className={styles.fileIcon}>
                  <IconFile size={18} />
                </div>
                <div className={styles.fileMeta}>
                  <strong title={file.name}>{file.name}</strong>
                  <span>
                    {fileExtension(file.name).toUpperCase()} · {formatBytes(file.size)}
                  </span>
                </div>
                <button
                  type="button"
                  className={styles.fileRemove}
                  onClick={() => {
                    revokePreviews();
                    setFile(null);
                    setResult(null);
                    setRawText('');
                    setPolishedText('');
                    setError(null);
                  }}
                  aria-label="移除文件"
                >
                  <IconClose size={13} />
                </button>
              </div>
            ) : (
              <label
                className={`${styles.dropzone} ${dragOver ? styles.dropzoneActive : ''}`}
                onDragOver={(event) => {
                  event.preventDefault();
                  setDragOver(true);
                }}
                onDragLeave={() => setDragOver(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDragOver(false);
                  handleFile(event.dataTransfer.files?.[0]);
                }}
                onClick={() => fileInputRef.current?.click()}
              >
                <span className={styles.dropIcon}>
                  <IconUpload size={20} />
                </span>
                <span className={styles.dropTitle}>拖入 PDF / 扫描件 / 图片</span>
                <span className={styles.dropHint}>或点击选择文件</span>
                <span className={styles.dropFormats}>PDF · JPG · PNG</span>
              </label>
            )}

            {file ? (
              <button
                type="button"
                className={styles.replaceButton}
                onClick={() => fileInputRef.current?.click()}
              >
                重新选择文件
              </button>
            ) : null}
          </div>

          <div className={styles.controlSection}>
            <div className={styles.sectionHead}>
              <span className={styles.step}>02</span>
              <div>
                <h2 className={styles.sectionTitle}>输出内容</h2>
                <p className={styles.sectionDesc}>只处理你需要的部分</p>
              </div>
            </div>

            <div className={styles.outputList}>
              {OUTPUT_OPTIONS.map(({ key, title, desc, tag, icon: Icon }) => {
                const active = outputs[key];
                return (
                  <button
                    key={key}
                    type="button"
                    className={`${styles.outputCard} ${active ? styles.outputActive : ''}`}
                    onClick={() => toggleOutput(key)}
                    aria-pressed={active}
                  >
                    <span className={styles.checkBox}>
                      {active ? <IconCheck size={11} /> : null}
                    </span>
                    <span className={styles.outputIcon}>
                      <Icon size={15} />
                    </span>
                    <span className={styles.outputCopy}>
                      <strong>{title}</strong>
                      <small>{desc}</small>
                    </span>
                    <span className={styles.outputTag}>{tag}</span>
                  </button>
                );
              })}

              <div className={`${styles.outputCard} ${styles.outputDisabled}`}>
                <span className={styles.checkBox} />
                <span className={styles.outputIcon}>
                  <span className={styles.jsonGlyph}>{'{ }'}</span>
                </span>
                <span className={styles.outputCopy}>
                  <strong>JSON 字段</strong>
                  <small>等待 V-Scheduler 字段抽取接入</small>
                </span>
                <span className={styles.outputTag}>Soon</span>
              </div>
            </div>
          </div>

          <div className={styles.controlSection}>
            <div className={styles.sectionHead}>
              <span className={styles.step}>03</span>
              <div>
                <h2 className={styles.sectionTitle}>文本润色</h2>
                <p className={styles.sectionDesc}>只修 OCR 错误，不改数字和编号</p>
              </div>
            </div>

            <div className={styles.polishRow}>
              <div className={styles.polishCopy}>
                <span className={styles.polishTitle}>提取后自动润色</span>
                <span className={styles.polishHint}>
                  {canPolish ? providerLabel : '需先在「引擎与设置」中配置大模型'}
                </span>
              </div>
              <Switch
                checked={polishEnabled}
                onChange={togglePolish}
                disabled={!canPolish || loading}
                size="small"
              />
            </div>
          </div>

          <button
            type="button"
            className={styles.primaryButton}
            onClick={() => void handleExtract()}
            disabled={!file || loading || selectedOutputs.length === 0}
          >
            {loading ? <span className={styles.spinner} /> : <IconScan size={16} />}
            {loading ? '正在解析…' : '开始提取'}
          </button>

          {loading ? (
            <p className={styles.progressNote}>
              <span className={styles.pulseDot} />
              正在识别版面、表格与文字，扫描件通常需要 10～15 秒/页
            </p>
          ) : (
            <p className={styles.helperNote}>首次扫描件会加载本地模型，之后会快一些</p>
          )}

          <div className={styles.mcpNote}>
            <IconPlug size={12} />
            <span>
              MCP 端点 <code>/mcp</code> 已开放，供 VOS 应用调用
            </span>
          </div>
        </aside>

        <section className={styles.previewCard}>
          <div className={styles.previewHeader}>
            <div className={styles.previewTitleGroup}>
              <span className={styles.previewEyebrow}>DOCUMENT VIEW</span>
              <h2 className={styles.previewTitle}>文档预览</h2>
            </div>
            {result ? (
              <div className={styles.previewMeta}>
                <span>{result.meta.page_count} 页</span>
                <span>{result.meta.elapsed_ms} ms</span>
                <span>{result.meta.engine}</span>
              </div>
            ) : (
              <span className={styles.previewIdle}>等待上传</span>
            )}
          </div>

          {error ? (
            <div className={styles.errorCard}>
              <span className={styles.errorIcon}>
                <IconClose size={16} />
              </span>
              <div>
                <strong>这次没有解析成功</strong>
                <p>{error}</p>
              </div>
              <button type="button" className={styles.retryButton} onClick={() => void handleExtract()}>
                重试
              </button>
            </div>
          ) : null}

          {result ? (
            <DocumentCanvas
              previewUrl={previewUrl}
              page={currentPage}
              pageNumber={pageNumber}
              pageCount={pageCount}
              loading={loading || (previewLoading && !previewUrl)}
              showBlocks={Boolean(outputs.layout)}
              activeBlockId={activeBlockId}
              onSelectBlock={handleSelectBlock}
              onPrev={() => handlePageChange(pageNumber - 1)}
              onNext={() => handlePageChange(pageNumber + 1)}
            />
          ) : (
            <div className={styles.previewEmpty}>
              <div className={styles.emptySheet}>
                <span className={styles.sheetCornerTop} />
                <span className={styles.sheetCornerBottom} />
                <div className={styles.emptySheetIcon}>
                  <IconScan size={26} />
                </div>
                <p>把一份文档放到这里</p>
                <span>合同、通知、报表、扫描件都可以</span>
                <div className={styles.emptyTags}>
                  <span>PDF</span>
                  <span>扫描件</span>
                  <span>图片</span>
                </div>
              </div>
              {loading ? (
                <div className={styles.emptyLoading}>
                  <span className={styles.spinner} />
                  正在读取文档结构…
                </div>
              ) : null}
            </div>
          )}
        </section>

        <ResultInspector
          result={result}
          tab={tab}
          onTabChange={setTab}
          rawText={rawText}
          polishedText={polishedText}
          polishing={polishing}
          polishWarnings={polishWarnings}
          canPolish={canPolish}
          onPolish={() => void runPolish()}
          onCopy={copyText}
          onDownloadText={downloadText}
          onDownloadJson={downloadJson}
          currentPage={currentPage}
          activeBlockId={activeBlockId}
          onSelectBlock={handleSelectBlock}
          focusTableId={focusTableId}
        />
      </div>
    </div>
  );
}
