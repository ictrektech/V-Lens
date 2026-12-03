import { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Empty,
  Modal,
  Popconfirm,
  Progress,
  Result,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
  message,
} from 'antd';
import {
  CloudServerOutlined,
  CloudUploadOutlined,
  DeleteOutlined,
  LinkOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
} from '@ant-design/icons';
import type { ColumnsType } from 'antd/es/table';
import axios from 'axios';
import {
  checkWorkerNodeHealth,
  deleteWorkerNode,
  deployWorkerNode,
  extractApiErrorMessage,
  getNodesOverview,
  getOcrModelCards,
  preparePrimaryOcrModel,
  selectDefaultOcrNode,
  prepareWorkerWeights,
  startWorkerNode,
  stopWorkerNode,
} from '../services/api';
import type { OcrModelCard } from '../types/invoice';
import type { NodeRow, NodesOverview, OcrWorkerHealth } from '../types/nodes';
import { useI18n } from '../i18n/LocaleContext';
import styles from './NodesPage.module.css';

const STATE_LABELS: Record<string, { color: string; label: string }> = {
  running: { color: 'green', label: '运行中' },
  pending: { color: 'gold', label: '部署中' },
  failed: { color: 'red', label: '失败' },
  stopping: { color: 'orange', label: '停止中' },
  stopped: { color: 'default', label: '已停止' },
  deleting: { color: 'orange', label: '删除中' },
  removed: { color: 'default', label: '已移除' },
  cleanup_failed: { color: 'red', label: '清理失败' },
};

/** A fresh deploy makes sense without an active record to restart instead. */
function deployable_state(row: NodeRow): boolean {
  return (
    !row.deployment ||
    ['removed', 'failed', 'cleanup_failed'].includes(row.deployment.state)
  );
}

type ModelPhase = 'none' | 'waiting' | 'pushing' | 'importing' | 'ready' | 'failed';

/** The only place the model/weight state is rendered, shared by the row,
 * the weight dialog and the primary-node card. */
function ModelStatusTag({
  phase,
  progress,
  registered,
  message,
  verb = '推送中',
}: {
  phase: ModelPhase;
  progress: number;
  registered: boolean;
  message?: string;
  verb?: string;
}) {
  if (phase === 'pushing') {
    return <Tag color="processing" title={message}>{verb} {progress}%</Tag>;
  }
  if (phase === 'importing') {
    return <Tag color="processing" title={message}>模型导入中</Tag>;
  }
  if (phase === 'ready') {
    return <Tag color="green" title={message}>{registered ? 'OCR 已注册' : '模型就绪'}</Tag>;
  }
  if (phase === 'failed') {
    return <Tag color="red" title={message}>模型失败</Tag>;
  }
  if (phase === 'waiting') {
    return <Tag title={message}>等待推送</Tag>;
  }
  return <Tag>未部署</Tag>;
}

