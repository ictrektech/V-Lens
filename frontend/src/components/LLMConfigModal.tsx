import { useState, useEffect, useMemo, useRef } from 'react';
import { Button, Select, Spin, Switch, message } from 'antd';
import { useI18n } from '../i18n/LocaleContext';
import {
  getLLMStatus,
  getVSchedulerModels,
  configureLLM,
  disableLLM,
  getOcrNodeOptions,
  setOcrNodeSelection,
  testLLMConfig,
} from '../services/api';
import type { OcrNodeOption } from '../types/nodes';
import type {
  LLMStatusResponse,
  ProviderPresetInfo,
  VSchedulerModelInfo,
} from '../types/invoice';
import styles from './LLMConfigModal.module.css';

interface LLMConfigModalProps {
  open: boolean;
  isAdmin?: boolean;
  onClose: () => void;
  onConfigured?: () => Promise<void> | void;
}

interface TestFeedback {
  state: 'idle' | 'testing' | 'success' | 'error';
  message: string;
  responseTimeMs?: number;
}

const OFFLINE_ID = 'ocr_only';
const V_SCHEDULER_ID = 'v_scheduler';

export default function LLMConfigModal({
  open,
  isAdmin = false,
  onClose,
  onConfigured,
}: LLMConfigModalProps) {
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<LLMStatusResponse | null>(null);
  const [vModels, setVModels] = useState<VSchedulerModelInfo[]>([]);
  const [vModelsLoading, setVModelsLoading] = useState(false);
  const [ocrNodes, setOcrNodes] = useState<OcrNodeOption[]>([]);
  const [currentOcrModel, setCurrentOcrModel] = useState('');
  const [savedOcrModel, setSavedOcrModel] = useState('');
  const [savingOcrNode, setSavingOcrNode] = useState(false);

  const [selectedProvider, setSelectedProvider] = useState<string>(OFFLINE_ID);
  const [apiKey, setApiKey] = useState('');
  const [model, setModel] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [supportsVision, setSupportsVision] = useState(true);
  const [configToken, setConfigToken] = useState('');
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [testFeedback, setTestFeedback] = useState<TestFeedback>({
    state: 'idle',
    message: '配置更改仅在点击「保存并启用」后生效',
  });

  const { t, language, setLanguage, locale, vosLocale } = useI18n();
  const testSeqRef = useRef(0);

  const presets: ProviderPresetInfo[] = useMemo(() => status?.presets || [], [status]);
  const recommendedPresets = useMemo(
    () => presets.filter((p) => p.recommended),
    [presets]
  );
  const domesticPresets = useMemo(
    () => presets.filter((p) => !p.recommended && p.category === 'domestic'),
    [presets]
  );
  const intlPresets = useMemo(
    () =>
      presets.filter(
        (p) => !p.recommended && (p.category === 'global' || p.category === 'custom')
      ),
    [presets]
  );

  const selectedPreset = useMemo(
    () => presets.find((p) => p.id === selectedProvider) || null,
    [presets, selectedProvider]
  );

  // Auto is a routing mode, not a platform model: prepend it so the OCR
  // group exposes the default behaviour as an explicit choice. The catalog's
  // own `auto` entry is skipped to avoid a duplicated card.
  const ocrModels = useMemo(
    () => [
      { id: 'auto', name: t('自动选择（推荐）'), ocr: true, vision: true },
      ...vModels.filter((m) => m.ocr && m.id !== 'auto'),
    ],
    [vModels, t]
  );
  // Vision and text chat models share one group and one model slot, so the
  // V-Scheduler `auto` router is selectable and saved like any other model.
  const chatModels = useMemo(
    () => [
      { id: 'auto', name: t('自动选择（推荐）'), ocr: false, vision: false },
      ...vModels.filter((m) => !m.ocr && m.id !== 'auto'),
    ],
    [vModels, t]
  );
  const modelGroups = [
    { key: 'ocr' as const, title: 'OCR / 文档识别', models: ocrModels },
    { key: 'chat' as const, title: '视觉文本模型', models: chatModels },
  ].filter((g) => g.models.length > 0);

  const applyProviderSelection = (providerId: string, statusData: LLMStatusResponse) => {
    testSeqRef.current += 1;
    setSelectedProvider(providerId);
    setApiKey('');
    setConfigToken('');
    setTestFeedback({
      state: 'idle',
      message: '各服务商模型与密钥状态完全隔离',
    });

    if (providerId === OFFLINE_ID) {
      setModel('');
      setBaseUrl('');
      setSupportsVision(false);
      setShowAdvanced(false);
      return;
    }

    if (providerId === V_SCHEDULER_ID) {
      setModel(
        statusData.is_configured && statusData.active_provider === V_SCHEDULER_ID
          ? statusData.active_model || 'auto'
          : 'auto'
      );
      setBaseUrl('');
      setSupportsVision(true);
      setShowAdvanced(false);
      setTestFeedback({
        state: 'idle',
        message: 'V-Scheduler 使用当前 VOS 用户令牌，无需填写 API 密钥',
      });
      return;
    }

    const preset = (statusData.presets || []).find((p) => p.id === providerId);
    const saved = statusData.available_providers.find((p) => p.name === providerId);
    const isActive = statusData.is_configured && statusData.active_provider === providerId;

    const nextModel = isActive
      ? (statusData.active_model ?? preset?.default_model ?? '')
      : saved?.is_configured
        ? (saved.model ?? preset?.default_model ?? '')
        : (preset?.default_model ?? '');

    const nextBase = isActive
      ? (statusData.active_base_url ?? preset?.base_url ?? '')
      : saved?.is_configured
        ? (saved.base_url ?? preset?.base_url ?? '')
        : (preset?.base_url ?? '');

    const matchedModel = (preset?.models || []).find((m) => m.id === nextModel);
    const nextVision = isActive
      ? Boolean(statusData.supports_vision)
      : matchedModel
        ? matchedModel.vision
        : Boolean(preset?.supports_vision);

    setModel(nextModel);
    setBaseUrl(nextBase);
    setSupportsVision(nextVision);
    setShowAdvanced(preset?.category === 'custom');
  };

  const fetchStatus = async (preferredProvider?: string) => {
    setLoading(true);
    try {
      const data = await getLLMStatus();
      setStatus(data);
      const target =
        preferredProvider ||
        (data.is_configured && data.active_provider ? data.active_provider : OFFLINE_ID);
      applyProviderSelection(target, data);

      if (data.vos_mode) {
        setVModelsLoading(true);
        try {
          const catalog = await getVSchedulerModels();
          setVModels(catalog.available ? catalog.models : []);
        } catch (error) {
          console.error('Failed to fetch V-Scheduler models:', error);
          setVModels([]);
        } finally {
          setVModelsLoading(false);
        }
      } else {
        setVModels([]);
      }
    } catch (error) {
      console.error('Failed to fetch LLM status:', error);
      message.error('加载引擎配置状态失败');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      void fetchStatus();
    } else {
      testSeqRef.current += 1;
    }
  }, [open]);

  useEffect(() => {
    if (!open || !isAdmin) return;
    let cancelled = false;
    void getOcrNodeOptions()
      .then((data) => {
        if (cancelled) return;
        setOcrNodes(data.options);
        setCurrentOcrModel(data.current);
        setSavedOcrModel(data.current);
      })
      .catch(() => {
        if (!cancelled) setOcrNodes([]);
      });
    return () => {
      cancelled = true;
    };
  }, [open, isAdmin]);

  const handleSaveOcrNode = async () => {
    setSavingOcrNode(true);
    try {
      await setOcrNodeSelection(currentOcrModel);
      setSavedOcrModel(currentOcrModel);
      message.success(
        currentOcrModel ? 'OCR 计算节点已切换' : '已切换为自动选择 OCR 节点'
      );
      await onConfigured?.();
    } catch (error: unknown) {
      let detail = '切换 OCR 计算节点失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const ax = error as { response?: { data?: { detail?: string } } };
        if (ax.response?.data?.detail) detail = ax.response.data.detail;
      }
      message.error(detail);
    } finally {
      setSavingOcrNode(false);
    }
  };

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  const handleSelectCard = (providerId: string) => {
    if (!status) return;
    applyProviderSelection(providerId, status);
  };

  const handlePickModelChip = (modelId: string, isVision: boolean) => {
    setModel(modelId);
    setSupportsVision(isVision);
    setTestFeedback({ state: 'idle', message: '已切换推荐模型，点击「测试连接」验证' });
  };

  const isSelectedConfigured = Boolean(
    selectedProvider !== OFFLINE_ID && status?.configured_providers.includes(selectedProvider)
  );

  const handleTestConnection = async () => {
    if (selectedProvider === OFFLINE_ID) return;
    const trimmedKey = apiKey.trim();
    if (!trimmedKey && !isSelectedConfigured) {
      setTestFeedback({ state: 'error', message: '请先输入 API 密钥' });
      return;
    }
    if (selectedPreset?.category === 'custom' && !baseUrl.trim()) {
      setTestFeedback({ state: 'error', message: '自定义服务请先填写 API 地址 (Base URL)' });
      return;
    }

    const seq = ++testSeqRef.current;
    setTestFeedback({ state: 'testing', message: '正在测试模型连通性...' });
    try {
      const res = await testLLMConfig(
        {
          provider: selectedProvider,
          api_key: trimmedKey,
          model: model.trim() || undefined,
          base_url: baseUrl.trim() || undefined,
          supports_vision: supportsVision,
        },
        configToken.trim() || undefined
      );
      if (testSeqRef.current !== seq) return;
      setTestFeedback({
        state: res.success ? 'success' : 'error',
        message: res.message,
        responseTimeMs: res.response_time_ms,
      });
    } catch (error: unknown) {
      if (testSeqRef.current !== seq) return;
      let detail = '连接测试失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const ax = error as { response?: { data?: { detail?: string } } };
        if (ax.response?.data?.detail) detail = ax.response.data.detail;
      }
      setTestFeedback({ state: 'error', message: detail });
    }
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      if (selectedProvider === OFFLINE_ID) {
        const res = await disableLLM(configToken.trim() || undefined);
        message.success(res.message);
        await onConfigured?.();
        onClose();
        return;
      }

      if (selectedProvider === V_SCHEDULER_ID) {
        // 选什么用什么：没选才提醒，不静默兜底；auto 交给 V-Scheduler Auto 路由
        const picked = model.trim();
        if (!picked) {
          setTestFeedback({ state: 'idle', message: '请先在上方卡片中选择一个要使用的模型再保存' });
          setSaving(false);
          return;
        }
        if (isAdmin && status?.vos_mode && currentOcrModel !== savedOcrModel) {
          await setOcrNodeSelection(currentOcrModel);
          setSavedOcrModel(currentOcrModel);
        }
        const res = await configureLLM(
          {
            provider: V_SCHEDULER_ID,
            api_key: '',
            model: picked,
            supports_vision: supportsVision,
          },
          configToken.trim() || undefined
        );
        if (res.success) {
          message.success(res.message);
          await onConfigured?.();
          onClose();
        }
        return;
      }

      const trimmedKey = apiKey.trim();
      if (!trimmedKey && !isSelectedConfigured) {
        setTestFeedback({ state: 'error', message: '保存前请输入 API 密钥' });
        setSaving(false);
        return;
      }
      if (selectedPreset?.category === 'custom' && !baseUrl.trim()) {
        setTestFeedback({ state: 'error', message: '自定义服务必须填写 API Base URL' });
        setSaving(false);
        return;
      }
      if (selectedPreset?.category === 'custom' && !model.trim()) {
        setTestFeedback({ state: 'error', message: '自定义服务必须填写模型 ID' });
        setSaving(false);
        return;
      }

      const res = await configureLLM(
        {
          provider: selectedProvider,
          api_key: trimmedKey,
          model: model.trim() || undefined,
          base_url: baseUrl.trim() || undefined,
          supports_vision: supportsVision,
        },
        configToken.trim() || undefined
      );
      if (res.success) {
        message.success(res.message);
        await onConfigured?.();
        onClose();
      }
    } catch (error: unknown) {
      let detail = '保存配置失败';
      if (error && typeof error === 'object' && 'response' in error) {
        const ax = error as { response?: { data?: { detail?: string } } };
        if (ax.response?.data?.detail) detail = ax.response.data.detail;
      }
      setTestFeedback({ state: 'error', message: detail });
      message.error(detail);
    } finally {
      setSaving(false);
    }
  };

  if (!open) return null;

  const activeProviderId = status?.is_configured ? status.active_provider : OFFLINE_ID;

  const renderProviderCard = (p: ProviderPresetInfo) => {
    const isSelected = p.id === selectedProvider;
    const isActive = p.id === activeProviderId;
    const isConfigured = Boolean(status?.configured_providers.includes(p.id));
    return (
      <button
        key={p.id}
        type="button"
        className={`${styles.providerCard} ${isSelected ? styles.providerCardSelected : ''}`}
        onClick={() => handleSelectCard(p.id)}
        data-testid={`provider-card-${p.id}`}
      >
        <div className={styles.providerCardTop}>
          <span className={styles.providerName}>{p.name}</span>
          <div className={styles.cardBadges}>
            {isActive && <span className={`${styles.miniTag} ${styles.miniTagActive}`}>{t('使用中')}</span>}
            {!isActive && isConfigured && (
              <span className={`${styles.miniTag} ${styles.miniTagSaved}`}>
                <span className={styles.savedDot} />
                {t('已配置')}
              </span>
            )}
            {p.supports_vision && (
              <span className={`${styles.miniTag} ${styles.miniTagVision}`}>{t('视觉')}</span>
            )}
          </div>
        </div>
        <div className={styles.providerDesc} title={p.description || p.default_model}>
          {p.description ? t(p.description) : p.default_model || t('自定义端点与模型')}
        </div>
      </button>
    );
  };

  return (
    <div
      className={styles.backdrop}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
      data-testid="settings-modal-backdrop"
    >
      <div
        className={styles.modal}
        role="dialog"
        aria-modal="true"
        aria-label={t('识别引擎与模型配置')}
        data-testid="settings-modal"
      >
        {/* Fixed Header */}
        <div className={styles.header}>
          <div>
            <div className={styles.headerTitle}>{t('识别引擎与模型配置')}</div>
            <div className={styles.headerSub}>
              {status?.vos_mode
                ? t('VOS 线上模式：模型目录来自 V-Scheduler，使用当前用户令牌调用')
                : t('本地模式：配置 OCR 服务后可识别；接入 LLM 后自动交叉校验抬头、税额与明细差异')}
            </div>
          </div>
          <button
            type="button"
            className={styles.closeBtn}
            onClick={onClose}
            aria-label={t('关闭设置弹窗')}
          >
            ✕
          </button>
        </div>

        {/* Scrollable Body (never clips Footer) */}
        <div className={styles.body} data-testid="settings-modal-body">
          {loading ? (
            <div className={styles.loadingWrap}>
              <Spin size="large" />
            </div>
          ) : (
            <>
              <div>
                <div className={styles.groupTitle}>
                  <span>{t('界面语言')}</span>
                  <span className={styles.groupMeta}>
                    {language === 'auto' ? t('当前跟随语言：{locale}', { locale }) : locale}
                  </span>
                </div>
                <div className={styles.configPanel}>
                  <div className={styles.formGrid2}>
                    <div>
                      <label className={styles.formLabel} htmlFor="language-select">
                        <span>{t('界面语言')}</span>
                        {language === 'auto' && vosLocale && (
                          <span className={styles.mutedLabel}>
                            VOS: {vosLocale}
                          </span>
                        )}
                      </label>
                      <select
                        id="language-select"
                        className={styles.inputText}
                        value={language}
                        onChange={(e) => setLanguage(e.target.value as typeof language)}
                        data-testid="language-select"
                      >
                        <option value="auto">{t('自动（跟随 VOS 语言）')}</option>
                        <option value="zh-CN">简体中文</option>
                        <option value="zh-TW">繁體中文</option>
                        <option value="en">English</option>
                        <option value="fr">Français</option>
                        <option value="ru">Русский</option>
                      </select>
                    </div>
                    <div>
                      <div className={styles.offlineTitle}>{t('自动（跟随 VOS 语言）')}</div>
                      <div className={styles.offlineText}>
                        {t('自动模式会读取 VOS 门户语言；读不到时使用浏览器语言')}
                      </div>
                    </div>
                  </div>
                </div>
              </div>

              {status?.vos_mode && (
                <div>
                  <div className={styles.groupTitle}>
                    <span>{t('V-Scheduler · 平台模型')}</span>
                    <span className={styles.groupMeta}>
                      {vModelsLoading
                        ? t('正在获取模型目录…')
                        : `${vModels.length} ${t('模型')} · ${t('使用当前 VOS 用户令牌')}`}
                    </span>
                  </div>
                  {vModels.length === 0 && !vModelsLoading ? (
                    <div className={styles.offlineInfo}>
                      <div className={styles.offlineTitle}>{t('暂未获取到 V-Scheduler 模型')}</div>
                      <div className={styles.offlineText}>
                        {t('请确认平台已安装并绑定模型资源。仍可切换到下方「纯本地 OCR 模式」继续离线使用。')}
                      </div>
                    </div>
                  ) : (
                    <>
                      {modelGroups.map((group, gi) => (
                        <div key={group.key} style={gi > 0 ? { marginTop: 12 } : undefined}>
                          <div className={styles.groupMeta} style={{ marginBottom: 8 }}>
                            {t(group.title)}
                          </div>
                          <div className={styles.providerGrid}>
                            {group.models.map((m) => {
                              // OCR 卡片与 LLM 卡片是两个独立槽位：OCR 卡写节点选择，
                              // 视觉/文本卡写 LLM model，互不覆盖，可同时各选一个。
                              const isOcrGroup = group.key === 'ocr';
                              const ocrSelected =
                                isOcrGroup &&
                                isAdmin &&
                                (m.id === 'auto'
                                  ? currentOcrModel === ''
                                  : (ocrNodes.find((n) => n.deployment_id === currentOcrModel)?.model_id === m.id));
                              const cardSelected = isOcrGroup
                                ? ocrSelected
                                : selectedProvider === V_SCHEDULER_ID && model === m.id;
                              const cardInUse = isOcrGroup
                                ? m.id === 'auto'
                                  ? currentOcrModel === ''
                                  : ocrNodes.find((n) => n.deployment_id === currentOcrModel)?.model_id === m.id
                                : status.is_configured &&
                                  status.active_provider === V_SCHEDULER_ID &&
                                  status.active_model === m.id;
                              return (
                                <button
                                  key={m.id}
                                  type="button"
                                  className={`${styles.providerCard} ${
                                    cardSelected ? styles.providerCardSelected : ''
                                  }`}
                                  onClick={() => {
                                    if (isOcrGroup) {
                                      if (!isAdmin) {
                                        setTestFeedback({
                                          state: 'idle',
                                          message: t('切换 OCR 模型需要管理员权限'),
                                        });
                                        return;
                                      }
                                      const match = ocrNodes.find((n) => n.model_id === m.id);
                                      if (m.id !== 'auto' && !match) {
                                        setTestFeedback({
                                          state: 'idle',
                                          message: t('该模型暂无就绪节点，请先到「节点管理」准备权重'),
                                        });
                                        return;
                                      }
                                      setCurrentOcrModel(match ? match.deployment_id : '');
                                      setTestFeedback({
                                        state: 'idle',
                                        message: t('已选择 {name} · 点击「保存节点」生效', { name: m.name }),
                                      });
                                      return;
                                    }
                                    setSelectedProvider(V_SCHEDULER_ID);
                                    setModel(m.id);
                                    setSupportsVision(Boolean(m.vision));
                                    setApiKey('');
                                    setTestFeedback({
                                      state: 'idle',
                                      message: t('已选择 {name} · 保存后生效', { name: m.id }),
                                    });
                                  }}
                                  data-testid={isOcrGroup ? `v-scheduler-ocr-model-${m.id}` : `v-scheduler-model-${m.id}`}
                                >
                                  <div className={styles.providerCardTop}>
                                    <span className={styles.providerName}>{m.name}</span>
                                    <div className={styles.cardBadges}>
                                      {isOcrGroup && (
                                        <span className={`${styles.miniTag} ${styles.miniTagVision}`}>
                                          {t('OCR')}
                                        </span>
                                      )}
                                      {!isOcrGroup && m.vision && (
                                        <span className={`${styles.miniTag} ${styles.miniTagVision}`}>
                                          {t('视觉')}
                                        </span>
                                      )}
                                      {cardInUse && (
                                        <span className={`${styles.miniTag} ${styles.miniTagActive}`}>
                                          {t('使用中')}
                                        </span>
                                      )}
                                    </div>
                                  </div>
                                  <div className={styles.providerDesc}>
                                    {m.id === 'auto' ? t('由 Auto 管线按任务自动路由') : m.id}
                                  </div>
                                </button>
                              );
                            })}
                          </div>
                        </div>
                      ))}
                    </>
                  )}
                </div>
              )}

              {status?.vos_mode && isAdmin && (
                <div className={styles.offlineInfo}>
                  <div className={styles.offlineTitle}>{t('OCR 计算节点')}</div>
                  <div className={styles.offlineText}>
                    {t('只显示已就绪的 OCR 模型。保存后 OCR 请求会切换到该模型，普通用户无需自己选择。')}
                  </div>
                  <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
                    <Select
                      style={{ flex: 1 }}
                      value={currentOcrModel || '__auto__'}
                      options={[
                        { value: '__auto__', label: t('自动（默认主节点）') },
                        ...ocrNodes.map((node) => ({
                          value: node.deployment_id,
                          label: node.profile ? `${node.node_name} · ${node.profile}` : node.node_name,
                        })),
                      ]}
                      onChange={(value: string) =>
                        setCurrentOcrModel(value === '__auto__' ? '' : value)
                      }
                      notFoundContent={t('暂无就绪模型')}
                    />
                    <Button
                      type="primary"
                      loading={savingOcrNode}
                      disabled={ocrNodes.length === 0 && currentOcrModel === savedOcrModel}
                      onClick={() => void handleSaveOcrNode()}
                    >
                      {t('保存节点')}
                    </Button>
                  </div>
                  {ocrNodes.length === 0 && (
                    <div className={styles.offlineText} style={{ marginTop: 8 }}>
                      {t('还没有就绪的 OCR 节点，请先到「节点管理」准备权重。')}
                    </div>
                  )}
                </div>
              )}

              {!status?.vos_mode && recommendedPresets.length > 0 && (
                <div>
                  <div className={styles.groupTitle}>
                    <span>{t('推荐通道')}</span>
                  </div>
                  <div className={styles.providerGrid}>
                    {recommendedPresets.map(renderProviderCard)}
                  </div>
                </div>
              )}
              {!status?.vos_mode && (
              <>
              {/* Domestic Providers */}
              <div>
                <div className={styles.groupTitle}>
                  <span>{t('国内直连常用')}</span>
                  <span className={styles.groupMeta}>{t('低延迟 · 人民币结算')}</span>
                </div>
                <div className={styles.providerGrid}>
                  {domesticPresets.map(renderProviderCard)}
                </div>
              </div>

              {/* International & OpenAI-Compatible */}
              <div>
                <div className={styles.groupTitle}>
                  <span>{t('海外与 OpenAI 兼容聚合')}</span>
                  <span className={styles.groupMeta}>{t('兼容 Ollama / 自定义网关')}</span>
                </div>
                <div className={styles.providerGrid}>
                  {intlPresets.map(renderProviderCard)}
                </div>
              </div>

              {/* Zero-cost Local Offline OCR Card */}
              <div>
                <div className={styles.groupTitle}>
                  <span>{t('零成本离线方案')}</span>
                </div>
                <button
                  type="button"
                  className={`${styles.providerCard} ${styles.offlineCard} ${
                    selectedProvider === OFFLINE_ID ? styles.providerCardSelected : ''
                  }`}
                  onClick={() => handleSelectCard(OFFLINE_ID)}
                  data-testid="provider-card-ocr_only"
                >
                  <div className={styles.providerCardTop}>
                    <span className={styles.providerName}>{t('纯本地 OCR 模式（免费离线）')}</span>
                    <div className={styles.cardBadges}>
                      {activeProviderId === OFFLINE_ID && (
                        <span className={`${styles.miniTag} ${styles.miniTagActive}`}>使用中</span>
                      )}
                      <span className={`${styles.miniTag} ${styles.miniTagFree}`}>免费</span>
                    </div>
                  </div>
                  <div className={styles.providerDesc}>
                    {t('零外网传输、零 API Key，PDF 矢量文本层 + 本地 OCR 直接提取，适合 NAS 完全离线运行')}
                  </div>
                </button>
              </div>
              </>
              )}

              {/* Active Configuration Panel */}
              <div className={styles.configPanel} data-testid="provider-config-panel">
                {selectedProvider === V_SCHEDULER_ID ? (
                  <div className={styles.offlineInfo}>
                    <div className={styles.offlineTitle}>
                      {t('V-Scheduler · {model}', { model: model || 'auto' })}
                    </div>
                    <div className={styles.offlineText}>
                      {t('模型由 VOS 平台统一提供，调用时透传当前用户令牌；发票数据不会发往应用外配置的服务。选择上方模型后点击「保存并启用」即可生效。')}
                    </div>
                  </div>
                ) : selectedProvider === OFFLINE_ID ? (
                  <div className={styles.offlineInfo}>
                    <div className={styles.offlineTitle}>{t('纯本地 OCR 离线模式')}</div>
                    <div className={styles.offlineText}>
                      {t('不向任何外部模型发送发票数据；直接读取数电 PDF 矢量文本层并对扫描件启用 PaddleOCR。点击下方「保存并启用」即可持久化该模式。')}
                    </div>
                    <div className={styles.offlineTokenBox}>
                      <label htmlFor="offline-config-token-input" className={styles.formLabel}>
                        <span>{t('管理员令牌（可选，LLM_CONFIG_TOKEN）')}</span>
                        <span className={styles.mutedLabel}>服务端开启令牌保护时填写</span>
                      </label>
                      <input
                        id="offline-config-token-input"
                        className={`mono ${styles.inputText}`}
                        type="password"
                        value={configToken}
                        onChange={(e) => setConfigToken(e.target.value)}
                        placeholder="未配置 LLM_CONFIG_TOKEN 时可留空"
                        data-testid="offline-config-token-input"
                      />
                    </div>
                  </div>
                ) : (
                  selectedPreset && (
                    <>
                      <div className={styles.configPanelHead}>
                        <span className={styles.configPanelTitle}>
                          {selectedPreset.name} {t('参数配置')}
                        </span>
                        <div className={styles.configPanelMeta}>
                          {selectedPreset.docs_url && (
                            <a
                              href={selectedPreset.docs_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className={styles.docsLink}
                            >
                              {t('获取 API Key ↗')}
                            </a>
                          )}
                        </div>
                      </div>

                      <div className={styles.formGrid2}>
                        <div>
                          <label className={styles.formLabel}>
                            <span>{t('API 密钥')}</span>
                            {isSelectedConfigured ? (
                              <span className={styles.mutedLabel}>{t('已保存 · 留空保持不变')}</span>
                            ) : (
                              <span className={styles.requiredTag}>{t('必填')}</span>
                            )}
                          </label>
                          <input
                            className={`mono ${styles.inputText}`}
                            type="password"
                            value={apiKey}
                            onChange={(e) => {
                              setApiKey(e.target.value);
                              setTestFeedback({
                                state: 'idle',
                                message: '点击「测试连接」验证密钥与模型可用性',
                              });
                            }}
                            placeholder={
                              isSelectedConfigured
                                ? '已保存，留空保持不变'
                                : `粘贴 ${selectedPreset.name} API Key...`
                            }
                            data-testid="api-key-input"
                          />
                        </div>

                        <div>
                          <label className={styles.formLabel}>
                            <span>识别模型</span>
                            <span className={styles.mutedLabel}>
                              {selectedPreset.category === 'custom' ? '必填' : '推荐已预填'}
                            </span>
                          </label>
                          <input
                            className={`mono ${styles.inputText}`}
                            type="text"
                            value={model}
                            onChange={(e) => setModel(e.target.value)}
                            placeholder={selectedPreset.default_model || '例如 vendor/vision-pro'}
                            data-testid="model-input"
                          />
                          {selectedPreset.models.length > 0 && (
                            <div className={styles.modelChips}>
                              {selectedPreset.models.slice(0, 4).map((m) => (
                                <button
                                  key={m.id}
                                  type="button"
                                  className={`mono ${styles.modelChip} ${
                                    model === m.id ? styles.modelChipActive : ''
                                  }`}
                                  onClick={() => handlePickModelChip(m.id, m.vision)}
                                >
                                  {m.id}
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>

                      <div className={styles.visionRow}>
                        <div>
                          <div className={styles.visionLabel}>启用视觉看图识别（Vision）</div>
                          <div className={styles.visionSub}>
                            开启后将发票图像送入多模态模型交叉核验；纯文本模型建议关闭
                          </div>
                        </div>
                        <Switch
                          checked={supportsVision}
                          onChange={(checked) => setSupportsVision(checked)}
                          checkedChildren="开启看图"
                          unCheckedChildren="仅文本"
                          data-testid="supports-vision-switch"
                        />
                      </div>

                      <button
                        type="button"
                        className={styles.advancedToggle}
                        onClick={() => setShowAdvanced((prev) => !prev)}
                        data-testid="toggle-advanced-btn"
                      >
                        {showAdvanced
                          ? '▾ 收起高级选项'
                          : '▸ 高级选项（自定义 Base URL / 管理员令牌 LLM_CONFIG_TOKEN）'}
                      </button>

                      {showAdvanced && (
                        <div className={styles.formGrid2}>
                          <div>
                            <label className={styles.formLabel}>
                              <span>自定义 API 地址 (Base URL)</span>
                            </label>
                            <input
                              className={`mono ${styles.inputText}`}
                              type="text"
                              value={baseUrl}
                              onChange={(e) => setBaseUrl(e.target.value)}
                              placeholder={selectedPreset.base_url || 'https://api.example.com/v1'}
                              data-testid="base-url-input"
                            />
                          </div>
                          <div>
                            <label className={styles.formLabel}>
                              <span>管理员令牌 (可选)</span>
                            </label>
                            <input
                              className={`mono ${styles.inputText}`}
                              type="password"
                              value={configToken}
                              onChange={(e) => setConfigToken(e.target.value)}
                              placeholder="LLM_CONFIG_TOKEN"
                              data-testid="config-token-input"
                            />
                          </div>
                        </div>
                      )}
                    </>
                  )
                )}
              </div>
            </>
          )}
        </div>

        {/* Fixed Footer (always visible in viewport) */}
        <div className={styles.footer} data-testid="settings-modal-footer">
          <div className={styles.feedbackSlot} data-testid="test-result-slot">
            {testFeedback.state === 'testing' && (
              <span className={styles.fbInfo}>◌ {testFeedback.message}</span>
            )}
            {testFeedback.state === 'success' && (
              <span className={styles.fbSuccess}>
                ✓ {testFeedback.message}
                {testFeedback.responseTimeMs != null ? ` · ${testFeedback.responseTimeMs}ms` : ''}
              </span>
            )}
            {testFeedback.state === 'error' && (
              <span className={styles.fbError}>
                ✕ {testFeedback.message}
                {testFeedback.responseTimeMs != null ? ` · ${testFeedback.responseTimeMs}ms` : ''}
              </span>
            )}
            {testFeedback.state === 'idle' && (
              <span className={styles.fbMuted}>{testFeedback.message}</span>
            )}
          </div>

          <div className={styles.footerActions}>
            <button type="button" className={styles.btn} onClick={onClose}>
              {t('取消')}
            </button>
            {selectedProvider !== OFFLINE_ID && selectedProvider !== V_SCHEDULER_ID && (
              <button
                type="button"
                className={styles.btn}
                onClick={() => void handleTestConnection()}
                disabled={testFeedback.state === 'testing' || loading}
                data-testid="test-config-btn"
              >
                {testFeedback.state === 'testing' ? t('测试中...') : t('测试连接')}
              </button>
            )}
            <button
              type="button"
              className={`${styles.btn} ${styles.btnPrimary}`}
              onClick={() => void handleSave()}
              disabled={saving || loading}
              data-testid="save-config-btn"
            >
              {saving ? t('保存中...') : t('保存并启用')}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
