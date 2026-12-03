import { useEffect, useState } from 'react';
import { Select } from 'antd';
import { listAvailableOcrNodes } from '../services/api';
import type { AvailableOcrNode } from '../types/nodes';

/**
 * Per-invoice OCR node selection. Loads the running worker nodes once and
 * keeps the chosen model id; an empty value means "default engine" (the
 * admin-configured OCR route).
 */
export function useOcrNodes() {
  const [nodes, setNodes] = useState<AvailableOcrNode[]>([]);
  const [ocrNode, setOcrNode] = useState<string>('');

  useEffect(() => {
    let cancelled = false;
    listAvailableOcrNodes()
      .then((rows) => {
        if (!cancelled) setNodes(rows);
      })
      .catch(() => {
        if (!cancelled) setNodes([]);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return { nodes, ocrNode, setOcrNode };
}

interface OcrNodeSelectProps {
  nodes: AvailableOcrNode[];
  value: string;
  onChange: (value: string) => void;
  className?: string;
  style?: React.CSSProperties;
}

export function OcrNodeSelect({
  nodes,
  value,
  onChange,
  className,
  style,
}: OcrNodeSelectProps) {
  return (
    <Select
      className={className}
      style={{ minWidth: 190, ...style }}
      value={value || undefined}
      onChange={(next) => onChange(next || '')}
      allowClear
      placeholder="解析节点：默认引擎"
      options={nodes.map((node) => ({
        value: node.model_id,
        label: `${node.node_name}（${node.profile || 'worker'}）`,
      }))}
      notFoundContent="没有运行中的分节点"
    />
  );
}
