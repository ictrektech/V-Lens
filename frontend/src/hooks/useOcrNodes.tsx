import { useEffect, useMemo, useState } from 'react';
import { Select } from 'antd';
import { getAutoOcrStatus, listAvailableOcrNodes } from '../services/api';
import type {
  AutoOcrStatus,
  AvailableOcrNode,
  OcrRequestPayload,
} from '../types/nodes';

const MODEL_PREFIX = 'model:';
const NODE_PREFIX = 'node:';

export function selectionToPayload(value: string): OcrRequestPayload {
  if (value.startsWith(MODEL_PREFIX)) {
    return { ocr_mode: 'manual', ocr_model: value.slice(MODEL_PREFIX.length) };
  }
  if (value.startsWith(NODE_PREFIX)) {
    return { ocr_mode: 'manual', ocr_node: value.slice(NODE_PREFIX.length) };
  }
  return { ocr_mode: 'auto' };
}

/**
 * Per-invoice OCR selection. An empty value means Auto (local models with the
 * routing and quality gate); manual choices are a local catalog model or a
 * worker node. The payload is what the processing endpoints expect.
 */
export function useOcrNodes() {
  const [nodes, setNodes] = useState<AvailableOcrNode[]>([]);
  const [auto, setAuto] = useState<AutoOcrStatus | null>(null);
  const [selection, setSelection] = useState('');

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      listAvailableOcrNodes().catch(() => [] as AvailableOcrNode[]),
      getAutoOcrStatus().catch(() => null),
    ]).then(([nodeRows, status]) => {
      if (cancelled) return;
      setNodes(nodeRows);
      setAuto(status);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const payload = useMemo(() => selectionToPayload(selection), [selection]);

  const selectedLabel = useMemo(() => {
    if (selection.startsWith(MODEL_PREFIX)) {
      const id = selection.slice(MODEL_PREFIX.length);
      return auto?.models.find((model) => model.id === id)?.name ?? id;
    }
    if (selection.startsWith(NODE_PREFIX)) {
      const id = selection.slice(NODE_PREFIX.length);
      return nodes.find((node) => node.model_id === id)?.node_name ?? id;
    }
    return auto?.plan ? `Auto · ${auto.plan.name}` : 'Auto';
  }, [auto, nodes, selection]);

  return { nodes, auto, selection, setSelection, payload, selectedLabel };
}

interface OcrNodeSelectProps {
  nodes: AvailableOcrNode[];
  auto?: AutoOcrStatus | null;
  value: string;
  onChange: (value: string) => void;
  /** Document extraction pins a worker node only; invoice parsing offers Auto. */
  autoEnabled?: boolean;
  className?: string;
  style?: React.CSSProperties;
}

export function OcrNodeSelect({
  nodes,
  auto,
  value,
  onChange,
  autoEnabled = true,
  className,
  style,
}: OcrNodeSelectProps) {
  const options = useMemo(() => {
    const groups: Array<{
      label: string;
      options: Array<{ value: string; label: string; title?: string; disabled?: boolean }>;
    }> = [];

    if (autoEnabled) {
      const autoLabel = auto?.plan
        ? `Auto（本机）· ${auto.plan.name}`
        : auto?.error
          ? 'Auto（暂无可用模型）'
          : 'Auto（本机）';
      groups.push({
        label: '自动',
        options: [
          {
            value: '',
            label: autoLabel,
            title: auto?.plan?.reason ?? auto?.error?.message ?? '按任务难度自动选择并升级',
          },
        ],
      });
      if (auto?.models.length) {
        groups.push({
          label: '本机模型',
          options: auto.models.map((model) => ({
            value: `${MODEL_PREFIX}${model.id}`,
            label: model.ready
              ? `${model.name} · ${model.role_label}`
              : `${model.name} · 未安装`,
            title: model.ready
              ? `${model.capabilities.join(' / ') || '通用'}${
                  model.vram_gb ? ` · 约 ${model.vram_gb}GB 显存` : ''
                }`
              : '请到节点管理准备权重',
            disabled: !model.ready,
          })),
        });
      }
    }

    if (nodes.length) {
      groups.push({
        label: '其它节点',
        options: nodes.map((node) => ({
          value: `${NODE_PREFIX}${node.model_id}`,
          label: `节点 · ${node.node_name}（${node.profile || 'worker'}）`,
        })),
      });
    }
    return groups;
  }, [auto, autoEnabled, nodes]);

  return (
    <Select
      className={className}
      style={{ minWidth: 230, ...style }}
      value={value}
      onChange={(next) => onChange(next || '')}
      allowClear
      placeholder={autoEnabled ? 'Auto（本机）' : '解析节点：默认引擎'}
      options={options}
      notFoundContent="没有可用的解析模型"
      optionFilterProp="label"
      showSearch
    />
  );
}
