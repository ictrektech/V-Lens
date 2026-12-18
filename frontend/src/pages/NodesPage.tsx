import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Progress,
  Result,
  Space,
  Spin,
  Tag,
  Tooltip,
  message,
} from 'antd';
import { CopyOutlined, ReloadOutlined } from '@ant-design/icons';
import axios from 'axios';
import {
  ensureManagedOcrRuntime,
  extractApiErrorMessage,
  getManagedOcrTargets,
  getNodeAdminMe,
  getOcrModelCards,
  getOcrNodeOptions,
  prepareManagedOcr,
  preparePrimaryOcrModel,
} from '../services/api';
import type { OcrModelCard } from '../types/invoice';
import type {
  ManagedOcrModelProgress,
  ManagedOcrTarget,
} from '../types/nodes';
import { useI18n } from '../i18n/LocaleContext';
import styles from './NodesPage.module.css';

const RUNTIME_ERROR_KEYS: Record<string, string> = {
  OCR_NODE_RUNTIME_NEEDS_PLATFORM_FIX: '节点运行时故障，需平台修复后才能部署',
  BUSY: '调度器正在处理该节点的其他请求（BUSY），请稍后重试',
  MODE_CONFLICT: '接入方式与节点当前运行时冲突（MODE_CONFLICT）',
  UNAVAILABLE: '节点运行时不可达（UNAVAILABLE），请稍后重试',
  OLLAMA_NODE_UNAVAILABLE: '节点管理器不可达（OLLAMA_NODE_UNAVAILABLE），请复制诊断信息联系平台',
  PROFILE_MISMATCH: '节点 profile 与请求不匹配（PROFILE_MISMATCH）',
  OWNERSHIP_CONFLICT: '节点记录由其他应用持有（OWNERSHIP_CONFLICT）',
};

const METHOD_LABELS: Record<string, string> = {
  download: '节点下载',
  nfs: 'NFS 共享',
  ssh: 'SSH 复制',
  local: '目标节点 Model Hub',
};

const ROLE_LABELS: Record<string, string> = {
  fast: '快速',
  standard: '标准',
  precise: '精细',
  fallback: '兜底',
};

