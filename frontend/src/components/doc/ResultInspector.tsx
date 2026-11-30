import { useEffect, useMemo, useState } from 'react';
import type {
  DocumentBlock,
  DocumentPage,
  DocumentResult,
  DocumentTable,
} from '../../types/document';
import TableGrid from './TableGrid';
import {
  IconCopy,
  IconDownload,
  IconJson,
  IconLayout,
  IconSpark,
  IconTable,
  IconText,
} from './DocIcons';
import styles from './ResultInspector.module.css';

export type InspectorTab = 'text' | 'tables' | 'json' | 'layout';

interface ResultInspectorProps {
  result: DocumentResult | null;
  tab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  rawText: string;
  polishedText: string;
  polishing: boolean;
  polishWarnings: string[];
  canPolish: boolean;
  onPolish: () => void;
  onCopy: (text: string, label?: string) => void;
  onDownloadText: () => void;
  onDownloadJson: () => void;
  currentPage: DocumentPage | undefined;
  activeBlockId: string | null;
  onSelectBlock: (block: DocumentBlock) => void;
  focusTableId: string | null;
}

const TYPE_LABELS: Record<string, string> = {
  title: '标题',
  text: '正文',
  table: '表格',
  figure: '图片',
};

const TABS: { key: InspectorTab; label: string; icon: typeof IconText }[] = [
  { key: 'text', label: '文本', icon: IconText },
  { key: 'tables', label: '表格', icon: IconTable },
  { key: 'json', label: 'JSON', icon: IconJson },
  { key: 'layout', label: '坐标 · 版面', icon: IconLayout },
];

