import { useEffect, useState } from 'react';
import {
  Activity,
  BookmarkPlus,
  Check,
  Cloud,
  Cpu,
  Download,
  Eye,
  EyeOff,
  KeyRound,
  Layers,
  Mic,
  Pencil,
  Plus,
  Save,
  ShieldCheck,
  Trash2,
  Volume2,
  Zap,
} from 'lucide-react';
import { apiRequest } from '../api/client';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  Modal,
  SegmentedControl,
  Topbar,
  useToast,
} from '../components';
import {
  ContextWindowSlider,
  formatContextWindowLabel,
} from '../components/ContextWindowSlider';
import type {
  ASRProvider,
  EnvHealth,
  JobRecord,
  LLMPresetItem,
  ReasoningEffort,
  SettingsResponse,
  StoryboardMode,
  TTSProvider,
} from '../types';

export interface SettingsViewProps {
  env: EnvHealth | null;
  onRefreshEnv: (pingLlm?: boolean) => Promise<EnvHealth | null>;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
}

const ONLINE_TTS_PRESETS: Array<{
  label: string;
  provider: Exclude<TTSProvider, 'local'>;
  baseUrl: string;
  model: string;
  voice: string;
}> = [
  {
    label: 'OpenAI TTS',
    provider: 'openai_compat',
    baseUrl: 'https://api.openai.com/v1',
    model: 'gpt-4o-mini-tts',
    voice: 'alloy',
  },
  {
    label: '硅基流动 CosyVoice2',
    provider: 'openai_compat',
    baseUrl: 'https://api.siliconflow.cn/v1',
    model: 'FunAudioLLM/CosyVoice2-0.5B',
    voice: 'FunAudioLLM/CosyVoice2-0.5B:alex',
  },
  {
    label: '阿里云百炼 Qwen3-TTS',
    provider: 'dashscope',
    baseUrl: 'https://dashscope.aliyuncs.com/api/v1',
    model: 'qwen3-tts-flash',
    voice: 'Serena',
  },
  {
    label: 'MiniMax T2A v2',
    provider: 'minimax',
    baseUrl: 'https://api.minimax.cn/v1',
    model: 'speech-2.8-hd',
    voice: 'presenter_male',
  },
];

const ONLINE_ASR_PRESETS: Array<{
  label: string;
  provider: Exclude<ASRProvider, 'local' | 'disabled'>;
  baseUrl: string;
  model: string;
}> = [
  {
    label: 'OpenAI Whisper',
    provider: 'openai_compat',
    baseUrl: 'https://api.openai.com/v1',
    model: 'whisper-1',
  },
  {
    label: 'Groq Whisper Turbo',
    provider: 'openai_compat',
    baseUrl: 'https://api.groq.com/openai/v1',
    model: 'whisper-large-v3-turbo',
  },
  {
    label: '硅基流动 SenseVoice',
    provider: 'openai_compat',
    baseUrl: 'https://api.siliconflow.cn/v1',
    model: 'FunAudioLLM/SenseVoiceSmall',
  },
  {
    label: '阿里云百炼 Qwen3-ASR',
    provider: 'dashscope',
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    model: 'qwen3-asr-flash',
  },
];

interface LlmVendorTemplate {
  label: string;
  name: string;
  description: string;
  baseUrl: string;
  defaultModel: string;
  auxiliaryModel: string;
  visualBaseUrl: string;
  visualModel: string;
  reasoningEffort: ReasoningEffort;
  visualReasoningEffort: ReasoningEffort;
  contextWindow: number;
  enableVisionQa?: boolean;
}

const LLM_VENDOR_TEMPLATES: LlmVendorTemplate[] = [
  {
    label: 'DeepSeek Pro + Flash',
    name: 'DeepSeek Pro + Flash（性价比主力）',
    description: 'V4 Pro 写稿编大纲，Flash 负责提取/审计/分镜与 Stage 4 视觉代码',
    baseUrl: 'https://api.deepseek.com',
    defaultModel: 'deepseek-v4-pro',
    auxiliaryModel: 'deepseek-flash',
    visualBaseUrl: '',
    visualModel: 'deepseek-flash',
    reasoningEffort: 'none',
    visualReasoningEffort: 'none',
    contextWindow: 131072,
  },
  {
    label: 'DeepSeek V3 通用',
    name: 'DeepSeek V3（deepseek-chat）',
    description: '全流程使用 deepseek-chat，纯文本高性价比',
    baseUrl: 'https://api.deepseek.com',
    defaultModel: 'deepseek-chat',
    auxiliaryModel: '',
    visualBaseUrl: '',
    visualModel: 'deepseek-chat',
    reasoningEffort: 'none',
    visualReasoningEffort: 'none',
    contextWindow: 131072,
  },
  {
    label: '阿里云百炼 Qwen',
    name: '阿里云百炼 Qwen 组合',
    description: 'qwen3-max 写稿，qwen-plus 辅助，qwen3-coder-plus 生成视觉代码',
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    defaultModel: 'qwen3-max',
    auxiliaryModel: 'qwen-plus',
    visualBaseUrl: '',
    visualModel: 'qwen3-coder-plus',
    reasoningEffort: 'none',
    visualReasoningEffort: 'none',
    contextWindow: 262144,
  },
  {
    label: 'MiniMax M3',
    name: 'MiniMax M3 组合',
    description: 'MiniMax 自适应思考模式（思考强度 low 兼顾速度与质量）',
    baseUrl: 'https://api.minimax.cn/v1',
    defaultModel: 'MiniMax-M3.1-Flash',
    auxiliaryModel: '',
    visualBaseUrl: '',
    visualModel: 'MiniMax-M3.1-Flash',
    reasoningEffort: 'low',
    visualReasoningEffort: 'low',
    contextWindow: 204800,
  },
  {
    label: 'OpenRouter',
    name: 'OpenRouter（Claude + Gemini）',
    description: 'Claude Sonnet 写稿与视觉代码，Gemini Flash 辅助提取/分镜',
    baseUrl: 'https://openrouter.ai/api/v1',
    defaultModel: 'anthropic/claude-sonnet-4',
    auxiliaryModel: 'google/gemini-2.5-flash',
    visualBaseUrl: '',
    visualModel: 'anthropic/claude-sonnet-4',
    reasoningEffort: 'none',
    visualReasoningEffort: 'none',
    contextWindow: 204800,
    enableVisionQa: true,
  },
  {
    label: '硅基流动',
    name: '硅基流动 DeepSeek-V3',
    description: 'SiliconFlow OpenAI 兼容接口',
    baseUrl: 'https://api.siliconflow.cn/v1',
    defaultModel: 'deepseek-ai/DeepSeek-V3',
    auxiliaryModel: '',
    visualBaseUrl: '',
    visualModel: 'deepseek-ai/DeepSeek-V3',
    reasoningEffort: 'none',
    visualReasoningEffort: 'none',
    contextWindow: 131072,
  },
];