function formatBytes(value: number): string {
  if (!value || value <= 0) return '0 MB';
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(2)} GB`;
  if (value >= 1024 ** 2) return `${Math.round(value / 1024 ** 2)} MB`;
  return `${Math.max(1, Math.round(value / 1024))} KB`;
}

function progressPercent(info: ManagedOcrModelProgress | undefined): number | null {
  if (!info) return null;
  if (typeof info.progress === 'number' && info.progress >= 0 && info.progress <= 1) {
    return Math.min(100, Math.round(info.progress * 100));
  }
  if (info.bytes_total > 0) {
    return Math.min(100, Math.round((100 * info.bytes_received) / info.bytes_total));
  }
  return null;
}

function NodesPage() {
  const { t } = useI18n();

  const runtimeErrorText = (error: unknown, fallback: string): string => {
    const detail = axios.isAxiosError(error) ? error.response?.data?.detail : undefined;
    const code = detail && typeof detail === 'object' && typeof detail.code === 'string' ? detail.code : '';
    const requestId = detail && typeof detail === 'object' && typeof detail.request_id === 'string'
      ? ` (${detail.request_id})` : '';
    if (code && RUNTIME_ERROR_KEYS[code]) return `${t(RUNTIME_ERROR_KEYS[code])}${requestId}`;
    return `${extractApiErrorMessage(error, fallback)}${requestId}`;
  };

  const [targets, setTargets] = useState<ManagedOcrTarget[] | null>(null);
  const [models, setModels] = useState<OcrModelCard[]>([]);
  const [effectiveModel, setEffectiveModel] = useState('');
  const [busy, setBusy] = useState('');
  const [loading, setLoading] = useState(true);
  const [forbidden, setForbidden] = useState(false);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      await getNodeAdminMe();
      const [nextTargets, cards, options] = await Promise.all([
        getManagedOcrTargets().catch(() => null),
        getOcrModelCards().catch(() => [] as OcrModelCard[]),
        getOcrNodeOptions().catch(() => null),
      ]);
      // A transient scheduler error must not blank the node cards.
      if (nextTargets !== null) setTargets(nextTargets);
      setModels(cards);
      if (options !== null) {
        setEffectiveModel(options.effective || options.current || '');
      }
      setForbidden(false);
    } catch (error) {
      if (axios.isAxiosError(error) && error.response?.status === 403) {
        setForbidden(true);
      } else if (!quiet) {
        message.error(extractApiErrorMessage(error, t('加载节点信息失败')));
      }
    } finally {
      if (!quiet) setLoading(false);
    }
  }, [t]);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(true), 15_000);
    return () => window.clearInterval(timer);
  }, [load]);

  const managedTargets = targets ?? [];
  const modelById = useMemo(() => {
    const map = new Map<string, OcrModelCard>();
    for (const model of models) map.set(model.id, model);
    return map;
  }, [models]);
  const primaryTarget = managedTargets.find((target) => target.id === 'primary');
  const branchTargets = managedTargets.filter((target) => target.id !== 'primary');

  const run = async (key: string, action: () => Promise<unknown>, fallback: string) => {
    setBusy(key);
    try {
      await action();
      await load(true);
    } catch (error) {
      message.error(runtimeErrorText(error, t(fallback)));
    } finally {
      setBusy('');
    }
  };

  const copyDiagnostics = async (lines: string[]) => {
    try {
      await navigator.clipboard.writeText(lines.filter(Boolean).join('\n'));
      message.success(t('已复制诊断信息'));
    } catch {
      message.error(t('复制诊断信息失败'));
    }
  };

  const preparePrimary = () => run('primary:prepare', preparePrimaryOcrModel, '准备权重失败');

  const renderPrepareActions = (target: ManagedOcrTarget, modelId: string) => {
    if (target.id === 'primary') {
      const key = `${target.id}:${modelId}`;
      return (
        <Button
          size="small"
          disabled={!!busy}
          loading={busy === key}
          onClick={() => run(key, () => prepareManagedOcr(target.id, modelId), '准备权重失败')}
        >
          {t('准备权重')}
        </Button>
      );
    }
    const downloadKey = `${target.id}:${modelId}:download`;
    const nfsKey = `${target.id}:${modelId}:nfs`;
    const downloadable = modelId !== 'paddleocr-vl-1.6';
    return (
      <>
        {downloadable && (
          <Tooltip title={t('由该节点自己的 Model Hub 直接下载，不经主节点传输')}>
            <Button
              size="small"
              disabled={!!busy}
              loading={busy === downloadKey}
              onClick={() => run(downloadKey, () => prepareManagedOcr(target.id, modelId, 'download'), '准备权重失败')}
            >
              {t('节点下载')}
            </Button>
          </Tooltip>
        )}
        <Tooltip title={target.nfs_available ? t('从主节点共享目录直接读取，不复制文件') : t('节点未挂载共享目录')}>
          <Button
            size="small"
            disabled={!!busy || !target.nfs_available}
            loading={busy === nfsKey}
            onClick={() => run(nfsKey, () => prepareManagedOcr(target.id, modelId, 'nfs'), '准备权重失败')}
          >
            {t('NFS 共享')}
          </Button>
        </Tooltip>
      </>
    );
  };

  const renderManagedModels = (target: ManagedOcrTarget, isPrimary: boolean) => (
    <div className={styles.modelRows}>
      {Object.entries(target.models).map(([modelId, state]) => {
        const card = modelById.get(modelId);
        const info = target.model_progress?.[modelId];
        const percent = progressPercent(info);
        const native = card?.repository || modelId;
        const active = effectiveModel === (target.model_ids?.[modelId] || '');
        const runtimeReady = target.runtime_state === 'ready';
        const isNfs = target.method === 'nfs';
        return (
          <div key={modelId} className={styles.modelRow}>
            <div className={styles.modelName}>
              <span>{card?.name || modelId}</span>
              <span className={styles.modelRepo}>{native}</span>
            </div>
            <div className={styles.modelStatus}>
              {!runtimeReady ? (
                <Tag>{t('等待运行时')}</Tag>
              ) : state === 'ready' ? (
                <>
                  <Tag color="green">{t('模型就绪')}</Tag>
                  {active && <Tag color="blue">{t('当前使用')}</Tag>}
                </>
              ) : state === 'preparing' ? (
                <div className={styles.progressLine}>
                  <Tag color="processing">{t('准备权重中')}</Tag>
                  {percent !== null && (
                    <>
                      <Progress
                        percent={percent}
                        size="small"
                        showInfo={false}
                        className={styles.progressBar}
                      />
                      <span className={styles.progressText}>
                        {formatBytes(info?.bytes_received || 0)}
                        {info?.bytes_total ? ` / ${formatBytes(info.bytes_total)}` : ''}
                      </span>
                    </>
                  )}
                </div>
              ) : state === 'failed' ? (
                <>
                  <Tag color="red">{t('权重准备失败')}</Tag>
                  {renderPrepareActions(target, modelId)}
                </>
              ) : isNfs && !target.nfs_available ? (
                <>
                  <Tag>{t('NFS 挂载不可用')}</Tag>
                  {renderPrepareActions(target, modelId)}
                </>
              ) : (
                <>
                  <Tag>{t('未准备权重')}</Tag>
                  {renderPrepareActions(target, modelId)}
                </>
              )}
            </div>
          </div>
        );
      })}
      {isPrimary && (
        <div className={styles.modelRow}>
          <div className={styles.modelName}>
            <span>{t('主节点默认模型')}</span>
            <span className={styles.modelRepo}>PaddleOCR-VL</span>
          </div>
          <div className={styles.modelStatus}>
            {(() => {
              const primaryCard = models.find((m) => m.source === 'model-hub');
              const state = primaryCard?.provisioning?.state;
              if (state === 'ready') return <Tag color="green">{t('模型就绪')}</Tag>;
              if (state === 'failed') {
                return (
                  <>
                    <Tag color="red">{t('权重准备失败')}</Tag>
                    <Button
                      size="small"
                      loading={busy === 'primary:prepare'}
                      onClick={() => void preparePrimary()}
                    >
                      {t('重试')}
                    </Button>
                  </>
                );
              }
              if (state === 'provisioning') {
                const total = primaryCard?.provisioning?.total_bytes || 0;
                const done = primaryCard?.provisioning?.downloaded_bytes || 0;
                return (
                  <div className={styles.progressLine}>
                    <Tag color="processing">{t('正在准备权重')}</Tag>
                    {total > 0 && (
                      <>
                        <Progress
                          percent={Math.min(100, Math.round((100 * done) / total))}
                          size="small"
                          showInfo={false}
                          className={styles.progressBar}
                        />
                        <span className={styles.progressText}>
                          {formatBytes(done)} / {formatBytes(total)}
                        </span>
                      </>
                    )}
                  </div>
                );
              }
              return <Tag>{t('等待权重')}</Tag>;
            })()}
          </div>
        </div>
      )}
    </div>
  );

  const renderManagedRuntime = (target: ManagedOcrTarget, isPrimary: boolean) => {
    const state = target.runtime_state;
    const needsPlatformFix = state === 'remove_failed' || state === 'failed';
    const ready = state === 'ready';
    const deployDisabled = !!busy || state === 'pending';
    const methodLabel = target.local ? t('目标节点 Model Hub') : t(METHOD_LABELS[target.method] || target.method);
    return (
      <div className={styles.runtimeBlock}>
        <div className={styles.runtimeHead}>
          <span className={styles.runtimeTitle}>{t('托管 Ollama')}</span>
          <Space size={4} wrap>
            <Tag>{methodLabel}</Tag>
            {state === 'ready' ? <Tag color="green">{t('运行时已就绪')}</Tag> :
              state === 'pending' ? <Tag color="processing">{t('正在部署运行时')}</Tag> :
                state === 'remove_failed' ? <Tag color="red">{t('需要平台修复')}</Tag> :
                  state === 'failed' ? <Tag color="red">{t('运行时故障')}</Tag> :
                    state === 'missing' ? <Tag>{t('未部署运行时')}</Tag> :
                      <Tag color="red">{t('运行时未就绪')}</Tag>}
          </Space>
        </div>
        {!isPrimary && (
          <div className={styles.runtimeHint}>
            {t('权重方式由 V-Scheduler 节点设置决定；模型按需逐个准备，不会自动全量传输。')}
          </div>
        )}
        {target.method === 'nfs' && (
          <div className={styles.warnLine}>
            {target.nfs_available
              ? t('NFS 共享：首次加载受共享网络速度影响，跨网节点可能较慢。')
              : t('NFS 挂载不可用：节点上未验证到可用的只读共享挂载。')}
          </div>
        )}
        {!isPrimary && !ready && !needsPlatformFix && (
          <Space size={6} wrap className={styles.runtimeActions}>
            {!target.local && (
              <Button
                size="small"
                disabled={deployDisabled}
                loading={busy === target.id}
                onClick={() => run(target.id, () => ensureManagedOcrRuntime(target.id, 'managed'), '部署 OCR 后端失败')}
              >
                {t('部署 Ollama 后端')}
              </Button>
            )}
            <Button
              size="small"
              disabled={deployDisabled}
              loading={busy === target.id}
              onClick={() => run(target.id, () => ensureManagedOcrRuntime(target.id, 'existing'), '部署 OCR 后端失败')}
            >
              {t('接入已有 Ollama')}
            </Button>
          </Space>
        )}
        {needsPlatformFix && (
          <div className={styles.issueBox}>
            <div className={styles.issueLines}>
              <div><span className={styles.issueKey}>node_id:</span> {target.id}</div>
              <div><span className={styles.issueKey}>state:</span> {state}</div>
              {target.last_error && (
                <div><span className={styles.issueKey}>last_error:</span> {target.last_error}</div>
              )}
              {target.updated_at && (
                <div><span className={styles.issueKey}>updated_at:</span> {target.updated_at}</div>
              )}
            </div>
            <Button
              size="small"
              icon={<CopyOutlined />}
              onClick={() => void copyDiagnostics([
                `node_id: ${target.id}`,
                `name: ${target.name}`,
                `profile: ${target.profile}`,
                `method: ${target.method}`,
                `state: ${state}`,
                target.last_error ? `last_error: ${target.last_error}` : '',
                target.updated_at ? `updated_at: ${target.updated_at}` : '',
              ])}
            >
              {t('复制诊断信息')}
            </Button>
          </div>
        )}
        {ready && renderManagedModels(target, isPrimary)}
      </div>
    );
  };

  const renderNodeCard = (target: ManagedOcrTarget) => {
    const active = Object.values(target.model_ids || {}).includes(effectiveModel);
    return (
      <div key={target.id} className={styles.nodeCard}>
        <div className={styles.nodeHeader}>
          <div className={styles.nodeIdentity}>
            <div className={styles.nodeTitleLine}>
              <strong className={styles.nodeName}>{target.name}</strong>
              {target.profile && <Tag>{target.profile}</Tag>}
              {active && <Tag color="blue">{t('当前使用')}</Tag>}
            </div>
            <div className={styles.nodeMeta}>
              <span>node_id: {target.id}</span>
            </div>
          </div>
        </div>
        {renderManagedRuntime(target, false)}
      </div>
    );
  };

  if (loading && targets === null) return <div className={styles.center}><Spin /></div>;
  if (forbidden) return <Result status="403" title={t('需要平台管理员权限')} />;

  return (
    <div className={styles.page}>
      <div className={styles.header}>
        <div>
          <h1 className={styles.title}>{t('节点管理')}</h1>
          <p className={styles.subtitle}>{t('托管 Ollama 节点：在节点上按需准备 OCR 模型；权重方式由 V-Scheduler 节点设置决定。')}</p>
        </div>
        <Space size={8}>
          <span className={styles.summaryPill}>
            {t('当前 OCR')}: {effectiveModel || '-'}
          </span>
          <Button icon={<ReloadOutlined />} onClick={() => void load()}>{t('刷新')}</Button>
        </Space>
      </div>
      <Alert
        className={styles.alert}
        type="info"
        message={t('准备权重时可选择传输方式：节点下载（分节点自己的 Model Hub 下载）/ NFS 共享（直接读主节点共享目录）；模型按需逐个准备。')}
      />
      {targets === null && (
        <Alert className={styles.alert} type="warning" message={t('暂时无法读取 V-Scheduler 节点')} />
      )}
      <div className={styles.nodeList}>
        {primaryTarget && (
          <div className={styles.nodeCard}>
            <div className={styles.nodeHeader}>
              <div className={styles.nodeIdentity}>
                <div className={styles.nodeTitleLine}>
                  <strong className={styles.nodeName}>{t('主节点')}</strong>
                  <Tag>{t('本机')}</Tag>
                </div>
                <div className={styles.nodeMeta}>
                  <span>{t('默认 OCR 模型')}: {effectiveModel || '-'}</span>
                </div>
              </div>
            </div>
            {renderManagedRuntime(primaryTarget, true)}
          </div>
        )}
        {branchTargets.map(renderNodeCard)}
      </div>
      <div className={styles.sectionHeader}>
        <h2 className={styles.sectionTitle}>{t('OCR 模型')}</h2>
        <span className={styles.sectionHint}>{t('按需选择模型传输到指定节点；不需要全部安装。')}</span>
      </div>
      <div className={styles.modelLegendGrid}>
        {models.map((model) => {
          const modelTargets = managedTargets.filter((target) => model.id in target.models);
          const capabilities = (model.capabilities || []).join(' / ');
          return (
            <Card key={model.id} size="small" className={styles.modelLegendCard}>
              <div className={styles.modelCardHead}>
                <span className={styles.modelCardTitle}>{model.name}</span>
                {model.role && (
                  <span className={styles.modelRole}>{t(ROLE_LABELS[model.role] || model.role)}</span>
                )}
              </div>
              <div className={styles.modelCardMeta}>
                {typeof model.vram_gb === 'number' && `${model.vram_gb} GB`}
                {typeof model.vram_gb === 'number' && capabilities && ' · '}
                {capabilities}
              </div>
              <div className={styles.modelLegendRepo} title={model.repository || ''}>
                {model.source === 'model-hub' ? 'Model Hub' : 'V-Scheduler · Ollama'}
                {model.repository ? ` · ${model.repository}` : ''}
              </div>
              <div className={styles.modelNodeList}>
                {modelTargets.length === 0 && (
                  <span className={styles.sectionHint}>{t('暂无可用节点')}</span>
                )}
                {modelTargets.map((target) => {
                  const state = target.models[model.id];
                  const info = target.model_progress?.[model.id];
                  const percent = progressPercent(info);
                  const isPrimary = target.id === 'primary';
                  const runtimeReady = target.runtime_state === 'ready';
                  const active = effectiveModel === (target.model_ids?.[model.id] || '');
                  const nfsBlocked = target.method === 'nfs' && !target.nfs_available;
                  const canPrepare = runtimeReady
                    && state !== 'ready'
                    && state !== 'preparing';
                  const kindLabel = isPrimary
                    ? t('托管 Ollama')
                    : `${t('托管 Ollama')} · ${METHOD_LABELS[target.method] || target.method}`;
                  return (
                    <div key={target.id} className={styles.modelNodeRow}>
                      <div className={styles.modelNodeLabel}>
                        <span className={styles.modelNodeName}>
                          {isPrimary ? t('主节点') : target.name}
                        </span>
                        <span className={styles.modelNodeKind}>{kindLabel}</span>
                      </div>
                      <div className={styles.modelNodeStatus}>
                        {!runtimeReady ? (
                          <span className={styles.statusMuted}>{t('运行时未就绪')}</span>
                        ) : state === 'ready' ? (
                          <span className={active ? styles.statusActive : styles.statusOk}>
                            {active ? t('当前使用') : t('就绪')}
                          </span>
                        ) : state === 'preparing' ? (
                          <span className={styles.statusProgress}>
                            {t('准备中')}{percent !== null ? ` ${percent}%` : ''}
                          </span>
                        ) : state === 'failed' ? (
                          <span className={styles.statusFail}>{t('失败')}</span>
                        ) : nfsBlocked ? (
                          <span className={styles.statusMuted}>{t('NFS 不可用')}</span>
                        ) : (
                          <span className={styles.statusMuted}>{t('未准备')}</span>
                        )}
                        {canPrepare && renderPrepareActions(target, model.id)}
                      </div>
                    </div>
                  );
                })}
              </div>
            </Card>
          );
        })}
      </div>
      <Tooltip title={t('V-Lens 只负责部署运行时和准备权重；删除模型或撤销运行时请在 V-Scheduler 节点管理操作')}>
        <span className={styles.footerHint}>{t('V-Lens 只负责部署运行时和准备权重；删除模型或撤销运行时请在 V-Scheduler 节点管理操作。')}</span>
      </Tooltip>
    </div>
  );
}

export default NodesPage;