function fmtMs(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

function tableToCsv(table: DocumentTable): string {
  const rows = new Map<number, string[]>();
  let maxCol = Math.max(0, table.n_cols - 1);
  for (const cell of table.cells) {
    maxCol = Math.max(maxCol, cell.col);
    const row = rows.get(cell.row) || [];
    row[cell.col] = cell.text;
    rows.set(cell.row, row);
  }
  const lines = Array.from(rows.entries())
    .sort(([a], [b]) => a - b)
    .map(([, cells]) =>
      Array.from({ length: maxCol + 1 }, (_, index) => {
        const value = cells[index] ?? '';
        return `"${value.replace(/"/g, '""')}"`;
      }).join(','),
    );
  return lines.join('\n');
}

export default function ResultInspector({
  result,
  tab,
  onTabChange,
  rawText,
  polishedText,
  polishing,
  polishWarnings,
  canPolish,
  onPolish,
  onCopy,
  onDownloadText,
  onDownloadJson,
  currentPage,
  activeBlockId,
  onSelectBlock,
  focusTableId,
}: ResultInspectorProps) {
  const [textMode, setTextMode] = useState<'raw' | 'polished'>('raw');
  const [selectedTableId, setSelectedTableId] = useState<string | null>(null);

  useEffect(() => {
    setTextMode(polishedText ? 'polished' : 'raw');
  }, [polishedText]);

  useEffect(() => {
    if (focusTableId) {
      setSelectedTableId(focusTableId);
    }
  }, [focusTableId]);

  const tables = result?.tables ?? [];
  const activeTable = useMemo(() => {
    if (!tables.length) return null;
    return tables.find((table) => table.id === selectedTableId) || tables[0];
  }, [tables, selectedTableId]);

  useEffect(() => {
    if (activeTable && activeTable.id !== selectedTableId) {
      setSelectedTableId(activeTable.id);
    }
  }, [activeTable, selectedTableId]);

  const shownText = textMode === 'polished' && polishedText ? polishedText : rawText;
  const warnings = Array.from(
    new Set([...(result?.meta.warnings ?? []), ...polishWarnings]),
  );
  const blockCount = result
    ? result.pages.reduce((count, page) => count + page.blocks.length, 0)
    : 0;

  if (!result) {
    return (
      <aside className={styles.inspector}>
        <div className={styles.header}>
          <div>
            <div className={styles.eyebrow}>INSPECTOR</div>
            <h2 className={styles.title}>解析结果</h2>
          </div>
          <span className={styles.idleBadge}>待提取</span>
        </div>
        <div className={styles.empty}>
          <div className={styles.emptyIcon}>
            <IconText size={22} />
          </div>
          <p className={styles.emptyTitle}>结果会出现在这里</p>
          <p className={styles.emptyDesc}>
            上传文档后，可以切换文本、表格、JSON 和带坐标的版面块。
          </p>
          <div className={styles.emptySkeleton}>
            <span style={{ width: '82%' }} />
            <span style={{ width: '64%' }} />
            <span style={{ width: '74%' }} />
          </div>
        </div>
      </aside>
    );
  }

  return (
    <aside className={styles.inspector}>
      <div className={styles.header}>
        <div>
          <div className={styles.eyebrow}>INSPECTOR</div>
          <h2 className={styles.title}>解析结果</h2>
        </div>
        <div className={styles.metrics}>
          <span>{result.meta.page_count} 页</span>
          <span>{tables.length} 表</span>
          <span>{blockCount} 块</span>
        </div>
      </div>

      <div className={styles.tabs} role="tablist" aria-label="解析结果视图">
        {TABS.map(({ key, label, icon: Icon }) => (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={tab === key}
            className={`${styles.tab} ${tab === key ? styles.tabActive : ''}`}
            onClick={() => onTabChange(key)}
          >
            <Icon size={13} />
            {label}
          </button>
        ))}
      </div>

      <div className={styles.body}>
        {tab === 'text' ? (
          <div className={styles.panel}>
            <div className={styles.panelToolbar}>
              <div className={styles.segment}>
                <button
                  type="button"
                  className={`${styles.segmentButton} ${textMode === 'raw' ? styles.segmentActive : ''}`}
                  onClick={() => setTextMode('raw')}
                >
                  原文
                </button>
                <button
                  type="button"
                  className={`${styles.segmentButton} ${textMode === 'polished' ? styles.segmentActive : ''}`}
                  onClick={() => setTextMode('polished')}
                  disabled={!polishedText}
                >
                  润色后
                </button>
              </div>
              <div className={styles.toolbarActions}>
                <button
                  type="button"
                  className={styles.ghostButton}
                  onClick={onPolish}
                  disabled={!rawText || polishing || !canPolish}
                  title={canPolish ? '通过当前大模型保守润色' : '未配置大模型'}
                >
                  <IconSpark size={13} />
                  {polishing ? '润色中…' : 'AI 润色'}
                </button>
                <button
                  type="button"
                  className={styles.iconButton}
                  onClick={() => onCopy(shownText, '文本')}
                  disabled={!shownText}
                  title="复制文本"
                >
                  <IconCopy size={13} />
                </button>
                <button
                  type="button"
                  className={styles.iconButton}
                  onClick={onDownloadText}
                  disabled={!shownText}
                  title="下载 .txt"
                >
                  <IconDownload size={13} />
                </button>
              </div>
            </div>

            {polishing ? (
              <div className={styles.polishSkeleton}>
                <span style={{ width: '92%' }} />
                <span style={{ width: '78%' }} />
                <span style={{ width: '86%' }} />
                <span style={{ width: '55%' }} />
              </div>
            ) : (
              <pre className={styles.textPane}>
                {shownText || '本次没有选择纯文本输出。'}
              </pre>
            )}
            {polishedText && textMode === 'polished' ? (
              <p className={styles.polishNote}>已通过大模型保守润色，数字和编号未改动。</p>
            ) : null}
          </div>
        ) : null}

        {tab === 'tables' ? (
          <div className={styles.panel}>
            {tables.length === 0 ? (
              <div className={styles.inlineEmpty}>
                <IconTable size={20} />
                <p>这次没有识别到表格。</p>
              </div>
            ) : (
              <>
                <div className={styles.tableChips}>
                  {tables.map((table, index) => (
                    <button
                      key={table.id}
                      type="button"
                      className={`${styles.tableChip} ${activeTable?.id === table.id ? styles.tableChipActive : ''}`}
                      onClick={() => setSelectedTableId(table.id)}
                    >
                      表格 {index + 1}
                      <span>
                        {table.n_rows}×{table.n_cols}
                      </span>
                    </button>
                  ))}
                </div>
                {activeTable ? (
                  <>
                    <div className={styles.tableMeta}>
                      <span className={styles.mono}>
                        bbox {activeTable.bbox?.map((value) => value.toFixed(3)).join(', ') || '—'}
                      </span>
                      <button
                        type="button"
                        className={styles.ghostButton}
                        onClick={() => onCopy(tableToCsv(activeTable), 'CSV')}
                      >
                        <IconCopy size={12} />
                        复制 CSV
                      </button>
                    </div>
                    <TableGrid table={activeTable} />
                  </>
                ) : null}
              </>
            )}
          </div>
        ) : null}

        {tab === 'json' ? (
          <div className={styles.panel}>
            <div className={styles.panelToolbar}>
              <span className={styles.panelHint}>完整 DocumentResult，可直接给下游系统</span>
              <div className={styles.toolbarActions}>
                <button
                  type="button"
                  className={styles.ghostButton}
                  onClick={() => onCopy(JSON.stringify(result, null, 2), 'JSON')}
                >
                  <IconCopy size={12} />
                  复制
                </button>
                <button type="button" className={styles.ghostButton} onClick={onDownloadJson}>
                  <IconDownload size={12} />
                  下载
                </button>
              </div>
            </div>
            <pre className={styles.jsonPane}>{JSON.stringify(result, null, 2)}</pre>
          </div>
        ) : null}

        {tab === 'layout' ? (
          <div className={styles.panel}>
            <div className={styles.panelToolbar}>
              <span className={styles.panelHint}>
                第 {currentPage?.page ?? 1} 页 · {currentPage?.blocks.length ?? 0} 个版面块
              </span>
              <button
                type="button"
                className={styles.ghostButton}
                onClick={() =>
                  onCopy(
                    JSON.stringify(currentPage?.blocks ?? [], null, 2),
                    '坐标 JSON',
                  )
                }
              >
                <IconCopy size={12} />
                复制坐标
              </button>
            </div>
            <div className={styles.blockList}>
              {(currentPage?.blocks ?? []).map((block) => (
                <button
                  key={block.id}
                  type="button"
                  className={`${styles.blockRow} ${activeBlockId === block.id ? styles.blockRowActive : ''}`}
                  onClick={() => onSelectBlock(block)}
                >
                  <span className={styles.typeBadge} data-type={block.type}>
                    {TYPE_LABELS[block.type] || block.type}
                  </span>
                  <span className={styles.blockText}>
                    {block.text || (block.type === 'table' ? '表格区域' : '图片区域')}
                  </span>
                  <span className={styles.mono}>
                    {block.bbox.map((value) => value.toFixed(3)).join(' · ')}
                  </span>
                </button>
              ))}
              {(currentPage?.blocks.length ?? 0) === 0 ? (
                <div className={styles.inlineEmpty}>当前页没有版面块。</div>
              ) : null}
            </div>
          </div>
        ) : null}
      </div>

      {warnings.length > 0 ? (
        <div className={styles.warnings}>
          {warnings.map((warning) => (
            <p key={warning}>{warning}</p>
          ))}
        </div>
      ) : null}

      <div className={styles.footer}>
        <span className={styles.mono}>{result.meta.engine}</span>
        <span>{fmtMs(result.meta.elapsed_ms)}</span>
        <span>{result.meta.filename}</span>
      </div>
    </aside>
  );
}
