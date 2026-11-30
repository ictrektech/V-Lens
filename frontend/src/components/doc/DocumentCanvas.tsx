import type { DocumentBlock, DocumentPage } from '../../types/document';
import { IconChevronLeft, IconChevronRight } from './DocIcons';
import styles from './DocumentCanvas.module.css';

interface DocumentCanvasProps {
  previewUrl: string;
  page: DocumentPage | undefined;
  pageNumber: number;
  pageCount: number;
  loading: boolean;
  showBlocks: boolean;
  activeBlockId: string | null;
  onSelectBlock: (block: DocumentBlock) => void;
  onPrev: () => void;
  onNext: () => void;
}

const BLOCK_LABELS: Record<string, string> = {
  title: '标题',
  text: '正文',
  table: '表格',
  figure: '图片',
};

export default function DocumentCanvas({
  previewUrl,
  page,
  pageNumber,
  pageCount,
  loading,
  showBlocks,
  activeBlockId,
  onSelectBlock,
  onPrev,
  onNext,
}: DocumentCanvasProps) {
  const ratio = page && page.width > 0 ? `${page.width} / ${page.height}` : '1 / 1.414';

  return (
    <div className={styles.canvas}>
      <div className={styles.toolbar}>
        <div className={styles.pageMeta}>
          <span className={styles.pageLabel}>第 {pageNumber} 页</span>
          <span className={styles.pageTotal}>/ {Math.max(1, pageCount)}</span>
        </div>
        <div className={styles.pageActions}>
          <button
            type="button"
            className={styles.pageButton}
            onClick={onPrev}
            disabled={pageNumber <= 1 || loading}
            aria-label="上一页"
          >
            <IconChevronLeft size={14} />
          </button>
          <button
            type="button"
            className={styles.pageButton}
            onClick={onNext}
            disabled={pageNumber >= pageCount || loading}
            aria-label="下一页"
          >
            <IconChevronRight size={14} />
          </button>
        </div>
      </div>

      <div className={styles.viewport}>
        <div className={styles.sheet} style={{ aspectRatio: ratio }}>
          {previewUrl ? (
            <img className={styles.pageImage} src={previewUrl} alt={`第 ${pageNumber} 页预览`} />
          ) : (
            <div className={styles.imagePlaceholder}>
              <div className={styles.placeholderLines} />
              <div className={styles.placeholderLines} />
              <div className={styles.placeholderLines} />
            </div>
          )}

          {showBlocks && page && !loading ? (
            <div className={styles.overlay}>
              {page.blocks.map((block) => {
                if (!block.bbox || block.bbox.length < 4) return null;
                const [x0, y0, x1, y1] = block.bbox;
                if (x1 <= x0 || y1 <= y0) return null;
                const label = BLOCK_LABELS[block.type] || block.type;
                return (
                  <button
                    key={block.id}
                    type="button"
                    data-type={block.type}
                    className={`${styles.block} ${activeBlockId === block.id ? styles.blockActive : ''}`}
                    style={{
                      left: `${x0 * 100}%`,
                      top: `${y0 * 100}%`,
                      width: `${(x1 - x0) * 100}%`,
                      height: `${(y1 - y0) * 100}%`,
                    }}
                    onClick={() => onSelectBlock(block)}
                    title={`${label}${block.text ? ` · ${block.text.slice(0, 80)}` : ''}`}
                    aria-label={`${label}区域`}
                  >
                    <span className={styles.blockLabel}>{label}</span>
                  </button>
                );
              })}
            </div>
          ) : null}

          {loading ? (
            <div className={styles.scanOverlay}>
              <div className={styles.scanLine} />
              <span className={styles.scanText}>正在解析版面与表格…</span>
            </div>
          ) : null}
        </div>
      </div>

      <div className={styles.legend}>
        {Object.entries(BLOCK_LABELS).map(([type, label]) => (
          <span key={type} className={styles.legendItem}>
            <span className={styles.legendDot} data-type={type} />
            {label}
          </span>
        ))}
        <span className={styles.legendHint}>点击框选区域查看对应结果</span>
      </div>
    </div>
  );
}