function NodesPage() {
  const { t } = useI18n();
  const [weights, setWeights] = useState<{
    id: string;
    name: string;
    health: OcrWorkerHealth;
    model?: NodeRow['deployment'];
  } | null>(null);
  const [retrying, setRetrying] = useState(false);
  const [models, setModels] = useState<OcrModelCard[]>([]);
  const [preparingPrimary, setPreparingPrimary] = useState(false);
  const [overview, setOverview] = useState<NodesOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [forbidden, setForbidden] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const [data, cards] = await Promise.all([getNodesOverview(), getOcrModelCards().catch(() => [])]);
      setModels(Array.isArray(cards) ? cards : []);
      setOverview(data);
      setForbidden(false);
    } catch (error) {
      if (axios.isAxiosError(error) && error.response?.status === 403) {
        setForbidden(true);
      } else if (!quiet) {
        message.error(extractApiErrorMessage(error, '加载节点信息失败'));
      }
    } finally {
      if (!quiet) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(true), 15_000);
    return () => window.clearInterval(timer);
  }, [load]);

  const rowKey = (row: NodeRow) => `${row.kind}:${row.node_id}`;

  const handleDeploy = async (row: NodeRow) => {
    setBusyKey(rowKey(row));
    try {
      await deployWorkerNode({
        kind: row.kind as 'ssh' | 'cluster',
        node_id: row.node_id,
        profile: row.profile,
      });
      message.success('已提交部署，等待节点启动');
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '部署失败'));
    } finally {
      setBusyKey(null);
    }
  };

  const handlePreparePrimary = async () => {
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

  const handleSelect = async (row?: NodeRow) => {
    setBusyKey(row ? rowKey(row) : 'primary');
    try {
      await selectDefaultOcrNode(row?.deployment?.id ?? '');
      message.success(t('已更新默认 OCR 节点'));
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, t('切换 OCR 节点失败')));
    } finally {
      setBusyKey(null);
    }
  };

  const handleHealth = async (row: NodeRow) => {
    if (!row.deployment) return;
    setBusyKey(rowKey(row));
    try {
      const health = await checkWorkerNodeHealth(row.deployment.id);
      setWeights({ id: row.deployment.id, name: row.name, health, model: row.deployment });
    } catch (error) {
      message.error(extractApiErrorMessage(error, '节点健康检查失败'));
    } finally {
      setBusyKey(null);
    }
  };

  const retryWeights = async () => {
    if (!weights) return;
    setRetrying(true);
    try {
      await prepareWorkerWeights(weights.id);
      const health = await checkWorkerNodeHealth(weights.id);
      setWeights({ ...weights, health });
      void load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, t('准备 OCR 权重失败')));
    } finally {
      setRetrying(false);
    }
  };

  const handleStop = async (row: NodeRow) => {
    if (!row.deployment) return;
    setBusyKey(rowKey(row));
    try {
      await stopWorkerNode(row.deployment.id);
      message.success(
        row.deployment.ocr_active
          ? '已停止节点，OCR 已恢复默认上游'
          : '已停止节点',
      );
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '停止节点失败'));
    } finally {
      setBusyKey(null);
    }
  };

  const handleStart = async (row: NodeRow) => {
    if (!row.deployment) return;
    setBusyKey(rowKey(row));
    try {
      await startWorkerNode(row.deployment.id);
      message.success('已启动节点，可重新设为 OCR 节点');
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '启动节点失败'));
    } finally {
      setBusyKey(null);
    }
  };

  const handleDelete = async (row: NodeRow) => {
    if (!row.deployment) return;
    setBusyKey(rowKey(row));
    try {
      await deleteWorkerNode(row.deployment.id);
      message.success('节点的部署记录已删除');
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '删除节点部署失败'));
    } finally {
      setBusyKey(null);
    }
  };

  const modalModel = weights
    ? overview?.nodes.find((row) => row.deployment?.id === weights.id)?.deployment ?? weights.model
    : undefined;
  const modalPhase: ModelPhase = modalModel?.model_state ?? (
    weights?.health.model_ready ? 'ready'
      : weights?.health.provisioning?.state === 'failed' ? 'failed'
        : weights?.health.provisioning?.state === 'provisioning' ? 'importing'
          : 'waiting'
  );
  const modalProgress = modalModel?.model_progress ?? 0;

  const columns: ColumnsType<NodeRow> = [
    {
      title: '节点',
      dataIndex: 'name',
      key: 'node',
      render: (_: unknown, row) => (
        <div>
          <div className={styles.nodeName}>{row.name}</div>
          <div className={styles.nodeMeta}>
            {row.kind} · {row.node_id}
          </div>
        </div>
      ),
    },
    {
      title: '配置',
      dataIndex: 'profile',
      key: 'profile',
      render: (_: unknown, row) => (
        <div>
          <div>{row.profile || '-'}</div>
          <div className={styles.nodeMeta}>{row.image || '-'}</div>
        </div>
      ),
    },
    {
      title: '状态',
      key: 'state',
      render: (_: unknown, row) => {
        const deployment = row.deployment;
        if (!deployment) {
          return <Tag>未部署</Tag>;
        }
        const meta =
          STATE_LABELS[deployment.state] || {
            color: 'default',
            label: deployment.state,
          };
        const state = (
          <Tag color={meta.color}>
            {meta.label}
            {deployment.last_error ? '（有错误）' : ''}
          </Tag>
        );
        return row.history_count > 1 ? (
          <Tooltip
            title={`该节点共有 ${row.history_count} 条部署记录，已折叠为当前一条。`}
          >
            {state}
          </Tooltip>
        ) : (
          state
        );
      },
    },
    {
      title: 'OCR 节点',
      key: 'upstream',
      render: (_: unknown, row) => {
        const deployment = row.deployment;
        if (!deployment) {
          return <ModelStatusTag phase="none" progress={0} registered={false} />;
        }
        if (deployment.ocr_active) {
          return (
            <div>
              <Tag color="green" icon={<LinkOutlined />}>
                当前 OCR 节点
              </Tag>
              <ModelStatusTag
                phase={deployment.model_state}
                progress={deployment.model_progress}
                registered={deployment.ocr_state === 'registered'}
                message={deployment.model_message}
              />
              {deployment.model_id && (
                <div className={styles.nodeMeta}>{deployment.model_id}</div>
              )}
            </div>
          );
        }
        if (deployment.state === 'running' && deployment.endpoint) {
          return (
            <ModelStatusTag
              phase={deployment.model_state}
              progress={deployment.model_progress}
              registered={deployment.ocr_state === 'registered'}
              message={deployment.model_message}
            />
          );
        }
        return <ModelStatusTag phase="none" progress={0} registered={false} />;
      },
    },
    {
      title: '地址',
      key: 'endpoint',
      render: (_: unknown, row) =>
        row.deployment?.endpoint ? (
          <code className={styles.endpoint}>{row.deployment.endpoint}</code>
        ) : (
          '-'
        ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 420,
      render: (_: unknown, row) => {
        const deployment = row.deployment;
        const busy = busyKey === rowKey(row);
        return (
          <Space size="small" wrap>
            {deployable_state(row) ? (
              <Popconfirm
                title={`把 worker 部署到节点 ${row.name}？`}
                description={`镜像：${row.image || '未配置'}`}
                disabled={!row.deployable}
                onConfirm={() => void handleDeploy(row)}
              >
                <Button
                  size="small"
                  type="primary"
                  icon={<CloudUploadOutlined />}
                  loading={busy}
                  disabled={!row.deployable || !row.image}
                >
                  部署
                </Button>
              </Popconfirm>
            ) : deployment?.state === 'running' ? (
              <Button
                size="small"
                icon={<PauseCircleOutlined />}
                loading={busy}
                onClick={() => void handleStop(row)}
              >
                停止
              </Button>
            ) : (
              <Button
                size="small"
                icon={<PlayCircleOutlined />}
                loading={busy}
                disabled={deployment?.state === 'pending' || deployment?.state === 'deleting'}
                onClick={() => void handleStart(row)}
              >
                启动
              </Button>
            )}
            <Tooltip title={t('OCR 模型与权重')}>
              <Button
                size="small"
                icon={<SafetyCertificateOutlined />}
                loading={busy}
                onClick={() => void handleHealth(row)}
                disabled={!deployment?.endpoint}
              >
                {t('模型权重')}
              </Button>
            </Tooltip>
            <Button
              size="small"
              icon={<CloudServerOutlined />}
              loading={busy}
              disabled={!deployment?.upstream_ready || deployment.state !== 'running' || deployment.ocr_active}
              onClick={() => void handleSelect(row)}
            >
              {t('设为默认 OCR 节点')}
            </Button>
            {deployment && (
              <Popconfirm
                title="删除这个节点的部署记录？"
                description="如果它是当前 OCR 节点，会恢复默认 OCR 上游；正在处理的请求可能失败。"
                onConfirm={() => void handleDelete(row)}
              >
                <Button size="small" danger icon={<DeleteOutlined />} loading={busy}>
                  删除
                </Button>
              </Popconfirm>
            )}
          </Space>
        );
      },
    },
  ];

  if (loading) {
    return (
      <div className={styles.center}>
        <Spin />
      </div>
    );
  }

  if (forbidden) {
    return (
      <Result
        status="403"
        title="需要平台管理员权限"
        subTitle="节点管理只对 VOS 系统管理员开放。"
      />
    );
  }

  return (
    <div className={styles.page}>
      <div className={styles.header}>
        <div>
          <h1 className={styles.title}>节点管理</h1>
          <p className={styles.subtitle}>
            从 V-Scheduler 读取分节点，部署 OCR 后端并查看模型权重。
          </p>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={() => void load()}>
            刷新
          </Button>
        </Space>
      </div>

      {!overview?.configured && (
        <Alert
          type="warning"
          showIcon
          className={styles.alert}
          message="尚未配置 worker 镜像"
          description="请设置 V_LENS_WORKER_IMAGE（可选 V_LENS_WORKER_IMAGES 按 profile 映射），并确保主节点可以访问 V-Scheduler 管理接口。"
        />
      )}

      {overview?.configured && (overview?.nodes ?? []).length === 0 && (
        <Alert
          type="info"
          showIcon
          className={styles.alert}
          message="没有可管理的节点"
          description="V-Scheduler 没有返回节点清单，或当前应用没有这些节点的部署授权。"
        />
      )}

      {overview?.message && overview.message !== 'NODE_WORKER_IMAGE_NOT_CONFIGURED' && (
        <Alert
          type="error"
          showIcon
          className={styles.alert}
          message="读取调度器信息失败"
          description={overview.message}
        />
      )}

      <Alert
        className={styles.alert}
        type="info"
        message={t('主节点 OCR')}
        action={<Button
          size="small"
          disabled={!overview?.default_deployment_id}
          loading={busyKey === 'primary'}
          onClick={() => void handleSelect()}
        >{t('使用主节点')}</Button>}
        description={t('权重就绪后自动注册到 V-Scheduler。默认使用主节点。')}
      />
      <h2 className={styles.title}>{t('OCR 模型')}</h2>
      <div className={styles.modelCards}>
        {models.map((model) => {
          const status = model.provisioning;
          return (
            <Card key={model.id} size="small" title={model.name}>
              <Space direction="vertical" size="small">
                <Space wrap>
                  <Tag>{model.runtime === 'paddleocr' ? 'PaddleOCR · CPU' : 'Ollama · GGUF'}</Tag>
                  {model.primary && <Tag>{t('主节点')}</Tag>}
                  {model.branch && <Tag>{t('分节点')}</Tag>}
                </Space>
                {model.repository
                  ? <span>Model Hub · <code>{model.repository}</code></span>
                  : <span>{t('权重随应用提供')}</span>}
                <ModelStatusTag
                  phase={!status ? 'waiting' : status.state === 'ready' ? 'ready' :
                    status.state === 'failed' ? 'failed' : 'pushing'}
                  progress={status?.total_bytes
                    ? Math.min(100, Math.round(100 * status.downloaded_bytes / status.total_bytes))
                    : 0}
                  registered={false}
                  verb="准备中"
                />
                {status?.state === 'failed' && (
                  <Button loading={preparingPrimary} onClick={() => void handlePreparePrimary()}>
                    {t('准备权重')}
                  </Button>
                )}
                {model.branch && (overview?.nodes ?? []).filter((row) => row.deployment?.endpoint).map((row) => (
                  <Button key={rowKey(row)} size="small" type="link" onClick={() => void handleHealth(row)}>
                    {row.name} · {row.profile} · {t('模型权重')}
                  </Button>
                ))}
              </Space>
            </Card>
          );
        })}
      </div>
      <Table<NodeRow>
        rowKey={rowKey}
        columns={columns}
        dataSource={overview?.nodes ?? []}
        pagination={false}
        locale={{
          emptyText: (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="V-Scheduler 还没有登记任何节点"
            />
          ),
        }}
      />
      <Modal
        title={t('OCR 模型与权重')}
        open={weights !== null}
        onCancel={() => setWeights(null)}
        footer={null}
      >
        {weights && (
          <Space direction="vertical">
            <strong>{weights.name}</strong>
            <span>{weights.health.model}</span>
            {weights.health.provisioning?.repository && <code>{weights.health.provisioning.repository}</code>}
            <ModelStatusTag
              phase={modalPhase}
              progress={modalProgress}
              registered={modalModel?.ocr_state === 'registered'}
              message={modalModel?.model_message}
            />
            {modalPhase === 'pushing' && !!modalModel?.model_total_bytes && (
              <Progress percent={modalProgress} />
            )}
            <Space>
              <Button onClick={async () => {
                try {
                  const health = await checkWorkerNodeHealth(weights.id);
                  setWeights({ ...weights, health });
                  void load();
                } catch (error) {
                  message.error(extractApiErrorMessage(error, t('加载节点信息失败')));
                }
              }}>{t('刷新')}</Button>
              {(modalPhase === 'waiting' || modalPhase === 'failed' || modalPhase === 'none') && (
                <Button type="primary" loading={retrying} onClick={() => void retryWeights()}>{t('准备权重')}</Button>
              )}
            </Space>
          </Space>
        )}
      </Modal>
    </div>
  );
}

export default NodesPage;
