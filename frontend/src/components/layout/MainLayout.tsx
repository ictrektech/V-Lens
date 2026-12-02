import { ReactNode, useState } from 'react';
import Sidebar from './Sidebar';
import { useI18n } from '../../i18n/LocaleContext';
import type { LLMStatusResponse, OcrModelStatus } from '../../types/invoice';
import styles from './MainLayout.module.css';

interface MainLayoutProps {
  children: ReactNode;
  llmStatus: LLMStatusResponse | null;
  pendingAlertCount: number;
  reimbursementSetCount: number;
  ocrModel: OcrModelStatus | null;
  isAdmin: boolean;
  onOpenLLMConfig: () => void;
}

function formatBytes(bytes: number): string {
  if (!bytes) return '0 MB';
  const mb = bytes / (1024 * 1024);
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`;
}

export default function MainLayout({
  children,
  llmStatus,
  pendingAlertCount,
  reimbursementSetCount,
  ocrModel,
  isAdmin,
  onOpenLLMConfig,
}: MainLayoutProps) {
  const [collapsed, setCollapsed] = useState(false);
  const { t } = useI18n();

  // A GPU device pulls ~1.7 GB of weights on first start; until then the app
  // recognises with the bundled lightweight OCR, so the user is told why.
  let notice: string | null = null;
  if (ocrModel?.state === 'provisioning') {
    notice =
      ocrModel.total_bytes > 0
        ? t(
            '正在下载视觉识别模型 {percent}%（{downloaded} / {total}），首次安装约需几分钟。期间改用内置轻量 OCR 识别，结果可能有差异。',
            {
              percent: Math.min(
                100,
                Math.round((ocrModel.downloaded_bytes / ocrModel.total_bytes) * 100),
              ),
              downloaded: formatBytes(ocrModel.downloaded_bytes),
              total: formatBytes(ocrModel.total_bytes),
            },
          )
        : t('视觉识别模型正在准备，首次安装约需几分钟。期间改用内置轻量 OCR 识别，结果可能有差异。');
  } else if (ocrModel?.state === 'failed') {
    notice = ocrModel.message
      ? t('视觉识别模型未就绪，当前使用内置轻量 OCR 识别（{message}）。', {
          message: ocrModel.message,
        })
      : t('视觉识别模型未就绪，当前使用内置轻量 OCR 识别。');
  }

  return (
    <div className={styles.layoutContainer}>
      <Sidebar
        llmStatus={llmStatus}
        pendingAlertCount={pendingAlertCount}
        reimbursementSetCount={reimbursementSetCount}
        collapsed={collapsed}
        isAdmin={isAdmin}
        onToggleCollapse={() => setCollapsed((prev) => !prev)}
        onOpenLLMConfig={onOpenLLMConfig}
      />

      <main
        className={`${styles.mainContent} ${collapsed ? styles.mainCollapsed : ''}`}
      >
        {notice && (
          <div
            className={`${styles.modelNotice} ${
              ocrModel?.state === 'failed' ? styles.modelNoticeFailed : ''
            }`}
            role="status"
          >
            <span className={styles.noticeDot} aria-hidden="true" />
            <span>{notice}</span>
          </div>
        )}
        <div className={styles.contentWrapper}>{children}</div>
      </main>
    </div>
  );
}
