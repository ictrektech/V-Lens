export interface NodeTarget {
  kind: 'ssh' | 'cluster';
  node_id: string;
  name: string;
  profile: string;
  image: string;
}

export interface NodeDeployment {
  id: string;
  state: string;
  target_kind: string;
  target_id: string;
  node_name: string | null;
  profile: string;
  image: string;
  endpoint: string | null;
  upstream_id: string | null;
  upstream_name: string | null;
  upstream_ready: boolean;
  ocr_active: boolean;
  model_id: string | null;
  /** One model pipeline state shared by the row and the weight dialog. */
  model_state: 'none' | 'waiting' | 'pushing' | 'importing' | 'ready' | 'failed';
  model_progress: number;
  model_downloaded_bytes: number;
  model_total_bytes: number;
  model_message: string;
  ocr_state: 'unregistered' | 'registered';
  last_error: string | null;
}

export interface NodeUpstream {
  id: string;
  name: string;
  protocol: string;
  base_url: string;
  models: Array<Record<string, unknown>>;
}

/** One inventory node merged with the deployment worth acting on. */
export interface NodeRow {
  kind: string;
  node_id: string;
  name: string;
  profile: string;
  image: string;
  deployable: boolean;
  deployment: NodeDeployment | null;
  history_count: number;
}

export interface NodesOverview {
  default_deployment_id: string;
  configured: boolean;
  message: string;
  worker_image: string;
  targets: NodeTarget[];
  deployments: NodeDeployment[];
  nodes: NodeRow[];
  upstreams: NodeUpstream[];
}

export interface DeployWorkerRequest {
  kind: 'ssh' | 'cluster';
  node_id: string;
  profile?: string;
  request_key?: string;
}

export interface AuthMe {
  username: string;
  is_admin: boolean;
}

export interface OcrNodeOption {
  model_id: string;
  deployment_id: string;
  node_name: string;
  profile: string;
}

export interface OcrNodesResponse {
  current: string;
  effective?: string;
  options: OcrNodeOption[];
}

/** Minimal node info for per-invoice selection (user-level endpoint). */
export interface AvailableOcrNode {
  model_id: string;
  node_name: string;
  profile: string;
}

export interface OcrWorkerHealth {
  model: string;
  model_ready: boolean;
  provisioning?: {
    state: 'disabled' | 'waiting' | 'provisioning' | 'ready' | 'failed';
    repository: string;
    downloaded_bytes: number;
    total_bytes: number;
  };
}

export interface ManagedOcrModelProgress {
  state: string;
  bytes_received: number;
  bytes_total: number;
  progress: number | null;
}

export interface ManagedOcrTarget {
  id: string;
  name: string;
  profile: string;
  method: 'download' | 'nfs' | 'ssh';
  runtime_state: string;
  last_error?: string | null;
  updated_at?: string | null;
  local?: boolean;
  nfs_available?: boolean;
  models: Record<string, 'ready' | 'preparing' | 'failed' | 'missing'>;
  model_progress?: Record<string, ManagedOcrModelProgress>;
  model_ids?: Record<string, string>;
}

export type OcrRole = 'fast' | 'standard' | 'precise' | 'fallback';

export interface AutoOcrModel {
  id: string;
  name: string;
  role: OcrRole;
  role_label: string;
  capabilities: string[];
  vram_gb: number;
  load_seconds: number;
  page_seconds: number;
  version: string;
  enabled: boolean;
  ready: boolean;
  hot: boolean;
  scheduler_model: string | null;
  source: string;
}

export interface AutoOcrPlan {
  model_id: string;
  name: string;
  role: OcrRole;
  reason: string;
  chain: Array<{ model_id: string; name: string; role: OcrRole }>;
  missing: string[];
}

export interface AutoOcrStatus {
  mode: 'auto';
  default_model: string;
  models: AutoOcrModel[];
  gate: { low_confidence: number; low_confidence_ratio: number; max_attempts: number };
  plan: AutoOcrPlan | null;
  error: { code: string; message: string } | null;
}

/** What the OCR selector sends to the processing endpoints. */
export interface OcrRequestPayload {
  ocr_mode?: 'auto' | 'manual';
  ocr_model?: string;
  ocr_node?: string;
}
