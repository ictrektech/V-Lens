import { useCallback, useEffect, useState } from 'react';
import { Alert, Button, Card, Result, Space, Spin, Tag, message } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import axios from 'axios';
import {
  ensureManagedOcrRuntime,
  extractApiErrorMessage,
  getManagedOcrTargets,
  getNodeAdminMe,
  getOcrModelCards,
  listAvailableOcrNodes,
  prepareManagedOcr,
  preparePrimaryOcrModel,
} from '../services/api';
import type { OcrModelCard } from '../types/invoice';
import type { ManagedOcrTarget } from '../types/nodes';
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
  const [managedTargets, setManagedTargets] = useState<ManagedOcrTarget[] | null>(null);
  const [registered, setRegistered] = useState<Set<string> | null>(null);
  const [managedBusy, setManagedBusy] = useState('');
  const [models, setModels] = useState<OcrModelCard[]>([]);
  const [preparingPrimary, setPreparingPrimary] = useState(false);
  const [loading, setLoading] = useState(true);
  const [forbidden, setForbidden] = useState(false);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      await getNodeAdminMe();
      const [cards, targets, available] = await Promise.all([
        getOcrModelCards(),
        getManagedOcrTargets().catch(() => null),
        listAvailableOcrNodes().catch(() => null),
      ]);
      // A transient scheduler error must not blank the node rows and then
      // bring them back on the next poll; keep the last good snapshot.
      if (targets !== null) setManagedTargets(targets);
      setModels(cards);
      setRegistered(available && new Set(available.map((node) => node.model_id)));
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

  const prepare = async (target: ManagedOcrTarget, model: OcrModelCard) => {
    setManagedBusy(`${target.id}:${model.id}`);
    try {
      await prepareManagedOcr(target.id, model.id);
      message.success(t('已提交权重准备'));
      await load(true);
    } catch (error) {
      message.error(extractApiErrorMessage(error, t('准备权重失败')));
    } finally {
      setManagedBusy('');
    }
  };

  const preparePrimary = async () => {
    setPreparingPrimary(true);
    try {
      const status = await preparePrimaryOcrModel();
      setModels((cards) => cards.map((card) => card.source === 'model-hub' ? { ...card, provisioning: status } : card));
    } catch (error) {
      message.error(extractApiErrorMessage(error, t('准备权重失败')));
    } finally {
      setPreparingPrimary(false);
    }
  };

  const ensureRuntime = async (target: ManagedOcrTarget, mode: 'managed' | 'existing') => {
    setManagedBusy(target.id);
    try {
      await ensureManagedOcrRuntime(target.id, mode);
      await load(true);
    } catch (error) {
      message.error(runtimeErrorText(error, t('部署 OCR 后端失败')));
    } finally {
      setManagedBusy('');
    }
  };

  const copyDiagnostics = async (target: ManagedOcrTarget) => {
    const lines = [
      `node_id: ${target.id}`,
      `name: ${target.name}`,
      `profile: ${target.profile}`,
      `method: ${target.method}`,
      `state: ${target.runtime_state}`,
      target.last_error ? `last_error: ${target.last_error}` : '',
      target.updated_at ? `updated_at: ${target.updated_at}` : '',
      'source: V-Lens（V-Scheduler vrs_ollama_nodes 只读视图，修复需平台处理）',
    ].filter(Boolean);
    try {
      await navigator.clipboard.writeText(lines.join('\n'));
      message.success(t('已复制诊断信息'));
    } catch {
      message.error(t('复制诊断信息失败'));
    }
  };

  if (loading) return <div className={styles.center}><Spin /></div>;
  if (forbidden) return <Result status="403" title={t('需要平台管理员权限')} />;

  return (
    <div className={styles.page}>
      <div className={styles.header}>
        <div>
          <h1 className={styles.title}>{t('节点管理')}</h1>
          <p className={styles.subtitle}>{t('通过 V-Scheduler 在节点上准备 OCR 模型。')}</p>
        </div>
        <Button icon={<ReloadOutlined />} onClick={() => void load()}>{t('刷新')}</Button>
      </div>
      <Alert className={styles.alert} type="info" message={t('权重就绪后自动注册到 V-Scheduler。默认使用主节点。')} />
      {managedTargets === null && (
        <Alert className={styles.alert} type="warning" message={t('暂时无法读取 V-Scheduler 节点')} />
      )}
      <div className={styles.nodeList}>
        {managedTargets?.filter((target) => target.id !== 'primary').map((target) => {
          const state = target.runtime_state;
          const needsPlatformFix = state === 'remove_failed' || state === 'failed';
          const hideDeploy = state === 'ready' || needsPlatformFix;
          const deployDisabled = !!managedBusy || state === 'pending';
          return (
            <div key={target.id} className={styles.nodeRow}>
              <div className={styles.nodeMain}>
                <strong>{target.name}</strong>
                <Tag>{target.profile}</Tag>
              </div>
              {state === 'ready' ? <Tag color="green">{t('Ollama 已就绪')}</Tag> :
                state === 'pending' ? <Tag color="processing">{t('正在部署 OCR 后端')}</Tag> :
                  state === 'remove_failed' ? <Tag color="red">{t('需要平台修复')}</Tag> :
                    state === 'failed' ? <Tag color="red">{t('运行时故障')}</Tag> :
                      state === 'missing' ? <Tag>{t('未部署运行时')}</Tag> :
                        <Tag color="red">{t('运行时未就绪')}</Tag>}
              <div className={styles.nodeActions}>
                {!hideDeploy && (
                  <>
                    {!target.local && (
                      <Button size="small" disabled={deployDisabled}
                        onClick={() => void ensureRuntime(target, 'managed')}>{t('部署 Ollama 后端')}</Button>
                    )}
                    <Button size="small" disabled={deployDisabled}
                      onClick={() => void ensureRuntime(target, 'existing')}>{t('接入已有 Ollama')}</Button>
                  </>
                )}
              </div>
              {needsPlatformFix && (
                <div className={styles.runtimeIssue}>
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
                  <Button size="small" onClick={() => void copyDiagnostics(target)}>
                    {t('复制诊断信息')}
                  </Button>
                </div>
              )}
            </div>
          );
        })}
      </div>
      <h2 className={styles.title}>{t('OCR 模型')}</h2>
      <div className={styles.modelCards}>
        {models.map((model) => (
          <Card key={model.id} size="small" title={model.name} className={styles.modelCard}>
            <Space direction="vertical" size="small">
              <Space wrap size={4}>
                {model.role && (
                  <Tag color="blue">
                    {{ fast: '快速', standard: '标准', precise: '精细', fallback: '兜底' }[model.role]}
                  </Tag>
                )}
                {model.capabilities?.map((capability) => (
                  <Tag key={capability}>{capability}</Tag>
                ))}
                {typeof model.vram_gb === 'number' && (
                  <span className={styles.modelMetaText}>
                    {model.vram_gb > 0 ? `${model.vram_gb} GB` : '0 GB'}
                  </span>
                )}
                {model.source === 'scheduler-ollama' && model.ready === false && (
                  <Tag>{t('本机未安装')}</Tag>
                )}
              </Space>
              {model.source === 'scheduler-ollama' ? (
                <>
                  <Tag>V-Scheduler · Ollama</Tag>
                  <code>{model.repository}</code>
                  {managedTargets?.map((target) => {
                    const state = target.models[model.id];
                    const modelId = `manual/${model.id}--${target.id}`;
                    const runtimeReady = target.runtime_state === 'ready';
                    return (
                      <div key={target.id} className={styles.modelRow}>
                        <span className={styles.modelNode}>
                          {target.id === 'primary' ? t('主节点') : target.name}
                        </span>
                        <Tag className={styles.modelMethod}>
                          {target.method === 'download' ? t('节点下载') : target.method.toUpperCase()}
                        </Tag>
                        <div className={styles.modelState}>
                          {!runtimeReady ? (
                            <Tag color="red">{t('运行时未就绪')}</Tag>
                          ) : state === 'ready' ? (
                            <>
                              <Tag color="green">{t('模型就绪')}</Tag>
                              {registered?.has(modelId) ? (
                                <Tag color="green">{t('已注册')}</Tag>
                              ) : (
                                <Tag>{t(registered ? '等待自动注册' : '注册状态暂不可用')}</Tag>
                              )}
                            </>
                          ) : state === 'preparing' ? (
                            <Tag color="processing">{t('正在准备权重')}</Tag>
                          ) : target.method === 'nfs' ? (
                            <Tag>{t(target.nfs_available ? '等待主节点权重自动登记' : 'NFS 挂载不可用')}</Tag>
                          ) : state ? (
                            <Button size="small" disabled={!!managedBusy}
                              loading={managedBusy === `${target.id}:${model.id}`}
                              onClick={() => void prepare(target, model)}>
                              {t(state === 'failed' ? '重试' : target.method === 'download' ? '节点下载' : '准备权重')}
                            </Button>
                          ) : (
                            <Tag>{t('模型状态暂不可用')}</Tag>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </>
              ) : (
                <>
                  <Space wrap>
                    <Tag>{model.runtime === 'paddleocr' ? 'PaddleOCR · CPU' : 'Ollama · GGUF'}</Tag>
                    {model.primary && <Tag>{t('主节点')}</Tag>}
                  </Space>
                  {model.repository
                    ? <span>Model Hub · <code>{model.repository}</code></span>
                    : <span>{t('权重随应用提供')}</span>}
                  {model.source === 'bundled' ? (
                    model.ready === false ? (
                      <Tag color="red">{t('本机不可用')}</Tag>
                    ) : (
                      <Tag color="green">{t('模型就绪')}</Tag>
                    )
                  ) : model.provisioning?.state === 'ready' ? (
                    <Tag color="green">{t('模型就绪')}</Tag>
                  ) : model.provisioning?.state === 'failed' ? (
                    <Button loading={preparingPrimary} onClick={() => void preparePrimary()}>{t('重试')}</Button>
                  ) : model.provisioning?.state === 'provisioning' ? (
                    <Tag color="processing">
                      {t('正在准备权重')}
                      {model.provisioning.total_bytes > 0 && ` ${Math.min(100, Math.round(100 * model.provisioning.downloaded_bytes / model.provisioning.total_bytes))}%`}
                    </Tag>
                  ) : (
                    <Tag>{t('等待权重')}</Tag>
                  )}
                </>
              )}
            </Space>
          </Card>
        ))}
      </div>
    </div>
  );
}

export default NodesPage;