function formatUrlHost(raw?: string | null): string {
  const s = (raw || '').trim();
  if (!s) return '';
  try {
    return new URL(s).host || s;
  } catch {
    return s.replace(/^https?:\/\//, '').split('/')[0] || s;
  }
}

export function SettingsView({ env, onRefreshEnv, onTrackJob }: SettingsViewProps) {
  const { toast } = useToast();
  const [data, setData] = useState<SettingsResponse | null>(null);
  const [saving, setSaving] = useState(false);
  const [pinging, setPinging] = useState(false);
  const [pingingAudio, setPingingAudio] = useState(false);
  const [audioPingResult, setAudioPingResult] = useState<{
    tts?: { ok: boolean; detail: string };
    asr?: { ok: boolean; detail: string };
  } | null>(null);

  const [themeId, setThemeId] = useState('STYLE-LECTURE-LIGHT-01');
  const [subtitleMode, setSubtitleMode] = useState<'burn' | 'soft'>('burn');
  const [maxSubChars, setMaxSubChars] = useState(24);
  const [voiceId, setVoiceId] = useState('teacher_01');
  const [gapMs, setGapMs] = useState(480);
  const [storyboardMode, setStoryboardMode] = useState<StoryboardMode>('fast');
  const [maxSceneSec, setMaxSceneSec] = useState(36);
  const [assetConcurrency, setAssetConcurrency] = useState(6);
  const [stage4LlmConcurrency, setStage4LlmConcurrency] = useState(3);
  const [enableVisionQa, setEnableVisionQa] = useState(false);

  // TTS: Local Qwen3-TTS vs Online Cloud API
  const [ttsProvider, setTtsProvider] = useState<TTSProvider>('local');
  const [ttsBaseUrl, setTtsBaseUrl] = useState('');
  const [ttsModel, setTtsModel] = useState('');
  const [ttsOnlineVoice, setTtsOnlineVoice] = useState('');
  const [ttsSpeed, setTtsSpeed] = useState(1.0);
  const [ttsApiKeyInput, setTtsApiKeyInput] = useState('');
  const [showTtsKey, setShowTtsKey] = useState(false);
  const [clearTtsKey, setClearTtsKey] = useState(false);

  // ASR: Local Qwen3-ASR+Aligner vs Online Cloud API vs Disabled
  const [asrProvider, setAsrProvider] = useState<ASRProvider>('local');
  const [asrBaseUrl, setAsrBaseUrl] = useState('');
  const [asrModel, setAsrModel] = useState('');
  const [asrLanguage, setAsrLanguage] = useState('');
  const [asrApiKeyInput, setAsrApiKeyInput] = useState('');
  const [showAsrKey, setShowAsrKey] = useState(false);
  const [clearAsrKey, setClearAsrKey] = useState(false);

  // Tiered LLM config: Writing Pro model vs Auxiliary Flash model vs Visual/Video Code model
  const [llmBaseUrl, setLlmBaseUrl] = useState('');
  const [llmDefaultModel, setLlmDefaultModel] = useState('');
  const [llmAuxiliaryModel, setLlmAuxiliaryModel] = useState('');
  const [llmApiKeyInput, setLlmApiKeyInput] = useState('');
  const [showPrimaryKey, setShowPrimaryKey] = useState(false);

  const [llmVisualBaseUrl, setLlmVisualBaseUrl] = useState('');
  const [llmVisualModel, setLlmVisualModel] = useState('');
  const [llmVisualApiKeyInput, setLlmVisualApiKeyInput] = useState('');
  const [showVisualKey, setShowVisualKey] = useState(false);
  const [clearVisualKey, setClearVisualKey] = useState(false);

  // Token & cost optimization controls
  const [llmReasoningEffort, setLlmReasoningEffort] = useState<ReasoningEffort>('none');
  const [llmVisualReasoningEffort, setLlmVisualReasoningEffort] = useState<ReasoningEffort>('none');
  const [llmContextWindow, setLlmContextWindow] = useState<number>(131072);
  const [unifiedScriptAudit, setUnifiedScriptAudit] = useState(true);
  const [enableDeterministicCardTemplates, setEnableDeterministicCardTemplates] = useState(true);
  const [stage4CacheWarmup, setStage4CacheWarmup] = useState(true);

  const [terms, setTerms] = useState<Record<string, string>>({});
  const [newTerm, setNewTerm] = useState('');
  const [newReplacement, setNewReplacement] = useState('');

  // Saved LLM configuration presets (one-click switch)
  const [llmPresets, setLlmPresets] = useState<LLMPresetItem[]>([]);
  const [activeLlmPresetId, setActiveLlmPresetId] = useState<string | null>(null);
  const [applyingPresetId, setApplyingPresetId] = useState<string | null>(null);
  const [deletingPresetId, setDeletingPresetId] = useState<string | null>(null);
  const [confirmDeletePresetId, setConfirmDeletePresetId] = useState<string | null>(null);

  // Create / edit LLM preset modal state
  const [presetModalOpen, setPresetModalOpen] = useState(false);
  const [editingPresetId, setEditingPresetId] = useState<string | null>(null);
  const [presetSaving, setPresetSaving] = useState(false);
  const [presetName, setPresetName] = useState('');
  const [presetDesc, setPresetDesc] = useState('');
  const [presetBaseUrl, setPresetBaseUrl] = useState('https://api.deepseek.com');
  const [presetDefaultModel, setPresetDefaultModel] = useState('');
  const [presetAuxModel, setPresetAuxModel] = useState('');
  const [presetApiKeyInput, setPresetApiKeyInput] = useState('');
  const [presetShowApiKey, setPresetShowApiKey] = useState(false);
  const [presetInheritApiKey, setPresetInheritApiKey] = useState(false);
  const [presetClearApiKey, setPresetClearApiKey] = useState(false);
  const [presetExistingApiKeyMasked, setPresetExistingApiKeyMasked] = useState('');
  const [presetVisualBaseUrl, setPresetVisualBaseUrl] = useState('');
  const [presetVisualModel, setPresetVisualModel] = useState('');
  const [presetVisualApiKeyInput, setPresetVisualApiKeyInput] = useState('');
  const [presetShowVisualApiKey, setPresetShowVisualApiKey] = useState(false);
  const [presetInheritVisualApiKey, setPresetInheritVisualApiKey] = useState(false);
  const [presetClearVisualApiKey, setPresetClearVisualApiKey] = useState(false);
  const [presetExistingVisualApiKeyMasked, setPresetExistingVisualApiKeyMasked] = useState('');
  const [presetReasoningEffort, setPresetReasoningEffort] = useState<ReasoningEffort>('none');
  const [presetVisualReasoningEffort, setPresetVisualReasoningEffort] = useState<ReasoningEffort>('none');
  const [presetContextWindow, setPresetContextWindow] = useState<number>(131072);
  const [presetEnableVisionQa, setPresetEnableVisionQa] = useState<boolean>(false);

  function syncLlmFieldsFromSettings(res: SettingsResponse) {
    setData(res);
    setLlmPresets(res.llm_presets || []);
    setActiveLlmPresetId(res.active_llm_preset_id || null);
    setLlmBaseUrl(res.config.llm?.base_url || 'https://api.deepseek.com');
    setLlmDefaultModel(res.config.llm?.default_model || '');
    setLlmAuxiliaryModel(
      res.config.llm?.auxiliary_model || res.config.llm?.role_models?.book_analyst || '',
    );
    setLlmVisualBaseUrl(res.config.llm?.visual_base_url || '');
    setLlmVisualModel(res.config.llm?.role_models?.visual_coder || '');
    const eff = (res.config.llm?.reasoning_effort as ReasoningEffort) || 'none';
    setLlmReasoningEffort(eff);
    setLlmVisualReasoningEffort(
      (res.config.llm?.role_reasoning_effort?.visual_coder as ReasoningEffort) || eff,
    );
    setLlmContextWindow(
      typeof res.config.llm?.context_window === 'number' && res.config.llm.context_window >= 16384
        ? res.config.llm.context_window
        : 131072,
    );
    setEnableVisionQa(Boolean(res.config.pipeline?.enable_vision_qa));
    setLlmApiKeyInput('');
    setLlmVisualApiKeyInput('');
    setClearVisualKey(false);
  }

  function applySettingsResponse(res: SettingsResponse) {
    setData(res);
    setLlmPresets(res.llm_presets || []);
    setActiveLlmPresetId(res.active_llm_preset_id || null);
    setThemeId(res.style_guide.style_id || 'STYLE-LECTURE-LIGHT-01');
    setSubtitleMode((res.config.video?.subtitle_mode as 'burn' | 'soft') || 'burn');
    setMaxSubChars(res.config.video?.max_subtitle_chars_per_line || 24);
    setVoiceId(res.config.tts?.voice_id || 'teacher_01');
    setGapMs(res.config.tts?.gap_ms || 480);
    setStoryboardMode(res.config.pipeline?.storyboard_mode || 'fast');
    setMaxSceneSec(res.config.pipeline?.max_scene_seconds_pro || 36);
    const ac = res.config.pipeline?.asset_concurrency || 6;
    setAssetConcurrency(ac);
    setStage4LlmConcurrency(Math.min(ac, res.config.pipeline?.stage4_llm_concurrency || 3));
    setEnableVisionQa(Boolean(res.config.pipeline?.enable_vision_qa));

    setTtsProvider((res.config.tts?.provider as TTSProvider) || 'local');
    setTtsBaseUrl(res.config.tts?.base_url || '');
    setTtsModel(res.config.tts?.model || '');
    setTtsOnlineVoice(res.config.tts?.online_voice || '');
    setTtsSpeed(typeof res.config.tts?.speed === 'number' ? res.config.tts.speed : 1.0);

    setAsrProvider((res.config.asr?.provider as ASRProvider) || 'local');
    setAsrBaseUrl(res.config.asr?.base_url || '');
    setAsrModel(res.config.asr?.model || '');
    setAsrLanguage(res.config.asr?.language || '');

    setLlmBaseUrl(res.config.llm?.base_url || 'https://api.deepseek.com');
    setLlmDefaultModel(res.config.llm?.default_model || '');
    setLlmAuxiliaryModel(
      res.config.llm?.auxiliary_model || res.config.llm?.role_models?.book_analyst || '',
    );
    setLlmVisualBaseUrl(res.config.llm?.visual_base_url || '');
    setLlmVisualModel(res.config.llm?.role_models?.visual_coder || '');
    const eff = (res.config.llm?.reasoning_effort as ReasoningEffort) || 'none';
    setLlmReasoningEffort(eff);
    setLlmVisualReasoningEffort(
      (res.config.llm?.role_reasoning_effort?.visual_coder as ReasoningEffort) || eff,
    );
    setLlmContextWindow(
      typeof res.config.llm?.context_window === 'number' && res.config.llm.context_window >= 16384
        ? res.config.llm.context_window
        : 131072,
    );
    setUnifiedScriptAudit(res.config.pipeline?.unified_script_audit !== false);
    setEnableDeterministicCardTemplates(res.config.pipeline?.enable_deterministic_card_templates !== false);
    setStage4CacheWarmup(res.config.pipeline?.stage4_cache_warmup !== false);
    setTerms({ ...(res.pronunciation_terms || {}) });
  }

  useEffect(() => {
    void (async () => {
      try {
        const res = await apiRequest<SettingsResponse>('/api/settings');
        applySettingsResponse(res);
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error');
      }
    })();
  }, [toast]);

  const savedAuxiliaryModel = (
    data?.config.llm?.auxiliary_model ||
    data?.config.llm?.role_models?.book_analyst ||
    ''
  ).trim();

  const hasUnsavedLlmChanges = Boolean(
    data &&
      (llmBaseUrl.trim() !== (data.config.llm?.base_url || '').trim() ||
        llmDefaultModel.trim() !== (data.config.llm?.default_model || '').trim() ||
        llmAuxiliaryModel.trim() !== savedAuxiliaryModel ||
        llmVisualBaseUrl.trim() !== (data.config.llm?.visual_base_url || '').trim() ||
        llmVisualModel.trim() !== (data.config.llm?.role_models?.visual_coder || '').trim() ||
        llmReasoningEffort !== ((data.config.llm?.reasoning_effort as ReasoningEffort) || 'none') ||
        llmVisualReasoningEffort !==
          ((data.config.llm?.role_reasoning_effort?.visual_coder as ReasoningEffort) ||
            (data.config.llm?.reasoning_effort as ReasoningEffort) ||
            'none') ||
        llmContextWindow !== (data.config.llm?.context_window || 131072) ||
        enableVisionQa !== Boolean(data.config.pipeline?.enable_vision_qa) ||
        unifiedScriptAudit !== (data.config.pipeline?.unified_script_audit !== false) ||
        enableDeterministicCardTemplates !==
          (data.config.pipeline?.enable_deterministic_card_templates !== false) ||
        stage4CacheWarmup !== (data.config.pipeline?.stage4_cache_warmup !== false) ||
        llmApiKeyInput.trim() !== '' ||
        llmVisualApiKeyInput.trim() !== '' ||
        clearVisualKey),
  );

  const hasUnsavedAudioChanges = Boolean(
    data &&
      (ttsProvider !== ((data.config.tts?.provider as TTSProvider) || 'local') ||
        voiceId !== (data.config.tts?.voice_id || 'teacher_01') ||
        gapMs !== (data.config.tts?.gap_ms || 480) ||
        ttsBaseUrl.trim() !== (data.config.tts?.base_url || '').trim() ||
        ttsModel.trim() !== (data.config.tts?.model || '').trim() ||
        ttsOnlineVoice.trim() !== (data.config.tts?.online_voice || '').trim() ||
        Math.abs(ttsSpeed - (data.config.tts?.speed ?? 1.0)) > 1e-3 ||
        ttsApiKeyInput.trim() !== '' ||
        clearTtsKey ||
        asrProvider !== ((data.config.asr?.provider as ASRProvider) || 'local') ||
        asrBaseUrl.trim() !== (data.config.asr?.base_url || '').trim() ||
        asrModel.trim() !== (data.config.asr?.model || '').trim() ||
        asrLanguage.trim() !== (data.config.asr?.language || '').trim() ||
        asrApiKeyInput.trim() !== '' ||
        clearAsrKey),
  );

  const hasAnyUnsavedChanges = Boolean(
    data &&
      (hasUnsavedLlmChanges ||
        hasUnsavedAudioChanges ||
        themeId !== (data.style_guide.style_id || 'STYLE-LECTURE-LIGHT-01') ||
        subtitleMode !== ((data.config.video?.subtitle_mode as 'burn' | 'soft') || 'burn') ||
        maxSubChars !== (data.config.video?.max_subtitle_chars_per_line || 24) ||
        storyboardMode !== (data.config.pipeline?.storyboard_mode || 'fast') ||
        maxSceneSec !== (data.config.pipeline?.max_scene_seconds_pro || 36) ||
        assetConcurrency !== (data.config.pipeline?.asset_concurrency || 6) ||
        stage4LlmConcurrency !== (data.config.pipeline?.stage4_llm_concurrency || 3) ||
        enableVisionQa !== Boolean(data.config.pipeline?.enable_vision_qa) ||
        JSON.stringify(terms) !== JSON.stringify(data.pronunciation_terms || {})),
  );

  async function saveAll(options?: { silent?: boolean }): Promise<boolean> {
    setSaving(true);
    try {
      const updated = await apiRequest<SettingsResponse>('/api/settings', {
        method: 'PUT',
        body: JSON.stringify({
          theme_id: themeId,
          subtitle_mode: subtitleMode,
          max_subtitle_chars_per_line: maxSubChars,
          voice_id: voiceId,
          gap_ms: gapMs,
          storyboard_mode: storyboardMode,
          max_scene_seconds_pro: maxSceneSec,
          asset_concurrency: assetConcurrency,
          stage4_llm_concurrency: Math.min(assetConcurrency, stage4LlmConcurrency),
          enable_vision_qa: enableVisionQa,
          unified_script_audit: unifiedScriptAudit,
          enable_deterministic_card_templates: enableDeterministicCardTemplates,
          stage4_cache_warmup: stage4CacheWarmup,
          tts_provider: ttsProvider,
          tts_base_url: ttsBaseUrl,
          tts_model: ttsModel,
          tts_online_voice: ttsOnlineVoice,
          tts_speed: ttsSpeed,
          tts_api_key: clearTtsKey ? undefined : ttsApiKeyInput.trim() || undefined,
          clear_tts_api_key: clearTtsKey,
          asr_provider: asrProvider,
          asr_base_url: asrBaseUrl,
          asr_model: asrModel,
          asr_language: asrLanguage,
          asr_api_key: clearAsrKey ? undefined : asrApiKeyInput.trim() || undefined,
          clear_asr_api_key: clearAsrKey,
          llm_base_url: llmBaseUrl,
          llm_default_model: llmDefaultModel,
          llm_auxiliary_model: llmAuxiliaryModel,
          llm_api_key: llmApiKeyInput.trim() || undefined,
          llm_visual_base_url: llmVisualBaseUrl,
          llm_visual_model: llmVisualModel,
          llm_visual_api_key: clearVisualKey ? undefined : llmVisualApiKeyInput.trim() || undefined,
          clear_visual_api_key: clearVisualKey,
          llm_reasoning_effort: llmReasoningEffort,
          llm_visual_reasoning_effort: llmVisualReasoningEffort,
          llm_context_window: llmContextWindow,
          pronunciation_terms: terms,
        }),
      });
      applySettingsResponse(updated);
      setLlmApiKeyInput('');
      setLlmVisualApiKeyInput('');
      setClearVisualKey(false);
      setTtsApiKeyInput('');
      setClearTtsKey(false);
      setAsrApiKeyInput('');
      setClearAsrKey(false);
      await onRefreshEnv(false);
      if (!options?.silent) {
        toast('全部全局配置与密钥已同步保存至 .env / 项目配置并立即生效！', 'success');
      }
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      return false;
    } finally {
      setSaving(false);
    }
  }

  async function handleTestAudio() {
    setPingingAudio(true);
    try {
      if (hasUnsavedAudioChanges) {
        const saved = await saveAll({ silent: true });
        if (!saved) return;
      }
      const res = await apiRequest<{
        tts: { ok: boolean; detail: string };
        asr: { ok: boolean; detail: string };
      }>('/api/env/test-audio', { method: 'POST' });
      setAudioPingResult(res);
      await onRefreshEnv(false);
      if (res.tts.ok && res.asr.ok) {
        toast('语音合成 (TTS) 与校核对齐 (ASR) 检测通过！', 'success');
      } else {
        const errs = [
          !res.tts.ok ? `TTS: ${res.tts.detail}` : '',
          !res.asr.ok ? `ASR: ${res.asr.detail}` : '',
        ].filter(Boolean);
        toast(errs.join(' | '), 'error');
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setPingingAudio(false);
    }
  }

  async function handleDownloadMissingModels() {
    try {
      const job = await apiRequest<JobRecord>('/api/env/download-models', {
        method: 'POST',
        body: JSON.stringify({ models: env?.missing_models || [] }),
      });
      toast('已启动 Qwen3 本地模型下载任务，进度见顶部状态栏', 'info');
      onTrackJob(job, () => {
        void onRefreshEnv(false);
      });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  const runtimeLabelMap: Record<string, string> = {
    ffmpeg: 'FFmpeg',
    playwright: 'Playwright 浏览器',
    fonts: '开源字体',
    remotion: 'Remotion 动效引擎',
  };

  async function handleInstallMissingRuntime() {
    try {
      const job = await apiRequest<JobRecord>('/api/env/install-runtime', {
        method: 'POST',
        body: JSON.stringify({ components: env?.missing_runtime_components || [] }),
      });
      toast('已启动基础运行组件一键安装任务，进度见顶部状态栏', 'info');
      onTrackJob(job, () => {
        void onRefreshEnv(false);
      });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    }
  }

  function addTerm() {
    const k = newTerm.trim();
    const v = newReplacement.trim();
    if (!k || !v) {
      toast('请填写术语和目标读法', 'error');
      return;
    }
    setTerms((prev) => ({ ...prev, [k]: v }));
    setNewTerm('');
    setNewReplacement('');
  }

  function removeTerm(k: string) {
    setTerms((prev) => {
      const copy = { ...prev };
      delete copy[k];
      return copy;
    });
  }

  function applyVendorTemplateToModal(tpl: LlmVendorTemplate) {
    setPresetName(tpl.name);
    setPresetDesc(tpl.description);
    setPresetBaseUrl(tpl.baseUrl);
    setPresetDefaultModel(tpl.defaultModel);
    setPresetAuxModel(tpl.auxiliaryModel);
    setPresetVisualBaseUrl(tpl.visualBaseUrl);
    setPresetVisualModel(tpl.visualModel);
    setPresetReasoningEffort(tpl.reasoningEffort);
    setPresetVisualReasoningEffort(tpl.visualReasoningEffort);
    setPresetContextWindow(tpl.contextWindow);
    setPresetEnableVisionQa(Boolean(tpl.enableVisionQa));
    setPresetInheritApiKey(false);
    setPresetInheritVisualApiKey(false);
  }

  function openCreatePresetModal(tpl?: LlmVendorTemplate) {
    setEditingPresetId(null);
    setPresetName(tpl ? tpl.name : '');
    setPresetDesc(tpl ? tpl.description : '');
    setPresetBaseUrl(tpl ? tpl.baseUrl : 'https://api.deepseek.com');
    setPresetDefaultModel(tpl ? tpl.defaultModel : '');
    setPresetAuxModel(tpl ? tpl.auxiliaryModel : '');
    setPresetApiKeyInput('');
    setPresetShowApiKey(false);
    setPresetInheritApiKey(false);
    setPresetClearApiKey(false);
    setPresetExistingApiKeyMasked('');
    setPresetVisualBaseUrl(tpl ? tpl.visualBaseUrl : '');
    setPresetVisualModel(tpl ? tpl.visualModel : '');
    setPresetVisualApiKeyInput('');
    setPresetShowVisualApiKey(false);
    setPresetInheritVisualApiKey(false);
    setPresetClearVisualApiKey(false);
    setPresetExistingVisualApiKeyMasked('');
    setPresetReasoningEffort(tpl ? tpl.reasoningEffort : 'none');
    setPresetVisualReasoningEffort(tpl ? tpl.visualReasoningEffort : 'none');
    setPresetContextWindow(tpl ? tpl.contextWindow : 131072);
    setPresetEnableVisionQa(Boolean(tpl?.enableVisionQa));
    setPresetModalOpen(true);
  }

  function openSaveCurrentAsPresetModal() {
    const host = formatUrlHost(llmBaseUrl) || 'LLM';
    const modelShort = llmDefaultModel.trim() || 'default';
    setEditingPresetId(null);
    setPresetName(`${host} · ${modelShort}`.slice(0, 60));
    setPresetDesc('');
    setPresetBaseUrl(llmBaseUrl.trim() || 'https://api.deepseek.com');
    setPresetDefaultModel(llmDefaultModel.trim());
    setPresetAuxModel(llmAuxiliaryModel.trim());
    setPresetApiKeyInput(llmApiKeyInput.trim());
    setPresetShowApiKey(false);
    setPresetInheritApiKey(Boolean(data?.llm_secrets?.primary_key_configured && !llmApiKeyInput.trim()));
    setPresetClearApiKey(false);
    setPresetExistingApiKeyMasked('');
    setPresetVisualBaseUrl(llmVisualBaseUrl.trim());
    setPresetVisualModel(llmVisualModel.trim());
    setPresetVisualApiKeyInput(clearVisualKey ? '' : llmVisualApiKeyInput.trim());
    setPresetShowVisualApiKey(false);
    setPresetInheritVisualApiKey(
      Boolean(data?.llm_secrets?.visual_key_configured && !clearVisualKey && !llmVisualApiKeyInput.trim()),
    );
    setPresetClearVisualApiKey(false);
    setPresetExistingVisualApiKeyMasked('');
    setPresetReasoningEffort(llmReasoningEffort);
    setPresetVisualReasoningEffort(llmVisualReasoningEffort);
    setPresetContextWindow(llmContextWindow);
    setPresetEnableVisionQa(enableVisionQa);
    setPresetModalOpen(true);
  }

  function openEditPresetModal(preset: LLMPresetItem) {
    setEditingPresetId(preset.id);
    setPresetName(preset.name);
    setPresetDesc(preset.description || '');
    setPresetBaseUrl(preset.base_url);
    setPresetDefaultModel(preset.default_model);
    setPresetAuxModel(preset.auxiliary_model || '');
    setPresetApiKeyInput('');
    setPresetShowApiKey(false);
    setPresetInheritApiKey(false);
    setPresetClearApiKey(false);
    setPresetExistingApiKeyMasked(preset.has_api_key ? preset.api_key_masked : '');
    setPresetVisualBaseUrl(preset.visual_base_url || '');
    setPresetVisualModel(preset.visual_model || '');
    setPresetVisualApiKeyInput('');
    setPresetShowVisualApiKey(false);
    setPresetInheritVisualApiKey(false);
    setPresetClearVisualApiKey(false);
    setPresetExistingVisualApiKeyMasked(preset.has_visual_api_key ? preset.visual_api_key_masked : '');
    setPresetReasoningEffort(preset.reasoning_effort || 'none');
    setPresetVisualReasoningEffort(preset.visual_reasoning_effort || 'none');
    setPresetContextWindow(preset.context_window || 131072);
    setPresetEnableVisionQa(Boolean(preset.enable_vision_qa));
    setPresetModalOpen(true);
  }

  async function handleSavePreset(applyImmediately: boolean) {
    const trimmedName = presetName.trim();
    const trimmedUrl = presetBaseUrl.trim();
    const trimmedModel = presetDefaultModel.trim();
    if (!trimmedName) {
      toast('请填写预设名称', 'error');
      return;
    }
    if (!trimmedUrl) {
      toast('请填写主接口 API Base URL', 'error');
      return;
    }
    if (!trimmedModel) {
      toast('请填写纯文字写稿模型 ID', 'error');
      return;
    }
    setPresetSaving(true);
    try {
      const payload = {
        name: trimmedName,
        description: presetDesc.trim(),
        base_url: trimmedUrl,
        default_model: trimmedModel,
        auxiliary_model: presetAuxModel.trim(),
        api_key: presetClearApiKey ? undefined : presetApiKeyInput.trim() || undefined,
        inherit_current_api_key: !presetClearApiKey && !presetApiKeyInput.trim() && presetInheritApiKey,
        clear_api_key: presetClearApiKey,
        visual_base_url: presetVisualBaseUrl.trim(),
        visual_model: presetVisualModel.trim(),
        visual_api_key: presetClearVisualApiKey ? undefined : presetVisualApiKeyInput.trim() || undefined,
        inherit_current_visual_api_key:
          !presetClearVisualApiKey && !presetVisualApiKeyInput.trim() && presetInheritVisualApiKey,
        clear_visual_api_key: presetClearVisualApiKey,
        reasoning_effort: presetReasoningEffort,
        visual_reasoning_effort: presetVisualReasoningEffort,
        context_window: presetContextWindow,
        enable_vision_qa: presetEnableVisionQa,
        apply_immediately: applyImmediately,
      };
      const endpoint = editingPresetId
        ? `/api/settings/llm-presets/${encodeURIComponent(editingPresetId)}`
        : '/api/settings/llm-presets';
      const res = await apiRequest<{ preset: LLMPresetItem; settings: SettingsResponse }>(endpoint, {
        method: editingPresetId ? 'PUT' : 'POST',
        body: JSON.stringify(payload),
      });
      if (applyImmediately) {
        syncLlmFieldsFromSettings(res.settings);
        await onRefreshEnv(false);
        toast(
          res.preset.has_api_key
            ? `已保存并一键应用预设「${res.preset.name}」，配置与密钥已热生效！`
            : `已保存并应用预设「${res.preset.name}」（未保存独立主 Key，已沿用当前主 Key）`,
          'success',
        );
      } else {
        setData(res.settings);
        setLlmPresets(res.settings.llm_presets || []);
        setActiveLlmPresetId(res.settings.active_llm_preset_id || null);
        toast(
          editingPresetId ? `已更新预设「${res.preset.name}」` : `已新增预设「${res.preset.name}」，随时可一键应用`,
          'success',
        );
      }
      setPresetModalOpen(false);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setPresetSaving(false);
    }
  }

  async function handleApplyPreset(preset: LLMPresetItem) {
    setApplyingPresetId(preset.id);
    setConfirmDeletePresetId(null);
    try {
      const res = await apiRequest<{
        applied_preset: LLMPresetItem;
        used_preset_api_key: boolean;
        used_preset_visual_api_key: boolean;
        settings: SettingsResponse;
      }>(`/api/settings/llm-presets/${encodeURIComponent(preset.id)}/apply`, {
        method: 'POST',
      });
      syncLlmFieldsFromSettings(res.settings);
      await onRefreshEnv(false);
      toast(
        res.used_preset_api_key
          ? `已一键应用预设「${preset.name}」，接口/模型与密钥已立即全局生效！`
          : `已一键应用预设「${preset.name}」（该预设未存独立主 Key，已沿用当前主 Key）`,
        'success',
      );
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setApplyingPresetId(null);
    }
  }

  async function handleDeletePreset(preset: LLMPresetItem) {
    setDeletingPresetId(preset.id);
    try {
      const res = await apiRequest<{ deleted_id: string; settings: SettingsResponse }>(
        `/api/settings/llm-presets/${encodeURIComponent(preset.id)}`,
        { method: 'DELETE' },
      );
      setData(res.settings);
      setLlmPresets(res.settings.llm_presets || []);
      setActiveLlmPresetId(res.settings.active_llm_preset_id || null);
      setConfirmDeletePresetId(null);
      toast(`已删除预设「${preset.name}」`, 'info');
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
    } finally {
      setDeletingPresetId(null);
    }
  }

  const isOnlineTts = ttsProvider !== 'local';
  const isOnlineAsr = asrProvider !== 'local' && asrProvider !== 'disabled';

  return (
    <>
      <Topbar
        title="画面与声音偏好"
        crumb="配置护眼主题、字幕、本地/线上 TTS 与 ASR 引擎、发音词典与双大模型分工（除新建项目默认模式外均立即全局生效）"
        actions={
          <Button variant="primary" loading={saving} icon={<Save size={15} />} onClick={() => void saveAll()}>
            {hasAnyUnsavedChanges ? '保存全部配置*' : '保存全部配置'}
          </Button>
        }
      />

      <main className="content-scroll">
        {!data ? (
          <Card>正在加载配置…</Card>
        ) : (
          <div className="grid-2">
            {/* Left Column: Visual Comfort, Subtitles, Concurrency & Local Models */}
            <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
              <Card>
                <CardHeader
                  title="画面舒适度与开源字体"
                  subtitle="全局生效：新建与已有项目下次渲染/合片均立即应用新主题与字幕设置"
                  right={
                    <Badge tone="green">
                      <ShieldCheck size={12} /> 100% 开源可商用
                    </Badge>
                  }
                />

                <div className="field-label">白板视觉主题预设</div>
                <div className="theme-grid" style={{ marginBottom: 18 }}>
                  {data.theme_presets.map((tp) => {
                    const active = themeId === tp.style_id;
                    return (
                      <button
                        key={tp.style_id}
                        type="button"
                        className={`theme-tile ${active ? 'active' : ''}`.trim()}
                        style={{ background: tp.palette.background_primary }}
                        onClick={() => setThemeId(tp.style_id)}
                      >
                        <div
                          style={{
                            background: tp.palette.background_card,
                            border: `1px solid ${tp.palette.border_subtle}`,
                            borderRadius: 6,
                            padding: 10,
                            marginBottom: 8,
                          }}
                        >
                          <div
                            style={{
                              height: 7,
                              width: '55%',
                              borderRadius: 4,
                              background: tp.palette.text_primary,
                              marginBottom: 6,
                            }}
                          />
                          <div
                            style={{
                              height: 5,
                              width: '82%',
                              borderRadius: 3,
                              background: tp.palette.accent_primary,
                            }}
                          />
                        </div>
                        <div
                          style={{
                            fontSize: 12,
                            fontWeight: active ? 700 : 500,
                            color: active ? 'var(--accent-blue-dark)' : 'var(--text-secondary)',
                          }}
                        >
                          {active ? '✓ ' : ''}
                          {tp.style_name.replace('教学风格', '')}
                        </div>
                      </button>
                    );
                  })}
                </div>

                <div className="para-card" style={{ marginBottom: 16 }}>
                  <div style={{ fontWeight: 700, fontSize: 13 }}>
                    已内置离线开源字体（SIL OFL 1.1）
                  </div>
                  <div className="card-sub" style={{ marginTop: 4 }}>
                    正文/字幕：<strong>Noto Sans SC</strong>（静态 Medium 字幕专版已防 libass 过细） · 代码：
                    <strong>JetBrains Mono</strong>
                  </div>
                </div>

                <div className="grid-2" style={{ gap: 14 }}>
                  <div>
                    <div className="field-label">字幕封装方式</div>
                    <SegmentedControl<'burn' | 'soft'>
                      value={subtitleMode}
                      onChange={setSubtitleMode}
                      options={[
                        { value: 'burn', label: '硬烧录（通用）' },
                        { value: 'soft', label: '软字幕轨' },
                      ]}
                    />
                  </div>
                  <div>
                    <div className="field-label">单行字幕字数上限：{maxSubChars} 字</div>
                    <input
                      type="range"
                      min={14}
                      max={34}
                      value={maxSubChars}
                      style={{ width: '100%' }}
                      onChange={(e) => setMaxSubChars(Number(e.target.value))}
                    />
                  </div>
                </div>
              </Card>

              <Card>
                <CardHeader
                  title="防穿模质检、并发上限与分镜节奏"
                  subtitle="质检、并发与单镜时长对所有项目全局生效；分镜模式仅作为新建项目初始默认值"
                />
                <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                  <label style={{ display: 'flex', alignItems: 'center', gap: 10, cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={enableVisionQa}
                      onChange={(e) => setEnableVisionQa(e.target.checked)}
                    />
                    <span>
                      <strong>开启单镜 Vision QA 自动审图与返工</strong>
                      <div className="card-sub">
                        配合 DOM 6项几何防穿模检查，调用视觉模型自动拦截排版瑕疵（若视觉模型不支持图片输入将自动降级跳过）
                      </div>
                    </span>
                  </label>

                  <div>
                    <div className="field-label">新建项目默认分镜模式（不影响已有项目当前模式）</div>
                    <SegmentedControl<StoryboardMode>
                      value={storyboardMode}
                      onChange={setStoryboardMode}
                      options={[
                        { value: 'fast', label: 'Fast 极速（静态高清图板为主）' },
                        { value: 'pro', label: 'Pro 动效（动态板书+代码演示）' },
                      ]}
                    />
                  </div>

                  <div>
                    <div className="field-label">Pro 模式单镜最长持续时长：{maxSceneSec} 秒</div>
                    <input
                      type="range"
                      min={16}
                      max={54}
                      value={maxSceneSec}
                      style={{ width: '100%' }}
                      onChange={(e) => setMaxSceneSec(Number(e.target.value))}
                    />
                  </div>

                  <div className="grid-2" style={{ gap: 14 }}>
                    <div>
                      <div className="field-label">
                        Stage 4 资产渲染总并发：{assetConcurrency} 路
                      </div>
                      <input
                        type="range"
                        min={1}
                        max={10}
                        value={assetConcurrency}
                        style={{ width: '100%' }}
                        onChange={(e) => {
                          const nextAc = Number(e.target.value);
                          setAssetConcurrency(nextAc);
                          setStage4LlmConcurrency((prev) => Math.min(prev, nextAc));
                        }}
                      />
                      <div className="card-sub" style={{ marginTop: 2 }}>
                        控制 Chrome 并发渲染路数（Remotion 始终串行防爆内存）
                      </div>
                    </div>
                    <div>
                      <div className="field-label">
                        其中视觉 LLM 并发上限：{stage4LlmConcurrency} 路
                      </div>
                      <input
                        type="range"
                        min={1}
                        max={Math.max(1, assetConcurrency)}
                        value={Math.min(stage4LlmConcurrency, assetConcurrency)}
                        style={{ width: '100%' }}
                        onChange={(e) => setStage4LlmConcurrency(Number(e.target.value))}
                      />
                      <div className="card-sub" style={{ marginTop: 2 }}>
                        控制同时请求视觉代码模型的并发路数；API 限流时可调低
                      </div>
                    </div>
                  </div>
                </div>
              </Card>

              <Card>
                <CardHeader
                  title="专业术语读音词典（pronunciation_dict.json）"
                  subtitle="本地与线上 TTS 均自动生效；修改保存后仅重配受影响的段落"
                />
                <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
                  <input
                    className="input"
                    placeholder="原术语（如 useEffect）"
                    value={newTerm}
                    onChange={(e) => setNewTerm(e.target.value)}
                  />
                  <input
                    className="input"
                    placeholder="目标读法（如 use Effect）"
                    value={newReplacement}
                    onChange={(e) => setNewReplacement(e.target.value)}
                  />
                  <Button variant="primary" size="sm" icon={<Plus size={14} />} onClick={addTerm}>
                    添加
                  </Button>
                </div>

                <div style={{ display: 'flex', flexDirection: 'column', gap: 6, maxHeight: 200, overflowY: 'auto' }}>
                  {Object.entries(terms).length === 0 ? (
                    <div className="card-sub">暂无自定义术语读音映射</div>
                  ) : (
                    Object.entries(terms).map(([k, v]) => (
                      <div className="basket-row" key={k}>
                        <span className="mono" style={{ fontWeight: 600 }}>
                          {k}
                        </span>
                        <span style={{ color: 'var(--text-muted)' }}>→</span>
                        <span style={{ flex: 1 }}>{v}</span>
                        <Button size="sm" variant="ghost" onClick={() => removeTerm(k)}>
                          <Trash2 size={13} />
                        </Button>
                      </div>
                    ))
                  )}
                </div>
              </Card>

              {env?.missing_runtime_components && env.missing_runtime_components.length > 0 && (
                <Card style={{ borderColor: '#3B82F6', background: '#EFF6FF' }}>
                  <CardHeader
                    title="检测到基础运行组件缺失（FFmpeg / 浏览器 / 开源字体 / Remotion）"
                    subtitle={`缺失项：${env.missing_runtime_components
                      .map((c) => runtimeLabelMap[c] || c)
                      .join('、')}（Pro 模式 Remotion 动效与本地合片前将自动校验，缺失会早停以防浪费 Token）`}
                    right={
                      <Button
                        size="sm"
                        variant="primary"
                        icon={<Download size={14} />}
                        onClick={() => void handleInstallMissingRuntime()}
                      >
                        一键安装缺失组件
                      </Button>
                    }
                  />
                  <div className="card-sub">
                    将自动安装便携版 FFmpeg 到 <span className="mono">services_data/bin/</span>、补齐 Playwright Chromium 与开源字体到{' '}
                    <span className="mono">services_data/fonts/</span>，并按需为 <span className="mono">workbuddy/scripts</span> 安装 Remotion Node 依赖，无需管理员权限或修改系统 PATH。
                  </div>
                </Card>
              )}

              {env?.missing_models && env.missing_models.length > 0 && (
                <Card style={{ borderColor: '#F59E0B', background: '#FFFBEB' }}>
                  <CardHeader
                    title="检测到本地 Qwen3 语音/对齐权重缺失"
                    subtitle={`缺失组件：${env.missing_models.join('、')}（本地模式需下载权重；若显存不足，也可直接在右侧切换为「线上语音 API / 关闭 ASR」免下载）`}
                    right={
                      <Button
                        size="sm"
                        variant="primary"
                        icon={<Download size={14} />}
                        onClick={() => void handleDownloadMissingModels()}
                      >
                        一键下载缺失模型
                      </Button>
                    }
                  />
                  <div className="card-sub">
                    将自动从 ModelScope 下载到仓库本地 <span className="mono">models/</span> 目录，下载期间可照常浏览界面。
                  </div>
                </Card>
              )}
            </div>

            {/* Right Column: TTS (Local/Online), ASR (Local/Online/Disabled), and Dual LLM */}
            <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
              {/* TTS Engine Card */}
              <Card>
                <CardHeader
                  title="语音合成引擎（TTS：支持本地 GPU / 线上零显存切换）"
                  subtitle={
                    isOnlineTts
                      ? '线上云端语音合成：无需本机 GPU 显存，支持 OpenAI 兼容 / 阿里云百炼 / MiniMax'
                      : '本地 Qwen3-TTS 零端口直调：免 API 费用、隐私离线、跑完自动释放显存'
                  }
                  right={
                    <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                      <Button
                        size="sm"
                        loading={pingingAudio}
                        icon={<Activity size={13} />}
                        onClick={() => void handleTestAudio()}
                      >
                        测试语音/ASR
                      </Button>
                      <Volume2 size={16} color="#2563EB" />
                    </div>
                  }
                />

                {audioPingResult?.tts && (
                  <div
                    className="para-card"
                    style={{
                      marginBottom: 12,
                      borderColor: audioPingResult.tts.ok ? '#A7F3D0' : '#FECACA',
                      background: audioPingResult.tts.ok ? '#ECFDF5' : '#FEF2F2',
                      fontSize: 12,
                    }}
                  >
                    <strong>{audioPingResult.tts.ok ? '✓ TTS 状态：' : '⚠ TTS 异常：'}</strong>
                    <span className="mono">{audioPingResult.tts.detail}</span>
                  </div>
                )}

                <div style={{ marginBottom: 14 }}>
                  <div className="field-label">TTS 运行方式</div>
                  <SegmentedControl<'local' | 'online'>
                    value={isOnlineTts ? 'online' : 'local'}
                    onChange={(mode) => {
                      if (mode === 'local') {
                        setTtsProvider('local');
                      } else if (ttsProvider === 'local') {
                        setTtsProvider('openai_compat');
                      }
                    }}
                    options={[
                      {
                        value: 'local',
                        label: (
                          <>
                            <Cpu size={12} /> 本地 Qwen3-TTS (GPU)
                          </>
                        ),
                      },
                      {
                        value: 'online',
                        label: (
                          <>
                            <Cloud size={12} /> 线上语音 API (零显存)
                          </>
                        ),
                      },
                    ]}
                  />
                </div>

                {!isOnlineTts ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 16 }}>
                    {data.voices.map((v) => {
                      const active = voiceId === v.id;
                      return (
                        <div
                          key={v.id}
                          className={`lesson-row-card ${active ? 'selected' : ''}`.trim()}
                          style={{ marginBottom: 0, padding: '10px 14px' }}
                          onClick={() => setVoiceId(v.id)}
                        >
                          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                            <strong className="mono">{v.name}</strong>
                            {active && <Badge tone="blue">当前默认</Badge>}
                          </div>
                          <div className="card-sub" style={{ marginTop: 2 }}>
                            {v.desc}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="para-card" style={{ marginBottom: 16 }}>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 10,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div style={{ fontWeight: 700, fontSize: 13 }}>线上 TTS 协议与服务商</div>
                      {clearTtsKey ? (
                        <Badge tone="blue">保存后清除独立 Key</Badge>
                      ) : data.audio_secrets?.tts_key_configured ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 独立 Key {data.audio_secrets.tts_key_masked}
                        </Badge>
                      ) : data.audio_secrets?.tts_uses_shared_key ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 已自动复用同域名/环境 Key
                        </Badge>
                      ) : (
                        <Badge tone="amber">请配置 TTS API Key</Badge>
                      )}
                    </div>

                    <div style={{ marginBottom: 10 }}>
                      <SegmentedControl<Exclude<TTSProvider, 'local'>>
                        value={ttsProvider as Exclude<TTSProvider, 'local'>}
                        onChange={(p) => setTtsProvider(p)}
                        options={[
                          { value: 'openai_compat', label: 'OpenAI 兼容' },
                          { value: 'dashscope', label: '阿里云百炼' },
                          { value: 'minimax', label: 'MiniMax T2A' },
                        ]}
                      />
                    </div>

                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 12 }}>
                      <span className="card-sub" style={{ alignSelf: 'center' }}>
                        快速填入预设：
                      </span>
                      {ONLINE_TTS_PRESETS.map((p) => (
                        <Button
                          key={p.label}
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setTtsProvider(p.provider);
                            setTtsBaseUrl(p.baseUrl);
                            setTtsModel(p.model);
                            setTtsOnlineVoice(p.voice);
                          }}
                        >
                          {p.label}
                        </Button>
                      ))}
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">TTS API Base URL</label>
                          <input
                            className="input mono"
                            placeholder={
                              ttsProvider === 'dashscope'
                                ? 'https://dashscope.aliyuncs.com/api/v1'
                                : ttsProvider === 'minimax'
                                  ? 'https://api.minimax.cn/v1'
                                  : 'https://api.openai.com/v1'
                            }
                            value={ttsBaseUrl}
                            onChange={(e) => setTtsBaseUrl(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="field-label">TTS 模型 ID</label>
                          <input
                            className="input mono"
                            placeholder={
                              ttsProvider === 'dashscope'
                                ? 'qwen3-tts-flash'
                                : ttsProvider === 'minimax'
                                  ? 'speech-2.8-hd'
                                  : 'tts-1 / FunAudioLLM/CosyVoice2-0.5B'
                            }
                            value={ttsModel}
                            onChange={(e) => setTtsModel(e.target.value)}
                          />
                        </div>
                      </div>

                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">线上音色 ID（online_voice）</label>
                          <input
                            className="input mono"
                            placeholder={
                              ttsProvider === 'dashscope'
                                ? 'Serena / Cherry / Ethan'
                                : ttsProvider === 'minimax'
                                  ? 'presenter_male / female-shaonv'
                                  : 'alloy / nova / 硅基流动完整音色ID'
                            }
                            value={ttsOnlineVoice}
                            onChange={(e) => setTtsOnlineVoice(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="field-label">线上语速倍率（speed）：{ttsSpeed.toFixed(2)}x</label>
                          <input
                            type="range"
                            min={0.6}
                            max={1.6}
                            step={0.05}
                            value={ttsSpeed}
                            style={{ width: '100%' }}
                            onChange={(e) => setTtsSpeed(Number(e.target.value))}
                          />
                        </div>
                      </div>

                      <div>
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <label className="field-label">
                            线上 TTS API Key（写入 <span className="mono">.env</span> 的{' '}
                            <span className="mono">{data.audio_secrets?.tts_key_env || 'D2L_TTS_API_KEY'}</span>）
                          </label>
                          {data.audio_secrets?.tts_key_configured && !clearTtsKey && (
                            <button
                              type="button"
                              style={{
                                border: 'none',
                                background: 'none',
                                color: '#DC2626',
                                fontSize: 11,
                                cursor: 'pointer',
                                padding: 0,
                              }}
                              onClick={() => {
                                setClearTtsKey(true);
                                setTtsApiKeyInput('');
                              }}
                            >
                              清除独立 Key
                            </button>
                          )}
                        </div>
                        <div style={{ display: 'flex', gap: 6 }}>
                          <input
                            type={showTtsKey ? 'text' : 'password'}
                            className="input mono"
                            autoComplete="off"
                            disabled={clearTtsKey}
                            placeholder={
                              clearTtsKey
                                ? '已标记清除，点击保存后生效'
                                : data.audio_secrets?.tts_key_configured
                                  ? `已保存 ${data.audio_secrets.tts_key_masked}（留空保持不变）`
                                  : '请输入 API Key（若与主 LLM 同域名则可留空自动复用）'
                            }
                            value={ttsApiKeyInput}
                            onChange={(e) => setTtsApiKeyInput(e.target.value)}
                          />
                          <Button
                            size="sm"
                            variant="ghost"
                            title={showTtsKey ? '隐藏密钥' : '显示密钥'}
                            onClick={() => setShowTtsKey((v) => !v)}
                          >
                            {showTtsKey ? <EyeOff size={14} /> : <Eye size={14} />}
                          </Button>
                        </div>
                      </div>
                    </div>
                  </div>
                )}

                <div>
                  <div className="field-label">段落间停顿留白（gap_ms）：{gapMs} ms</div>
                  <input
                    type="range"
                    min={150}
                    max={1200}
                    step={30}
                    value={gapMs}
                    style={{ width: '100%' }}
                    onChange={(e) => setGapMs(Number(e.target.value))}
                  />
                </div>
              </Card>

              {/* ASR & Alignment Card */}
              <Card>
                <CardHeader
                  title="语音校核与字幕对齐（ASR / Aligner）"
                  subtitle={
                    asrProvider === 'local'
                      ? '本地 Qwen3-ASR + ForcedAligner：完整术语校核与逐词毫秒对齐，用完释放显存'
                      : asrProvider === 'disabled'
                        ? '已关闭 ASR：免显存、零额外费用；由 FFmpeg 48kHz 采样拼接锁定段落精确时长并比例切分字幕'
                        : '线上 ASR API：免本地 GPU 显存，支持 OpenAI Whisper / Groq / 硅基流动 / 阿里云百炼'
                  }
                  right={<Mic size={16} color="#2563EB" />}
                />

                {audioPingResult?.asr && (
                  <div
                    className="para-card"
                    style={{
                      marginBottom: 12,
                      borderColor: audioPingResult.asr.ok ? '#A7F3D0' : '#FECACA',
                      background: audioPingResult.asr.ok ? '#ECFDF5' : '#FEF2F2',
                      fontSize: 12,
                    }}
                  >
                    <strong>{audioPingResult.asr.ok ? '✓ ASR 状态：' : '⚠ ASR 异常：'}</strong>
                    <span className="mono">{audioPingResult.asr.detail}</span>
                  </div>
                )}

                <div style={{ marginBottom: 12 }}>
                  <SegmentedControl<'local' | 'online' | 'disabled'>
                    value={asrProvider === 'local' ? 'local' : asrProvider === 'disabled' ? 'disabled' : 'online'}
                    onChange={(mode) => {
                      if (mode === 'local') setAsrProvider('local');
                      else if (mode === 'disabled') setAsrProvider('disabled');
                      else if (asrProvider === 'local' || asrProvider === 'disabled') {
                        setAsrProvider('openai_compat');
                      }
                    }}
                    options={[
                      { value: 'local', label: '本地 Qwen3-ASR+对齐' },
                      { value: 'online', label: '线上 ASR API' },
                      { value: 'disabled', label: '关闭 ASR（免显存/零费）' },
                    ]}
                  />
                </div>

                {isOnlineAsr && (
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 10,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div style={{ fontWeight: 700, fontSize: 13 }}>线上 ASR 协议配置</div>
                      {clearAsrKey ? (
                        <Badge tone="blue">保存后清除独立 Key</Badge>
                      ) : data.audio_secrets?.asr_key_configured ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 独立 Key {data.audio_secrets.asr_key_masked}
                        </Badge>
                      ) : data.audio_secrets?.asr_uses_shared_key ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 已自动复用同域名/TTS Key
                        </Badge>
                      ) : (
                        <Badge tone="amber">请配置 ASR API Key</Badge>
                      )}
                    </div>

                    <div style={{ marginBottom: 10 }}>
                      <SegmentedControl<Exclude<ASRProvider, 'local' | 'disabled'>>
                        value={asrProvider as Exclude<ASRProvider, 'local' | 'disabled'>}
                        onChange={(p) => setAsrProvider(p)}
                        options={[
                          { value: 'openai_compat', label: 'OpenAI 兼容 (/audio/transcriptions)' },
                          { value: 'dashscope', label: '阿里云百炼 (Qwen3-ASR)' },
                        ]}
                      />
                    </div>

                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 12 }}>
                      <span className="card-sub" style={{ alignSelf: 'center' }}>
                        快速填入预设：
                      </span>
                      {ONLINE_ASR_PRESETS.map((p) => (
                        <Button
                          key={p.label}
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setAsrProvider(p.provider);
                            setAsrBaseUrl(p.baseUrl);
                            setAsrModel(p.model);
                          }}
                        >
                          {p.label}
                        </Button>
                      ))}
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">ASR API Base URL</label>
                          <input
                            className="input mono"
                            placeholder={
                              asrProvider === 'dashscope'
                                ? 'https://dashscope.aliyuncs.com/compatible-mode/v1'
                                : 'https://api.openai.com/v1'
                            }
                            value={asrBaseUrl}
                            onChange={(e) => setAsrBaseUrl(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="field-label">ASR 模型 ID</label>
                          <input
                            className="input mono"
                            placeholder={
                              asrProvider === 'dashscope'
                                ? 'qwen3-asr-flash'
                                : 'whisper-1 / whisper-large-v3-turbo'
                            }
                            value={asrModel}
                            onChange={(e) => setAsrModel(e.target.value)}
                          />
                        </div>
                      </div>

                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">语言提示（可选，ISO 代码如 zh / en）</label>
                          <input
                            className="input mono"
                            placeholder="留空自动识别"
                            value={asrLanguage}
                            onChange={(e) => setAsrLanguage(e.target.value)}
                          />
                        </div>
                        <div>
                          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                            <label className="field-label">
                              ASR API Key（<span className="mono">{data.audio_secrets?.asr_key_env || 'D2L_ASR_API_KEY'}</span>）
                            </label>
                            {data.audio_secrets?.asr_key_configured && !clearAsrKey && (
                              <button
                                type="button"
                                style={{
                                  border: 'none',
                                  background: 'none',
                                  color: '#DC2626',
                                  fontSize: 11,
                                  cursor: 'pointer',
                                  padding: 0,
                                }}
                                onClick={() => {
                                  setClearAsrKey(true);
                                  setAsrApiKeyInput('');
                                }}
                              >
                                清除
                              </button>
                            )}
                          </div>
                          <div style={{ display: 'flex', gap: 6 }}>
                            <input
                              type={showAsrKey ? 'text' : 'password'}
                              className="input mono"
                              autoComplete="off"
                              disabled={clearAsrKey}
                              placeholder={
                                clearAsrKey
                                  ? '已标记清除'
                                  : data.audio_secrets?.asr_key_configured
                                    ? `已保存 ${data.audio_secrets.asr_key_masked}`
                                    : '同域名可留空复用 TTS/LLM Key'
                              }
                              value={asrApiKeyInput}
                              onChange={(e) => setAsrApiKeyInput(e.target.value)}
                            />
                            <Button
                              size="sm"
                              variant="ghost"
                              title={showAsrKey ? '隐藏密钥' : '显示密钥'}
                              onClick={() => setShowAsrKey((v) => !v)}
                            >
                              {showAsrKey ? <EyeOff size={14} /> : <Eye size={14} />}
                            </Button>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                )}

                {asrProvider === 'disabled' && (
                  <div className="card-sub">
                    当前将跳过 ASR 术语复核与逐词对齐；若线上 TTS 偶有误读，仍可在单课工坊 Stage 3A 逐段试听并通过「纠偏 / 仅重配本段」快速修复。
                  </div>
                )}
              </Card>

              {/* Dual LLM Card */}
              <Card>
                <CardHeader
                  title="大模型分工路由与独立 API Key 配置"
                  subtitle="仅把「纯文字写稿」交给高阶 Pro 模型，其余提取、审核、分镜填槽与视觉代码统一交由高性价比轻量模型（密钥仅写入本地 .env）"
                  right={
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                      <Button
                        size="sm"
                        variant={hasUnsavedLlmChanges ? 'primary' : 'secondary'}
                        loading={saving}
                        icon={<Save size={13} />}
                        onClick={() => void saveAll()}
                      >
                        {hasUnsavedLlmChanges ? '保存全部配置*' : '保存全部配置'}
                      </Button>
                      <Button
                        size="sm"
                        loading={pinging}
                        icon={<Activity size={13} />}
                        onClick={async () => {
                          setPinging(true);
                          try {
                            if (hasUnsavedLlmChanges) {
                              const saved = await saveAll({ silent: true });
                              if (!saved) return;
                            }
                            const res = await onRefreshEnv(true);
                            if (res && !res.llm.ok) {
                              toast(`模型连通性测试失败：${res.llm.detail}`, 'error');
                            } else {
                              toast('双模型连通性测试通过，详情见下方状态', 'success');
                            }
                          } finally {
                            setPinging(false);
                          }
                        }}
                      >
                        测试连通性
                      </Button>
                    </div>
                  }
                />

                {env?.llm && (
                  <div
                    className="para-card"
                    style={{
                      marginBottom: 14,
                      borderColor: env.llm.ok ? '#A7F3D0' : '#FECACA',
                      background: env.llm.ok ? '#ECFDF5' : '#FEF2F2',
                      fontSize: 12,
                    }}
                  >
                    <strong>{env.llm.ok ? '✓ 接口状态：' : '⚠ 接口异常：'}</strong>
                    <span className="mono">{env.llm.detail}</span>
                  </div>
                )}

                <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
                  {/* Block 0: Saved LLM Presets for One-Click Switching */}
                  <div
                    className="para-card"
                    style={{
                      marginBottom: 0,
                      background: '#F8FAFC',
                      borderColor: '#DBEAFE',
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 10,
                        flexWrap: 'wrap',
                      }}
                    >
                      <div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 700, fontSize: 13 }}>
                          <Layers size={14} color="#2563EB" />
                          <span>LLM 预设配置（一键切换生效）</span>
                          {llmPresets.length > 0 && <Badge tone="blue">{llmPresets.length} 套</Badge>}
                        </div>
                        <div className="card-sub" style={{ marginTop: 2 }}>
                          可保存多套接口、模型分工、思考强度与独立 API Key（仅存本地忽略文件），一键切换并立即热重载
                        </div>
                      </div>
                      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                        <Button
                          size="sm"
                          variant="secondary"
                          icon={<BookmarkPlus size={13} />}
                          onClick={openSaveCurrentAsPresetModal}
                        >
                          存当前为预设
                        </Button>
                        <Button
                          size="sm"
                          variant="primary"
                          icon={<Plus size={13} />}
                          onClick={() => openCreatePresetModal()}
                        >
                          新增预设
                        </Button>
                      </div>
                    </div>

                    {llmPresets.length === 0 ? (
                      <div
                        style={{
                          border: '1px dashed #CBD5E1',
                          borderRadius: 10,
                          padding: '12px 14px',
                          background: '#FFFFFF',
                        }}
                      >
                        <div className="card-sub" style={{ marginBottom: 8 }}>
                          还没有保存任何预设配置。点击上方「存当前为预设」保留当前可用配置，或基于常用厂商模板快速新建一套预设：
                        </div>
                        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                          {LLM_VENDOR_TEMPLATES.map((tpl) => (
                            <Button
                              key={tpl.label}
                              size="sm"
                              variant="ghost"
                              icon={<Plus size={12} />}
                              onClick={() => openCreatePresetModal(tpl)}
                            >
                              {tpl.label}
                            </Button>
                          ))}
                        </div>
                      </div>
                    ) : (
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                        {llmPresets.map((preset) => {
                          const isActive = activeLlmPresetId === preset.id;
                          const isConfirmingDelete = confirmDeletePresetId === preset.id;
                          const primaryHost = formatUrlHost(preset.base_url);
                          const visualHost = formatUrlHost(preset.visual_base_url);
                          return (
                            <div
                              key={preset.id}
                              style={{
                                borderRadius: 10,
                                border: `1px solid ${isActive ? '#60A5FA' : '#E2E8F0'}`,
                                background: isActive ? '#EFF6FF' : '#FFFFFF',
                                padding: '10px 12px',
                                transition: 'border-color 0.14s, background 0.14s',
                              }}
                            >
                              <div
                                style={{
                                  display: 'flex',
                                  alignItems: 'center',
                                  justifyContent: 'space-between',
                                  gap: 8,
                                  flexWrap: 'wrap',
                                }}
                              >
                                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', minWidth: 0 }}>
                                  <strong style={{ fontSize: 13 }}>{preset.name}</strong>
                                  {isActive && (
                                    <Badge tone="blue">
                                      <Check size={11} /> 当前生效
                                    </Badge>
                                  )}
                                  {preset.has_api_key ? (
                                    <Badge tone="green">
                                      <KeyRound size={10} /> {preset.api_key_masked}
                                    </Badge>
                                  ) : (
                                    <Badge tone="amber">未存主 Key</Badge>
                                  )}
                                  {preset.has_visual_api_key && (
                                    <Badge tone="green">视觉独立 Key</Badge>
                                  )}
                                  {preset.enable_vision_qa && (
                                    <Badge tone="blue">视觉检查</Badge>
                                  )}
                                </div>

                                <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexShrink: 0 }}>
                                  {isConfirmingDelete ? (
                                    <>
                                      <Button
                                        size="sm"
                                        variant="danger"
                                        loading={deletingPresetId === preset.id}
                                        onClick={() => void handleDeletePreset(preset)}
                                      >
                                        确认删除
                                      </Button>
                                      <Button
                                        size="sm"
                                        variant="ghost"
                                        onClick={() => setConfirmDeletePresetId(null)}
                                      >
                                        取消
                                      </Button>
                                    </>
                                  ) : (
                                    <>
                                      <Button
                                        size="sm"
                                        variant={isActive ? 'secondary' : 'primary'}
                                        loading={applyingPresetId === preset.id}
                                        icon={<Zap size={12} />}
                                        onClick={() => void handleApplyPreset(preset)}
                                      >
                                        {isActive ? '重新应用' : '一键应用'}
                                      </Button>
                                      <Button
                                        size="sm"
                                        variant="ghost"
                                        title="编辑预设"
                                        onClick={() => openEditPresetModal(preset)}
                                      >
                                        <Pencil size={13} />
                                      </Button>
                                      <Button
                                        size="sm"
                                        variant="ghost"
                                        title="删除预设"
                                        onClick={() => setConfirmDeletePresetId(preset.id)}
                                      >
                                        <Trash2 size={13} />
                                      </Button>
                                    </>
                                  )}
                                </div>
                              </div>

                              <div
                                className="mono"
                                style={{
                                  fontSize: 11.5,
                                  color: '#475569',
                                  marginTop: 5,
                                  lineHeight: 1.5,
                                  wordBreak: 'break-all',
                                }}
                              >
                                写稿: <strong>{preset.default_model}</strong>
                                {preset.auxiliary_model ? (
                                  <>
                                    {' · '}辅助: <strong>{preset.auxiliary_model}</strong>
                                  </>
                                ) : null}
                                {' · '}视觉: <strong>{preset.visual_model || preset.default_model}</strong>
                                {' · '}思考: {preset.reasoning_effort}/{preset.visual_reasoning_effort}
                                {' · '}上下文: {formatContextWindowLabel(preset.context_window || 131072)}
                                {primaryHost ? ` · ${primaryHost}` : ''}
                                {visualHost && visualHost !== primaryHost ? ` (视觉→${visualHost})` : ''}
                              </div>

                              {preset.description && (
                                <div className="card-sub" style={{ marginTop: 3 }}>
                                  {preset.description}
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  {/* Model 1 & 2: Pure Text Writing Model vs Other Auxiliary Models */}
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 8,
                      }}
                    >
                      <div style={{ fontWeight: 700, fontSize: 13 }}>
                        1. 纯文字写稿模型 & 其他文本辅助模型（Stage 1~3 · 共用主接口与 Key）
                      </div>
                      {data.llm_secrets?.primary_key_configured ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 已配置 {data.llm_secrets.primary_key_masked}
                        </Badge>
                      ) : (
                        <Badge tone="amber">未配置 Key</Badge>
                      )}
                    </div>

                    <div
                      style={{
                        fontSize: 12,
                        lineHeight: 1.55,
                        color: '#475569',
                        background: '#F8FAFC',
                        border: '1px solid #E2E8F0',
                        borderRadius: 8,
                        padding: '8px 10px',
                        marginBottom: 10,
                      }}
                    >
                      <div>
                        <strong>纯文字写稿模型（推荐 Pro）：</strong>仅用于{' '}
                        <span className="mono">script_writer</span>（Stage 2 口播逐字稿撰写/修订）与{' '}
                        <span className="mono">curriculum_architect</span>（Stage 1 课程大纲编排）。
                      </div>
                      <div>
                        <strong>其他辅助任务模型（推荐 Flash）：</strong>用于{' '}
                        <span className="mono">book_analyst</span>（章节提取）、
                        <span className="mono">curriculum_auditor / script_auditor</span>（大纲与讲稿审核）、
                        <span className="mono">storyboard_designer</span>（Stage 3 分镜填槽）；单价约为 Pro 的 1/4。
                      </div>
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div>
                        <label className="field-label">主接口 API Base URL（写稿模型与辅助模型共用）</label>
                        <input
                          className="input mono"
                          placeholder="https://api.deepseek.com"
                          value={llmBaseUrl}
                          onChange={(e) => setLlmBaseUrl(e.target.value)}
                        />
                      </div>

                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">纯文字写稿模型 ID（仅写讲稿 / 编大纲）</label>
                          <input
                            className="input mono"
                            placeholder="deepseek-v4-pro"
                            value={llmDefaultModel}
                            onChange={(e) => setLlmDefaultModel(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="field-label">
                            其他辅助任务模型 ID（章节提取 / 质量审核 / 分镜设计）
                          </label>
                          <input
                            className="input mono"
                            placeholder="推荐 deepseek-flash（留空则回退同写稿模型）"
                            value={llmAuxiliaryModel}
                            onChange={(e) => setLlmAuxiliaryModel(e.target.value)}
                          />
                        </div>
                      </div>

                      <div>
                        <label className="field-label">
                          主接口 API Key（供写稿与辅助模型共用，写入本地 <span className="mono">.env</span> 的{' '}
                          <span className="mono">{data.llm_secrets?.primary_key_env || 'D2L_LLM_API_KEY'}</span>）
                        </label>
                        <div style={{ display: 'flex', gap: 6 }}>
                          <input
                            type={showPrimaryKey ? 'text' : 'password'}
                            className="input mono"
                            autoComplete="off"
                            placeholder={
                              data.llm_secrets?.primary_key_configured
                                ? `已保存 ${data.llm_secrets.primary_key_masked}（留空保持不变，填写则覆盖）`
                                : '请输入 sk-... 密钥'
                            }
                            value={llmApiKeyInput}
                            onChange={(e) => setLlmApiKeyInput(e.target.value)}
                          />
                          <Button
                            size="sm"
                            variant="ghost"
                            title={showPrimaryKey ? '隐藏密钥' : '显示密钥'}
                            onClick={() => setShowPrimaryKey((v) => !v)}
                          >
                            {showPrimaryKey ? <EyeOff size={14} /> : <Eye size={14} />}
                          </Button>
                        </div>
                      </div>
                    </div>
                  </div>

                  {/* Model 2: Visual & Video Production */}
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 10,
                      }}
                    >
                      <div style={{ fontWeight: 700, fontSize: 13 }}>
                        2. 其他模型：视觉画面与动效代码模型（Stage 4：SVG / HTML 动效 / Remotion / Vision QA）
                      </div>
                      {clearVisualKey ? (
                        <Badge tone="blue">保存后将复用写稿模型 Key</Badge>
                      ) : data.llm_secrets?.visual_key_configured ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 独立 Key {data.llm_secrets.visual_key_masked}
                        </Badge>
                      ) : (
                        <Badge tone="gray">当前复用写稿模型 Key</Badge>
                      )}
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">视觉模型独立 Base URL（可选）</label>
                          <input
                            className="input mono"
                            placeholder="留空则复用上方写稿模型 Base URL"
                            value={llmVisualBaseUrl}
                            onChange={(e) => setLlmVisualBaseUrl(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="field-label">视觉代码模型 ID（visual_coder）</label>
                          <input
                            className="input mono"
                            placeholder="deepseek-flash / claude / gemini 等"
                            value={llmVisualModel}
                            onChange={(e) => setLlmVisualModel(e.target.value)}
                          />
                        </div>
                      </div>

                      <div>
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 8,
                          }}
                        >
                          <label className="field-label">
                            视觉模型独立 API Key（可选，写入{' '}
                            <span className="mono">
                              {data.llm_secrets?.visual_key_env || 'D2L_VISUAL_LLM_API_KEY'}
                            </span>
                            ）
                          </label>
                          {data.llm_secrets?.visual_key_configured && !clearVisualKey && (
                            <button
                              type="button"
                              style={{
                                border: 'none',
                                background: 'none',
                                color: '#DC2626',
                                fontSize: 11,
                                cursor: 'pointer',
                                padding: 0,
                              }}
                              onClick={() => {
                                setClearVisualKey(true);
                                setLlmVisualApiKeyInput('');
                              }}
                            >
                              清除独立 Key（改回复用写稿 Key）
                            </button>
                          )}
                        </div>
                        <div style={{ display: 'flex', gap: 6 }}>
                          <input
                            type={showVisualKey ? 'text' : 'password'}
                            className="input mono"
                            autoComplete="off"
                            disabled={clearVisualKey}
                            placeholder={
                              clearVisualKey
                                ? '已标记清除，点击右上角「保存全部配置」后生效'
                                : data.llm_secrets?.visual_key_configured
                                  ? `已保存独立 Key ${data.llm_secrets.visual_key_masked}（留空保持不变）`
                                  : '留空则自动复用写稿模型 API Key；若使用不同服务商请在此填写'
                            }
                            value={llmVisualApiKeyInput}
                            onChange={(e) => setLlmVisualApiKeyInput(e.target.value)}
                          />
                          <Button
                            size="sm"
                            variant="ghost"
                            title={showVisualKey ? '隐藏密钥' : '显示密钥'}
                            onClick={() => setShowVisualKey((v) => !v)}
                          >
                            {showVisualKey ? <EyeOff size={14} /> : <Eye size={14} />}
                          </Button>
                        </div>
                      </div>

                      <div
                        style={{
                          padding: '10px 12px',
                          borderRadius: 10,
                          border: enableVisionQa ? '1px solid #93C5FD' : '1px solid #E2E8F0',
                          background: enableVisionQa ? '#EFF6FF' : '#F8FAFC',
                        }}
                      >
                        <label style={{ display: 'flex', alignItems: 'flex-start', gap: 9, cursor: 'pointer' }}>
                          <input
                            type="checkbox"
                            style={{ marginTop: 3 }}
                            checked={enableVisionQa}
                            onChange={(e) => setEnableVisionQa(e.target.checked)}
                          />
                          <span>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                              <strong style={{ fontSize: 12.5 }}>
                                开启 LLM 视觉检查（Vision QA · 直接复用上方视觉模型）
                              </strong>
                              <Badge tone={enableVisionQa ? 'blue' : 'gray'}>
                                {enableVisionQa ? '已开启' : '未开启'}
                              </Badge>
                            </div>
                            <div className="card-sub" style={{ marginTop: 2 }}>
                              若当前视觉模型支持图片/多模态输入（如 Gemini / Claude / GPT-4o / Qwen-VL），勾选后将在 Stage 4 渲染出图后自动审图拦截排版瑕疵并返工；若模型不支持图片或调用出错，系统将自动熔断回退为纯 DOM 6项几何检查，绝不中断出片。
                            </div>
                          </span>
                        </label>
                      </div>
                    </div>
                  </div>

                  {/* Block 3: Token & Cost Optimization */}
                  <div className="para-card" style={{ marginBottom: 0 }}>
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        marginBottom: 10,
                      }}
                    >
                      <div style={{ fontWeight: 700, fontSize: 13 }}>
                        3. Token 与账单降本优化（思考强度 / 轻量分流 / KV 缓存）
                      </div>
                      <Badge tone="green">推荐开启 · 综合省 70%~80%</Badge>
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">写稿/审计默认思考强度（reasoning_effort）</label>
                          <select
                            className="input mono"
                            value={llmReasoningEffort}
                            onChange={(e) => setLlmReasoningEffort(e.target.value as ReasoningEffort)}
                          >
                            <option value="none">none（默认 · 关闭思考，极省 Token 且极速；MiniMax 自动降为 low）</option>
                            <option value="low">low（轻量思考 · 兼顾推理与速度）</option>
                            <option value="medium">medium（均衡）</option>
                            <option value="high">high（深度思考 · 输出 Token 消耗高）</option>
                            <option value="auto">auto（跟随厂商默认）</option>
                          </select>
                        </div>
                        <div>
                          <label className="field-label">视觉代码思考强度（Stage 4 visual_coder）</label>
                          <select
                            className="input mono"
                            value={llmVisualReasoningEffort}
                            onChange={(e) => setLlmVisualReasoningEffort(e.target.value as ReasoningEffort)}
                          >
                            <option value="none">none（默认 · 关闭思考，省 70%~80% 输出，零思考截断）</option>
                            <option value="low">low（轻量思考 · 复杂动效更稳但思考 Token 更高）</option>
                            <option value="medium">medium（均衡）</option>
                            <option value="high">high（深度思考 · 消耗大）</option>
                            <option value="auto">auto（跟随厂商默认）</option>
                          </select>
                        </div>
                      </div>

                      <ContextWindowSlider
                        label="模型上下文窗口（context_window，开放 32K ~ 1M）"
                        value={llmContextWindow}
                        onChange={setLlmContextWindow}
                      />

                      <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontSize: 12.5 }}>
                        <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
                          <input
                            type="checkbox"
                            checked={unifiedScriptAudit}
                            onChange={(e) => setUnifiedScriptAudit(e.target.checked)}
                          />
                          <span>Stage 2 合并技术/教学联合审计（1 次调用替代并行双审，省 50% 审核 Token）</span>
                        </label>
                        <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
                          <input
                            type="checkbox"
                            checked={enableDeterministicCardTemplates}
                            onChange={(e) => setEnableDeterministicCardTemplates(e.target.checked)}
                          />
                          <span>Stage 4 封面页/总结页启用确定性白板模板（title_card / summary_card 零 Token 渲染）</span>
                        </label>
                        <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
                          <input
                            type="checkbox"
                            checked={stage4CacheWarmup}
                            onChange={(e) => setStage4CacheWarmup(e.target.checked)}
                          />
                          <span>Stage 4 同类资产首镜预热 KV 缓存（避免冷启动并发全 Miss，提升缓存命中率）</span>
                        </label>
                      </div>
                    </div>
                  </div>
                </div>
              </Card>
            </div>
          </div>
        )}
      </main>
      <Modal
        open={presetModalOpen}
        onClose={() => {
          if (!presetSaving) setPresetModalOpen(false);
        }}
        maxWidth={740}
        title={editingPresetId ? '编辑 LLM 预设配置' : '新增 LLM 预设配置'}
        subtitle="预设保存在本地 configs/llm_presets.local.json（已加入 .gitignore，不会提交至代码库）"
        footer={
          <>
            <Button variant="ghost" disabled={presetSaving} onClick={() => setPresetModalOpen(false)}>
              取消
            </Button>
            <Button
              variant="secondary"
              loading={presetSaving}
              icon={<Save size={14} />}
              onClick={() => void handleSavePreset(false)}
            >
              {editingPresetId ? '保存修改' : '仅保存预设'}
            </Button>
            <Button
              variant="primary"
              loading={presetSaving}
              icon={<Zap size={14} />}
              onClick={() => void handleSavePreset(true)}
            >
              保存并一键应用
            </Button>
          </>
        }
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {/* Vendor quick-fill strip */}
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
            <span className="card-sub">常用厂商快填：</span>
            {LLM_VENDOR_TEMPLATES.map((tpl) => (
              <Button
                key={tpl.label}
                size="sm"
                variant="ghost"
                onClick={() => applyVendorTemplateToModal(tpl)}
              >
                {tpl.label}
              </Button>
            ))}
          </div>

          <div className="grid-2" style={{ gap: 10 }}>
            <div>
              <label className="field-label">预设名称 *</label>
              <input
                className="input"
                placeholder="例如：DeepSeek 主力 / OpenRouter Claude / 百炼 Qwen"
                value={presetName}
                onChange={(e) => setPresetName(e.target.value)}
              />
            </div>
            <div>
              <label className="field-label">备注说明（可选）</label>
              <input
                className="input"
                placeholder="例如：夜间批量跑课 / 精修高画质"
                value={presetDesc}
                onChange={(e) => setPresetDesc(e.target.value)}
              />
            </div>
          </div>

          {/* Primary endpoint block */}
          <div className="para-card" style={{ marginBottom: 0 }}>
            <div style={{ fontWeight: 700, fontSize: 13, marginBottom: 10 }}>
              1. 主接口（纯文字写稿 & 辅助任务模型）
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <div>
                <label className="field-label">主接口 API Base URL *</label>
                <input
                  className="input mono"
                  placeholder="https://api.deepseek.com"
                  value={presetBaseUrl}
                  onChange={(e) => setPresetBaseUrl(e.target.value)}
                />
              </div>
              <div className="grid-2" style={{ gap: 10 }}>
                <div>
                  <label className="field-label">纯文字写稿模型 ID *</label>
                  <input
                    className="input mono"
                    placeholder="deepseek-v4-pro"
                    value={presetDefaultModel}
                    onChange={(e) => setPresetDefaultModel(e.target.value)}
                  />
                </div>
                <div>
                  <label className="field-label">其他辅助任务模型 ID（可选）</label>
                  <input
                    className="input mono"
                    placeholder="留空则回退同写稿模型"
                    value={presetAuxModel}
                    onChange={(e) => setPresetAuxModel(e.target.value)}
                  />
                </div>
              </div>
              <div>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                  <label className="field-label">主接口 API Key（一键切换时自动同步至 .env）</label>
                  {presetExistingApiKeyMasked && !presetClearApiKey && (
                    <button
                      type="button"
                      style={{
                        border: 'none',
                        background: 'none',
                        color: '#DC2626',
                        fontSize: 11,
                        cursor: 'pointer',
                        padding: 0,
                      }}
                      onClick={() => {
                        setPresetClearApiKey(true);
                        setPresetApiKeyInput('');
                        setPresetInheritApiKey(false);
                      }}
                    >
                      清除已存主 Key
                    </button>
                  )}
                </div>
                <div style={{ display: 'flex', gap: 6 }}>
                  <input
                    type={presetShowApiKey ? 'text' : 'password'}
                    className="input mono"
                    autoComplete="off"
                    disabled={presetClearApiKey}
                    placeholder={
                      presetClearApiKey
                        ? '已标记清除，保存后移除此预设的独立主 Key'
                        : presetExistingApiKeyMasked
                          ? `已保存 ${presetExistingApiKeyMasked}（留空保持不变，填写则覆盖）`
                          : presetInheritApiKey && data?.llm_secrets?.primary_key_configured
                            ? `将自动继承当前生效主 Key (${data.llm_secrets.primary_key_masked})，填写新值则覆盖`
                            : '输入该预设对应的 sk-... API Key（可留空，应用时沿用当前主 Key）'
                    }
                    value={presetApiKeyInput}
                    onChange={(e) => {
                      setPresetApiKeyInput(e.target.value);
                      if (e.target.value.trim()) {
                        setPresetInheritApiKey(false);
                      }
                    }}
                  />
                  <Button
                    size="sm"
                    variant="ghost"
                    title={presetShowApiKey ? '隐藏密钥' : '显示密钥'}
                    onClick={() => setPresetShowApiKey((v) => !v)}
                  >
                    {presetShowApiKey ? <EyeOff size={14} /> : <Eye size={14} />}
                  </Button>
                </div>
                {!editingPresetId && data?.llm_secrets?.primary_key_configured && !presetApiKeyInput.trim() && (
                  <label style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 6, fontSize: 12, cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={presetInheritApiKey}
                      onChange={(e) => setPresetInheritApiKey(e.target.checked)}
                    />
                    <span>
                      自动捕获当前正在使用的主 Key（<span className="mono">{data.llm_secrets.primary_key_masked}</span>）存入此预设
                    </span>
                  </label>
                )}
              </div>
            </div>
          </div>

          {/* Visual endpoint block */}
          <div className="para-card" style={{ marginBottom: 0 }}>
            <div style={{ fontWeight: 700, fontSize: 13, marginBottom: 10 }}>
              2. 视觉代码模型（Stage 4 visual_coder，可选独立接口与 Key）
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <div className="grid-2" style={{ gap: 10 }}>
                <div>
                  <label className="field-label">视觉独立 Base URL（留空复用主接口）</label>
                  <input
                    className="input mono"
                    placeholder="留空则复用上方主接口"
                    value={presetVisualBaseUrl}
                    onChange={(e) => setPresetVisualBaseUrl(e.target.value)}
                  />
                </div>
                <div>
                  <label className="field-label">视觉代码模型 ID（留空同写稿模型）</label>
                  <input
                    className="input mono"
                    placeholder="deepseek-flash / claude-sonnet-4 等"
                    value={presetVisualModel}
                    onChange={(e) => setPresetVisualModel(e.target.value)}
                  />
                </div>
              </div>
              <div>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
                  <label className="field-label">视觉独立 API Key（留空则复用主接口 Key）</label>
                  {presetExistingVisualApiKeyMasked && !presetClearVisualApiKey && (
                    <button
                      type="button"
                      style={{
                        border: 'none',
                        background: 'none',
                        color: '#DC2626',
                        fontSize: 11,
                        cursor: 'pointer',
                        padding: 0,
                      }}
                      onClick={() => {
                        setPresetClearVisualApiKey(true);
                        setPresetVisualApiKeyInput('');
                        setPresetInheritVisualApiKey(false);
                      }}
                    >
                      清除已存视觉独立 Key
                    </button>
                  )}
                </div>
                <div style={{ display: 'flex', gap: 6 }}>
                  <input
                    type={presetShowVisualApiKey ? 'text' : 'password'}
                    className="input mono"
                    autoComplete="off"
                    disabled={presetClearVisualApiKey}
                    placeholder={
                      presetClearVisualApiKey
                        ? '已标记清除，应用此预设时将复用主 Key'
                        : presetExistingVisualApiKeyMasked
                          ? `已保存 ${presetExistingVisualApiKeyMasked}（留空保持不变）`
                          : presetInheritVisualApiKey && data?.llm_secrets?.visual_key_configured
                            ? `将自动继承当前视觉独立 Key (${data.llm_secrets.visual_key_masked})`
                            : '留空则自动复用主接口 Key'
                    }
                    value={presetVisualApiKeyInput}
                    onChange={(e) => {
                      setPresetVisualApiKeyInput(e.target.value);
                      if (e.target.value.trim()) {
                        setPresetInheritVisualApiKey(false);
                      }
                    }}
                  />
                  <Button
                    size="sm"
                    variant="ghost"
                    title={presetShowVisualApiKey ? '隐藏密钥' : '显示密钥'}
                    onClick={() => setPresetShowVisualApiKey((v) => !v)}
                  >
                    {presetShowVisualApiKey ? <EyeOff size={14} /> : <Eye size={14} />}
                  </Button>
                </div>
                {!editingPresetId && data?.llm_secrets?.visual_key_configured && !presetVisualApiKeyInput.trim() && (
                  <label style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 6, fontSize: 12, cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={presetInheritVisualApiKey}
                      onChange={(e) => setPresetInheritVisualApiKey(e.target.checked)}
                    />
                    <span>
                      自动捕获当前生效的视觉独立 Key（<span className="mono">{data.llm_secrets.visual_key_masked}</span>）存入此预设
                    </span>
                  </label>
                )}
              </div>

              <label
                style={{
                  display: 'flex',
                  alignItems: 'flex-start',
                  gap: 8,
                  padding: '8px 10px',
                  borderRadius: 8,
                  border: presetEnableVisionQa ? '1px solid #93C5FD' : '1px solid #E2E8F0',
                  background: presetEnableVisionQa ? '#EFF6FF' : '#F8FAFC',
                  cursor: 'pointer',
                  fontSize: 12,
                }}
              >
                <input
                  type="checkbox"
                  style={{ marginTop: 2 }}
                  checked={presetEnableVisionQa}
                  onChange={(e) => setPresetEnableVisionQa(e.target.checked)}
                />
                <span>
                  <strong>启用 LLM 视觉检查（Vision QA，复用本预设视觉模型）</strong>
                  <div className="card-sub">
                    当前视觉模型支持多模态图片时可勾选；若不支持或异常会自动熔断回退，不中断出片
                  </div>
                </span>
              </label>
            </div>
          </div>

          {/* Reasoning & max tokens */}
          <div className="grid-2" style={{ gap: 10 }}>
            <div>
              <label className="field-label">写稿/审计思考强度</label>
              <select
                className="input mono"
                value={presetReasoningEffort}
                onChange={(e) => setPresetReasoningEffort(e.target.value as ReasoningEffort)}
              >
                <option value="none">none（关闭思考，极省 Token）</option>
                <option value="low">low（轻量思考）</option>
                <option value="medium">medium（均衡）</option>
                <option value="high">high（深度思考）</option>
                <option value="auto">auto（跟随厂商默认）</option>
              </select>
            </div>
            <div>
              <label className="field-label">视觉代码思考强度</label>
              <select
                className="input mono"
                value={presetVisualReasoningEffort}
                onChange={(e) => setPresetVisualReasoningEffort(e.target.value as ReasoningEffort)}
              >
                <option value="none">none（关闭思考，极速省费）</option>
                <option value="low">low（轻量思考）</option>
                <option value="medium">medium（均衡）</option>
                <option value="high">high（深度思考）</option>
                <option value="auto">auto（跟随厂商默认）</option>
              </select>
            </div>
          </div>

          <ContextWindowSlider
            compact
            label="模型上下文窗口（context_window，32K ~ 1M）"
            value={presetContextWindow}
            onChange={setPresetContextWindow}
          />
        </div>
      </Modal>
    </>
  );
}
