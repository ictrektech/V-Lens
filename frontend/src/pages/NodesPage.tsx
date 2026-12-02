import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Empty,
  Modal,
  Popconfirm,
  Result,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
  message,
} from 'antd';
import {
  CloudServerOutlined,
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
  registerWorkerNode,
  startWorkerNode,
  stopWorkerNode,
} from '../services/api';
import type { NodeDeployment, NodeTarget, NodesOverview } from '../types/nodes';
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

function NodesPage() {
  const [overview, setOverview] = useState<NodesOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [forbidden, setForbidden] = useState(false);
  const [deployOpen, setDeployOpen] = useState(false);
  const [deployTargetKey, setDeployTargetKey] = useState<string>();
  const [deploying, setDeploying] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await getNodesOverview();
      setOverview(data);
      setForbidden(false);
    } catch (error) {
      if (axios.isAxiosError(error) && error.response?.status === 403) {
        setForbidden(true);
      } else {
        message.error(extractApiErrorMessage(error, '加载节点信息失败'));
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const targets = overview?.targets ?? [];

  const targetOptions = useMemo(
    () =>
      targets.map((target) => ({
        value: `${target.kind}:${target.node_id}`,
        label: `${target.name} · ${target.profile} · ${target.kind}`,
      })),
    [targets],
  );

  const selectedTarget = useMemo<NodeTarget | undefined>(() => {
    if (!deployTargetKey) return undefined;
    return targets.find(
      (target) => `${target.kind}:${target.node_id}` === deployTargetKey,
    );
  }, [deployTargetKey, targets]);

  const handleDeploy = async () => {
    if (!selectedTarget) {
      message.warning('请选择节点');
      return;
    }
    setDeploying(true);
    try {
      await deployWorkerNode({
        kind: selectedTarget.kind,
        node_id: selectedTarget.node_id,
        profile: selectedTarget.profile,
      });
      message.success('已提交部署，等待节点启动');
      setDeployOpen(false);
      setDeployTargetKey(undefined);
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '部署失败'));
    } finally {
      setDeploying(false);
    }
  };

  const handleRegister = async (row: NodeDeployment) => {
    setBusyId(row.id);
    try {
      await registerWorkerNode(row.id);
      message.success('已把 OCR 切换到该节点');
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '切换 OCR 节点失败'));
    } finally {
      setBusyId(null);
    }
  };

  const handleHealth = async (row: NodeDeployment) => {
    setBusyId(row.id);
    try {
      const health = await checkWorkerNodeHealth(row.id);
      const ready = health.model_ready === true ? '模型就绪' : '模型未就绪';
      message.success(`节点可用：${ready}`);
    } catch (error) {
      message.error(extractApiErrorMessage(error, '节点健康检查失败'));
    } finally {
      setBusyId(null);
    }
  };

  const handleStop = async (row: NodeDeployment) => {
    setBusyId(row.id);
    try {
      await stopWorkerNode(row.id);
      message.success(
        row.ocr_active ? '已停止节点，OCR 已恢复默认上游' : '已停止节点',
      );
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '停止节点失败'));
    } finally {
      setBusyId(null);
    }
  };

  const handleStart = async (row: NodeDeployment) => {
    setBusyId(row.id);
    try {
      await startWorkerNode(row.id);
      message.success('已启动节点，可重新设为 OCR 节点');
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '启动节点失败'));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (row: NodeDeployment) => {
    setBusyId(row.id);
    try {
      await deleteWorkerNode(row.id);
      message.success('节点已删除');
      await load();
    } catch (error) {
      message.error(extractApiErrorMessage(error, '删除节点失败'));
    } finally {
      setBusyId(null);
    }
  };

  const columns: ColumnsType<NodeDeployment> = [
    {
      title: '节点',
      dataIndex: 'node_name',
      key: 'node',
      render: (_: unknown, row) => (
        <div>
          <div className={styles.nodeName}>{row.node_name || row.target_id}</div>
          <div className={styles.nodeMeta}>
            {row.target_kind} · {row.target_id}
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
          <div className={styles.nodeMeta}>{row.image}</div>
        </div>
      ),
    },
    {
      title: '状态',
      dataIndex: 'state',
      key: 'state',
      render: (state: string) => {
        const meta = STATE_LABELS[state] || { color: 'default', label: state };
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: 'OCR 节点',
      key: 'upstream',
      render: (_: unknown, row) =>
        row.ocr_active ? (
          <div>
            <Tag color="green" icon={<LinkOutlined />}>
              当前 OCR 节点
            </Tag>
            {row.model_id && <div className={styles.nodeMeta}>{row.model_id}</div>}
          </div>
        ) : row.state === 'running' && row.endpoint ? (
          <Tag>未选中</Tag>
        ) : (
          <Tag>未就绪</Tag>
        ),
    },
    {
      title: '地址',
      dataIndex: 'endpoint',
      key: 'endpoint',
      render: (endpoint: string | null) =>
        endpoint ? <code className={styles.endpoint}>{endpoint}</code> : '-',
    },
    {
      title: '操作',
      key: 'actions',
      width: 380,
      render: (_: unknown, row) => (
        <Space size="small">
          <Tooltip title="检查 worker 与模型状态">
            <Button
              size="small"
              icon={<SafetyCertificateOutlined />}
              loading={busyId === row.id}
              onClick={() => void handleHealth(row)}
              disabled={!row.endpoint}
            >
              检查
            </Button>
          </Tooltip>
          {row.state === 'running' ? (
            <Button
              size="small"
              icon={<PauseCircleOutlined />}
              loading={busyId === row.id}
              onClick={() => void handleStop(row)}
            >
              停止
            </Button>
          ) : (
            <Button
              size="small"
              icon={<PlayCircleOutlined />}
              loading={busyId === row.id}
              disabled={row.state === 'pending' || row.state === 'deleting'}
              onClick={() => void handleStart(row)}
            >
              启动
            </Button>
          )}
          <Button
            size="small"
            type="primary"
            icon={<CloudServerOutlined />}
            loading={busyId === row.id}
            disabled={
              !row.endpoint || row.state !== 'running' || row.ocr_active
            }
            onClick={() => void handleRegister(row)}
          >
            设为 OCR 节点
          </Button>
          <Popconfirm
            title="删除这个 worker 节点？"
            description="如果它是当前 OCR 节点，会恢复默认 OCR 上游；正在处理的请求可能失败。"
            onConfirm={() => void handleDelete(row)}
          >
            <Button
              size="small"
              danger
              icon={<DeleteOutlined />}
              loading={busyId === row.id}
            >
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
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
            把同一个 GPU 镜像部署到分节点，注册为 V-Scheduler 的 OCR 上游。
          </p>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={() => void load()}>
            刷新
          </Button>
          <Button
            type="primary"
            icon={<CloudServerOutlined />}
            disabled={!overview?.configured || targets.length === 0}
            onClick={() => setDeployOpen(true)}
          >
            部署节点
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

      {overview?.configured && targets.length === 0 && (
        <Alert
          type="info"
          showIcon
          className={styles.alert}
          message="没有可部署的节点"
          description="V-Scheduler 没有返回匹配该镜像的节点，或当前应用没有这些节点的部署授权。"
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

      <Table<NodeDeployment>
        rowKey="id"
        columns={columns}
        dataSource={overview?.deployments ?? []}
        pagination={false}
        locale={{
          emptyText: (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="还没有部署 OCR worker"
            />
          ),
        }}
      />

      <Modal
        title="部署 OCR worker"
        open={deployOpen}
        onCancel={() => setDeployOpen(false)}
        onOk={() => void handleDeploy()}
        confirmLoading={deploying}
        okText="部署"
        cancelText="取消"
      >
        <Space direction="vertical" size="middle" className={styles.modalBody}>
          <div className={styles.modalHint}>
            部署后会在目标节点启动同一个 GPU 镜像的 worker 模式。模型从共享盘读取，不随镜像分发。
          </div>
          <Select
            className={styles.select}
            placeholder="选择分节点"
            value={deployTargetKey}
            options={targetOptions}
            onChange={setDeployTargetKey}
            showSearch
            optionFilterProp="label"
          />
          {selectedTarget && (
            <div className={styles.targetSummary}>
              <div>
                <span className={styles.summaryKey}>镜像</span>
                <code>{selectedTarget.image}</code>
              </div>
              <div>
                <span className={styles.summaryKey}>配置</span>
                {selectedTarget.profile}
              </div>
            </div>
          )}
        </Space>
      </Modal>
    </div>
  );
}

export default NodesPage;
