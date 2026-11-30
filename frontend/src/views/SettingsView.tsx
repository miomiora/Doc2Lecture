import { useEffect, useState } from 'react';
import {
  Activity,
  Download,
  Eye,
  EyeOff,
  KeyRound,
  Plus,
  Save,
  ShieldCheck,
  Trash2,
  Volume2,
} from 'lucide-react';
import { apiRequest } from '../api/client';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  SegmentedControl,
  Topbar,
  useToast,
} from '../components';
import type { EnvHealth, JobRecord, SettingsResponse, StoryboardMode } from '../types';

export interface SettingsViewProps {
  env: EnvHealth | null;
  onRefreshEnv: (pingLlm?: boolean) => Promise<EnvHealth | null>;
  onTrackJob: (job: JobRecord, onDone?: () => void) => void;
}

export function SettingsView({ env, onRefreshEnv, onTrackJob }: SettingsViewProps) {
  const { toast } = useToast();
  const [data, setData] = useState<SettingsResponse | null>(null);
  const [saving, setSaving] = useState(false);
  const [pinging, setPinging] = useState(false);

  const [themeId, setThemeId] = useState('STYLE-LECTURE-LIGHT-01');
  const [subtitleMode, setSubtitleMode] = useState<'burn' | 'soft'>('burn');
  const [maxSubChars, setMaxSubChars] = useState(24);
  const [voiceId, setVoiceId] = useState('teacher_01');
  const [gapMs, setGapMs] = useState(480);
  const [storyboardMode, setStoryboardMode] = useState<StoryboardMode>('fast');
  const [maxSceneSec, setMaxSceneSec] = useState(36);
  const [assetConcurrency, setAssetConcurrency] = useState(6);
  const [enableVisionQa, setEnableVisionQa] = useState(false);

  // Dual LLM config: Writing/Planning model vs Visual/Video Code model (independent Base URL + API Key)
  const [llmBaseUrl, setLlmBaseUrl] = useState('');
  const [llmDefaultModel, setLlmDefaultModel] = useState('');
  const [llmApiKeyInput, setLlmApiKeyInput] = useState('');
  const [showPrimaryKey, setShowPrimaryKey] = useState(false);

  const [llmVisualBaseUrl, setLlmVisualBaseUrl] = useState('');
  const [llmVisualModel, setLlmVisualModel] = useState('');
  const [llmVisualApiKeyInput, setLlmVisualApiKeyInput] = useState('');
  const [showVisualKey, setShowVisualKey] = useState(false);
  const [clearVisualKey, setClearVisualKey] = useState(false);

  const [terms, setTerms] = useState<Record<string, string>>({});
  const [newTerm, setNewTerm] = useState('');
  const [newReplacement, setNewReplacement] = useState('');

  function applySettingsResponse(res: SettingsResponse) {
    setData(res);
    setThemeId(res.style_guide.style_id || 'STYLE-LECTURE-LIGHT-01');
    setSubtitleMode((res.config.video?.subtitle_mode as 'burn' | 'soft') || 'burn');
    setMaxSubChars(res.config.video?.max_subtitle_chars_per_line || 24);
    setVoiceId(res.config.tts?.voice_id || 'teacher_01');
    setGapMs(res.config.tts?.gap_ms || 480);
    setStoryboardMode(res.config.pipeline?.storyboard_mode || 'fast');
    setMaxSceneSec(res.config.pipeline?.max_scene_seconds_pro || 36);
    setAssetConcurrency(res.config.pipeline?.asset_concurrency || 6);
    setEnableVisionQa(Boolean(res.config.pipeline?.enable_vision_qa));
    setLlmBaseUrl(res.config.llm?.base_url || 'https://api.deepseek.com');
    setLlmDefaultModel(res.config.llm?.default_model || '');
    setLlmVisualBaseUrl(res.config.llm?.visual_base_url || '');
    setLlmVisualModel(res.config.llm?.role_models?.visual_coder || '');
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

  const hasUnsavedLlmChanges = Boolean(
    data &&
      (llmBaseUrl.trim() !== (data.config.llm?.base_url || '').trim() ||
        llmDefaultModel.trim() !== (data.config.llm?.default_model || '').trim() ||
        llmVisualBaseUrl.trim() !== (data.config.llm?.visual_base_url || '').trim() ||
        llmVisualModel.trim() !== (data.config.llm?.role_models?.visual_coder || '').trim() ||
        llmApiKeyInput.trim() !== '' ||
        llmVisualApiKeyInput.trim() !== '' ||
        clearVisualKey),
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
          enable_vision_qa: enableVisionQa,
          llm_base_url: llmBaseUrl,
          llm_default_model: llmDefaultModel,
          llm_api_key: llmApiKeyInput.trim() || undefined,
          llm_visual_base_url: llmVisualBaseUrl,
          llm_visual_model: llmVisualModel,
          llm_visual_api_key: clearVisualKey ? undefined : llmVisualApiKeyInput.trim() || undefined,
          clear_visual_api_key: clearVisualKey,
          pronunciation_terms: terms,
        }),
      });
      applySettingsResponse(updated);
      setLlmApiKeyInput('');
      setLlmVisualApiKeyInput('');
      setClearVisualKey(false);
      await onRefreshEnv(false);
      if (!options?.silent) {
        toast('画面、声音、术语读音与双模型接口/API Key 已同步保存至 .env 并立即生效！', 'success');
      }
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error');
      return false;
    } finally {
      setSaving(false);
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

  return (
    <>
      <Topbar
        title="画面与声音偏好"
        crumb="配置护眼浅色主题、开源字体、字幕、讲师音色、停顿节奏与大模型分工"
        actions={
          <Button variant="primary" loading={saving} icon={<Save size={15} />} onClick={() => void saveAll()}>
            保存全部配置
          </Button>
        }
      />

      <main className="content-scroll">
        {!data ? (
          <Card>正在加载配置…</Card>
        ) : (
          <div className="grid-2">
            {/* Left Column: Visual Comfort, Fonts, Subtitles & QA */}
            <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
              <Card>
                <CardHeader
                  title="画面舒适度与开源字体"
                  subtitle="专为个人长时间学习设计，无暗黑炫酷压迫感"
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
                  title="防穿模质检与分镜默认节奏"
                  subtitle="确保图形不重叠、文字不压字幕安全区"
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
                        配合 DOM 6项几何防穿模检查，自动拦截文字裁切、圆环穿透与留白失衡
                      </div>
                    </span>
                  </label>

                  <div>
                    <div className="field-label">新建项目默认分镜模式</div>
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

                  <div>
                    <div className="field-label">
                      Stage 4 并发资产生成数（asset_concurrency）：{assetConcurrency} 路
                    </div>
                    <input
                      type="range"
                      min={1}
                      max={10}
                      value={assetConcurrency}
                      style={{ width: '100%' }}
                      onChange={(e) => setAssetConcurrency(Number(e.target.value))}
                    />
                    <div className="card-sub" style={{ marginTop: 2 }}>
                      推荐 6 路：可大幅缩短 Stage 4 多镜头代码生成排队时间；显卡/API 限流时可调低。
                    </div>
                  </div>
                </div>
              </Card>

              {env?.missing_models && env.missing_models.length > 0 && (
                <Card style={{ borderColor: '#F59E0B', background: '#FFFBEB' }}>
                  <CardHeader
                    title="检测到本地 Qwen3 语音/对齐权重缺失"
                    subtitle={`缺失组件：${env.missing_models.join('、')}（首次部署新环境需下载约 5GB 模型权重）`}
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

            {/* Right Column: Voice, Pronunciation Dict & LLM */}
            <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
              <Card>
                <CardHeader
                  title="本地 Qwen3-TTS 讲师音色与语速节奏"
                  subtitle="零端口直调本地 GPU 模型，跑完自动释放显存"
                  right={<Volume2 size={16} color="#2563EB" />}
                />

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

              <Card>
                <CardHeader
                  title="专业术语读音词典（pronunciation_dict.json）"
                  subtitle="解决中英混排或缩写被 TTS 误读的问题"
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

              <Card>
                <CardHeader
                  title="大模型接口与独立 API Key 配置"
                  subtitle="支持「写稿与规划模型」和「视觉视频代码模型」分别使用不同厂商接口与 API Key（配置自动同步写入本地 .env 并立即生效）"
                  right={
                    <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                      <Button
                        size="sm"
                        variant={hasUnsavedLlmChanges ? 'primary' : 'secondary'}
                        loading={saving}
                        icon={<Save size={13} />}
                        onClick={() => void saveAll()}
                      >
                        {hasUnsavedLlmChanges ? '保存模型配置*' : '保存模型配置'}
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
                  {/* Model 1: Writing & Planning */}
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
                        1. 写稿与课程规划模型（Stage 1~3：大纲 / 讲稿 / 双审 / 分镜）
                      </div>
                      {data.llm_secrets?.primary_key_configured ? (
                        <Badge tone="green">
                          <KeyRound size={11} /> 已配置 {data.llm_secrets.primary_key_masked}
                        </Badge>
                      ) : (
                        <Badge tone="amber">未配置 Key</Badge>
                      )}
                    </div>

                    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                      <div className="grid-2" style={{ gap: 10 }}>
                        <div>
                          <label className="field-label">API Base URL</label>
                          <input
                            className="input mono"
                            placeholder="https://api.deepseek.com"
                            value={llmBaseUrl}
                            onChange={(e) => setLlmBaseUrl(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="field-label">写稿主力模型 ID</label>
                          <input
                            className="input mono"
                            placeholder="deepseek-v4-pro"
                            value={llmDefaultModel}
                            onChange={(e) => setLlmDefaultModel(e.target.value)}
                          />
                        </div>
                      </div>

                      <div>
                        <label className="field-label">
                          写稿模型 API Key（写入本地 <span className="mono">.env</span> 的{' '}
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
                        2. 视觉画面与动效代码模型（Stage 4：SVG / HTML 动效 / Remotion）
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
                    </div>
                  </div>
                </div>
              </Card>
            </div>
          </div>
        )}
      </main>
    </>
  );
}
