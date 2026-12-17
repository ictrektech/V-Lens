import { useState } from 'react';
import { InfoCircleOutlined } from '@ant-design/icons';
import { Link, useLocation } from 'react-router-dom';
import { Modal, Tooltip } from 'antd';
import { useTheme } from '../../../contexts/ThemeContext';
import { useI18n } from '../../../i18n/LocaleContext';
import type { LLMStatusResponse } from '../../../types/invoice';
import logo from '../../../assets/v-lens.png';
import styles from './Sidebar.module.css';

const release = typeof window === 'undefined' ? null : new URLSearchParams(window.location.search).get('v');

interface SidebarProps {
  llmStatus: LLMStatusResponse | null;
  pendingAlertCount: number;
  reimbursementSetCount: number;
  collapsed: boolean;
  isAdmin: boolean;
  onToggleCollapse: () => void;
  onOpenLLMConfig: () => void;
}

export default function Sidebar({
  llmStatus,
  pendingAlertCount,
  reimbursementSetCount,
  collapsed,
  isAdmin,
  onToggleCollapse,
  onOpenLLMConfig,
}: SidebarProps) {
  const location = useLocation();
  const [aboutOpen, setAboutOpen] = useState(false);
  const { isDark, toggleTheme } = useTheme();
  const { t, language, locale } = useI18n();

  const isWorkbenchActive =
    location.pathname === '/' || location.pathname.startsWith('/invoices/');
  const isUploadActive = location.pathname === '/upload';
  const isExtractActive = location.pathname === '/extract';
  const isSetsActive = location.pathname.startsWith('/reimbursement-sets');
  const isNodesActive = location.pathname.startsWith('/nodes');

  const isConfigured = Boolean(llmStatus?.is_configured);
  const providerDisplay = llmStatus?.active_provider_display || llmStatus?.active_provider || '';
  const activeModel = llmStatus?.active_model || '';

  return (
    <aside
      className={`${styles.sidebar} ${collapsed ? styles.collapsed : ''}`}
      aria-label="主导航栏"
    >
      <div className={styles.topSection}>
        {/* Brand Seal */}
        <Link to="/" className={styles.brand} title={t('V-Lens · 票据识别与校对')}>
          <img className={styles.brandLogo} src={logo} width={36} height={36} alt="" />
          {!collapsed && (
            <div className={styles.brandText}>
              <span className={styles.brandTitle}>V-Lens</span>
              <span className={styles.brandSub}>{t('票据识别与校对')}</span>
            </div>
          )}
        </Link>

        {/* Invoice line */}
        {!collapsed && <div className={styles.navGroupLabel}>{t('发票线')}</div>}
        <nav className={styles.navList}>
          <Tooltip title={collapsed ? t('发票工作台') : undefined} placement="right">
            <Link
              to="/"
              className={`${styles.navItem} ${isWorkbenchActive ? styles.active : ''}`}
              data-testid="nav-workbench"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <rect x="3" y="4" width="18" height="16" rx="2" />
                  <path d="M3 10h18M9 20V10" />
                </svg>
                {!collapsed && <span>{t('发票工作台')}</span>}
              </span>
              {!collapsed && pendingAlertCount > 0 && (
                <span className={`${styles.navBadge} tabular`}>{pendingAlertCount}</span>
              )}
            </Link>
          </Tooltip>

          <Tooltip title={collapsed ? t('上传与解析') : undefined} placement="right">
            <Link
              to="/upload"
              className={`${styles.navItem} ${isUploadActive ? styles.active : ''}`}
              data-testid="nav-upload"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                  <polyline points="17 8 12 3 7 8" />
                  <line x1="12" y1="3" x2="12" y2="15" />
                </svg>
                {!collapsed && <span>{t('上传与解析')}</span>}
              </span>
            </Link>
          </Tooltip>

          <Tooltip title={collapsed ? t('报销集') : undefined} placement="right">
            <Link
              to="/reimbursement-sets"
              className={`${styles.navItem} ${isSetsActive ? styles.active : ''}`}
              data-testid="nav-reimbursement-sets"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
                </svg>
                {!collapsed && <span>{t('报销集')}</span>}
              </span>
              {!collapsed && reimbursementSetCount > 0 && (
                <span className={`${styles.navBadge} ${styles.neutral} tabular`}>
                  {reimbursementSetCount}
                </span>
              )}
            </Link>
          </Tooltip>
        </nav>

        {/* Document line */}
        {!collapsed && (
          <div className={styles.navGroupLabel} style={{ marginTop: 12 }}>
            {t('文档线')}
          </div>
        )}
        <nav className={styles.navList}>
          <Tooltip title={collapsed ? t('文档提取') : undefined} placement="right">
            <Link
              to="/extract"
              className={`${styles.navItem} ${isExtractActive ? styles.active : ''}`}
              data-testid="nav-extract"
            >
              <span className={styles.navItemLeft}>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M14 3H6a1 1 0 0 0-1 1v16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8Z" />
                  <path d="M14 3v5h5" />
                  <path d="M8 13h8M8 17h5" />
                </svg>
                {!collapsed && <span>{t('文档提取')}</span>}
              </span>
              {!collapsed && (
                <span className={`${styles.navBadge} ${styles.neutral}`}>{t('文档')}</span>
              )}
            </Link>
          </Tooltip>
        </nav>

        {isAdmin && (
          <>
            {!collapsed && (
              <div className={styles.navGroupLabel} style={{ marginTop: 12 }}>
                {t('平台')}
              </div>
            )}
            <nav className={styles.navList}>
              <Tooltip title={collapsed ? t('节点管理') : undefined} placement="right">
                <Link
                  to="/nodes"
                  className={`${styles.navItem} ${isNodesActive ? styles.active : ''}`}
                  data-testid="nav-nodes"
                >
                  <span className={styles.navItemLeft}>
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <rect x="3" y="4" width="18" height="7" rx="1.5" />
                      <rect x="3" y="13" width="18" height="7" rx="1.5" />
                      <path d="M7 7.5h.01M7 16.5h.01M11 7.5h6M11 16.5h6" />
                    </svg>
                    {!collapsed && <span>{t('节点管理')}</span>}
                  </span>
                </Link>
              </Tooltip>
            </nav>
          </>
        )}
      </div>

      {/* Footer: Settings + Engine + Theme / Collapse */}
      <div className={styles.sidebarFooter}>
        {!collapsed ? (
          <div className={styles.settingsBlock}>
            <div className={styles.settingsLabel}>{t('系统')}</div>
            <button
              type="button"
              className={styles.settingsRow}
              onClick={onOpenLLMConfig}
              data-testid="sidebar-scheduler-setting"
            >
              <span>{t('V-Scheduler 模型')}</span>
              <span>{activeModel || 'auto'}</span>
            </button>
            <button
              type="button"
              className={styles.settingsRow}
              onClick={onOpenLLMConfig}
              data-testid="sidebar-language-setting"
            >
              <span>{t('界面语言')}</span>
              <span>
                {language === 'auto' ? t('跟随 VOS') : locale}
                {language === 'auto' ? ` · ${locale}` : ''}
              </span>
            </button>
          </div>
        ) : null}

        <Tooltip
          title={
            isConfigured
              ? `${providerDisplay}${activeModel ? ` (${activeModel})` : ''}${t('· 点击切换')}`
              : t('当前使用纯本地 OCR 模式 · 点击配置 AI 视觉增强')
          }
          placement="right"
        >
          <button
            type="button"
            className={styles.enginePill}
            onClick={onOpenLLMConfig}
            data-testid="engine-status-pill"
          >
            {collapsed ? (
              <span className={`${styles.dot} ${isConfigured ? styles.dotOk : styles.dotOcr}`} />
            ) : (
              <>
                <div className={styles.enginePillTop}>
                  <span className={styles.engineDotWrap}>
                    <span
                      className={`${styles.dot} ${isConfigured ? styles.dotOk : styles.dotOcr}`}
                    />
                    <span className={styles.engineName}>
                      {isConfigured ? `${providerDisplay}` : t('纯本地 OCR')}
                    </span>
                  </span>
                  <span className={styles.engineSwitchHint}>
                    {isConfigured ? t('切换') : t('增强 →')}
                  </span>
                </div>
                <div className={styles.enginePillSub}>
                  <span className={`mono ${styles.engineModel}`}>
                    {isConfigured ? activeModel || t('已连接') : 'local-ocr'}
                  </span>
                  <span>{isConfigured ? t('双引擎') : t('离线可用')}</span>
                </div>
              </>
            )}
          </button>
        </Tooltip>

        {!collapsed ? (
          <div className={styles.sidebarTools}>
            <button
              type="button"
              className={styles.sidebarToolBtn}
              onClick={toggleTheme}
              title={t('切换暖纸日间 / 深墨暗房审票主题')}
              data-testid="theme-toggle-btn"
            >
              {isDark ? (
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="12" cy="12" r="5" />
                  <line x1="12" y1="1" x2="12" y2="3" />
                  <line x1="12" y1="21" x2="12" y2="23" />
                  <line x1="4.22" y1="4.22" x2="5.64" y2="5.64" />
                  <line x1="18.36" y1="18.36" x2="19.78" y2="19.78" />
                  <line x1="1" y1="12" x2="3" y2="12" />
                  <line x1="21" y1="12" x2="23" y2="12" />
                  <line x1="4.22" y1="19.78" x2="5.64" y2="18.36" />
                  <line x1="18.36" y1="5.64" x2="19.78" y2="4.22" />
                </svg>
              ) : (
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
                </svg>
              )}
              <span>{isDark ? t('暖纸日间') : t('暗房模式')}</span>
            </button>

            <button
              type="button"
              className={styles.collapseBtn}
              onClick={onToggleCollapse}
              title={t('折叠侧栏')}
              aria-label={t('折叠侧栏')}
              data-testid="sidebar-collapse-btn"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <polyline points="15 18 9 12 15 6" />
              </svg>
            </button>
          </div>
        ) : (
          <div className={styles.collapsedTools}>
            <Tooltip
              title={isDark ? t('切换暖纸日间') : t('切换暗房模式')}
              placement="right"
            >
              <button
                type="button"
                className={styles.sidebarToolBtn}
                onClick={toggleTheme}
                data-testid="theme-toggle-btn"
              >
                {isDark ? (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <circle cx="12" cy="12" r="5" />
                    <line x1="12" y1="1" x2="12" y2="3" />
                    <line x1="12" y1="21" x2="12" y2="23" />
                  </svg>
                ) : (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
                  </svg>
                )}
              </button>
            </Tooltip>
            <Tooltip title={t('展开侧栏')} placement="right">
              <button
                type="button"
                className={styles.sidebarToolBtn}
                onClick={onToggleCollapse}
                aria-label={t('展开侧栏')}
                data-testid="sidebar-collapse-btn"
              >
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <polyline points="9 18 15 12 9 6" />
                </svg>
              </button>
            </Tooltip>
          </div>
        )}
        <Tooltip title={collapsed ? t('关于') : undefined} placement="right">
          <button
            type="button"
            className={styles.settingsRow}
            aria-label={t('关于')}
            onClick={() => setAboutOpen(true)}
          >
            <InfoCircleOutlined />
            {!collapsed && <span>{t('关于')}</span>}
          </button>
        </Tooltip>
        <Modal
          open={aboutOpen}
          onCancel={() => setAboutOpen(false)}
          footer={null}
          width={420}
          centered
          title={null}
        >
          <div className={styles.aboutWrap}>
            <div className={styles.aboutHeader}>
              <img className={styles.aboutLogo} src={logo} width={48} height={48} alt="" />
              <div className={styles.aboutHeadText}>
                <div className={styles.aboutName}>V-Lens</div>
                <div className={styles.aboutTagline}>{t('票据识别与校对')}</div>
              </div>
              {release && <span className={styles.aboutVersion}>v{release}</span>}
            </div>
            <div className={styles.aboutMeta}>
              <span className={styles.aboutMetaDot} />
              <span>{t('纯本地 OCR')} · PaddleOCR</span>
            </div>
            <div className={styles.aboutLinks}>
              <Link
                to="/docs"
                className={styles.aboutLink}
                onClick={() => setAboutOpen(false)}
              >
                <span className={styles.aboutLinkIcon}>
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" />
                    <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" />
                  </svg>
                </span>
                <span className={styles.aboutLinkBody}>
                  <span className={styles.aboutLinkTitle}>{t('API 文档')}</span>
                  <span className={styles.aboutLinkDesc}>查看接口与字段说明</span>
                </span>
                <svg className={styles.aboutLinkArrow} width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                  <polyline points="9 18 15 12 9 6" />
                </svg>
              </Link>
              <a
                href="https://github.com/ictrektech/V-Lens"
                target="_blank"
                rel="noopener noreferrer"
                className={styles.aboutLink}
              >
                <span className={styles.aboutLinkIcon}>
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                    <path d="M9 19c-5 1.5-5-2.5-7-3m14 6v-3.87a3.37 3.37 0 0 0-.94-2.61c3.14-.35 6.44-1.54 6.44-7A5.44 5.44 0 0 0 20 4.77 5.07 5.07 0 0 0 19.91 1S18.73.65 16 2.48a13.38 13.38 0 0 0-7 0C6.27.65 5.09 1 5.09 1A5.07 5.07 0 0 0 5 4.77a5.44 5.44 0 0 0-1.5 3.78c0 5.42 3.3 6.61 6.44 7A3.37 3.37 0 0 0 9 18.13V22" />
                  </svg>
                </span>
                <span className={styles.aboutLinkBody}>
                  <span className={styles.aboutLinkTitle}>{t('项目源码')}</span>
                  <span className={styles.aboutLinkDesc}>github.com/ictrektech/V-Lens</span>
                </span>
                <svg className={styles.aboutLinkArrow} width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                  <polyline points="9 18 15 12 9 6" />
                </svg>
              </a>
            </div>
          </div>
        </Modal>
      </div>
    </aside>
  );
}
