import { useMemo, useState } from 'react';
import { BookOpen, Clock, FileText, GitBranch, Lightbulb, Search } from 'lucide-react';
import type { KnowledgePoint } from '../types';
import { Badge } from './Badge';
import { Button } from './Button';
import { Modal } from './Modal';

function importanceTone(imp?: string): 'blue' | 'amber' | 'gray' {
  if (imp === 'core') return 'blue';
  if (imp === 'important') return 'amber';
  return 'gray';
}

function importanceLabel(imp?: string): string {
  if (imp === 'core') return '核心 Core';
  if (imp === 'important') return '重要 Important';
  if (imp === 'extended' || imp === 'supplementary') return '拓展 Supplementary';
  return imp || '知识点';
}

function difficultyLabel(diff?: string): string {
  if (diff === 'easy') return '难度：基础';
  if (diff === 'medium') return '难度：中等';
  if (diff === 'hard') return '难度：进阶';
  return diff ? `难度：${diff}` : '';
}

export interface KnowledgePointModalProps {
  kp: KnowledgePoint | null;
  kpMap?: Record<string, KnowledgePoint>;
  onClose: () => void;
  onSelectKp?: (kp: KnowledgePoint) => void;
}

export function KnowledgePointModal({
  kp,
  kpMap = {},
  onClose,
  onSelectKp,
}: KnowledgePointModalProps) {
  if (!kp) return null;

  const src = kp.source;
  const req = kp.teaching_requirements;
  const prereqs = kp.prerequisites || [];

  return (
    <Modal
      open={Boolean(kp)}
      onClose={onClose}
      title={
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <Badge tone={importanceTone(kp.importance)}>{kp.knowledge_id}</Badge>
          <span>{kp.name}</span>
        </div>
      }
      subtitle={
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 4, flexWrap: 'wrap' }}>
          <Badge tone={importanceTone(kp.importance)}>{importanceLabel(kp.importance)}</Badge>
          {kp.difficulty && <Badge tone="gray">{difficultyLabel(kp.difficulty)}</Badge>}
          {kp.knowledge_type && <Badge tone="gray">类型：{kp.knowledge_type}</Badge>}
          {kp.chapter_id && <Badge tone="gray">章节：{kp.chapter_id}</Badge>}
          {req?.recommended_duration && (
            <Badge tone="green">
              <Clock size={11} /> 建议讲 {req.recommended_duration} 分钟
            </Badge>
          )}
        </div>
      }
      maxWidth={780}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        {/* Description */}
        <div>
          <div className="field-label" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <BookOpen size={13} color="#2563EB" /> 知识点核心阐述
          </div>
          <div
            className="para-card"
            style={{ marginBottom: 0, lineHeight: 1.7, color: 'var(--text-primary)' }}
          >
            {kp.description || '暂无详细阐述'}
          </div>
        </div>

        {/* Source & Original Textbook Evidence */}
        {src && (src.source_section || src.evidence || (src.pdf_pages && src.pdf_pages.length > 0)) && (
          <div>
            <div className="field-label" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <FileText size={13} color="#059669" /> 原文溯源与依据
            </div>
            <div className="para-card" style={{ marginBottom: 0 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, marginBottom: src.evidence ? 8 : 0, fontSize: 12 }}>
                {src.source_section && (
                  <span>
                    <strong>章节定位：</strong>
                    {src.source_section}
                  </span>
                )}
                {src.pdf_pages && src.pdf_pages.length > 0 && (
                  <span className="mono">
                    <strong>PDF 页码：</strong>P{src.pdf_pages.join(', P')}
                  </span>
                )}
              </div>
              {src.evidence && (
                <blockquote
                  style={{
                    borderLeft: '3px solid #93C5FD',
                    paddingLeft: 12,
                    color: 'var(--text-secondary)',
                    fontSize: 13,
                    lineHeight: 1.65,
                    whiteSpace: 'pre-wrap',
                  }}
                >
                  {src.evidence}
                </blockquote>
              )}
            </div>
          </div>
        )}

        {/* Teaching Requirements */}
        {req &&
          ((req.must_explain && req.must_explain.length > 0) ||
            (req.visualization && req.visualization.length > 0) ||
            (req.examples && req.examples.length > 0)) && (
            <div>
              <div className="field-label" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <Lightbulb size={13} color="#D97706" /> 教学讲解与白板要求
              </div>
              <div className="para-card" style={{ marginBottom: 0, display: 'flex', flexDirection: 'column', gap: 10 }}>
                {req.must_explain && req.must_explain.length > 0 && (
                  <div>
                    <div style={{ fontSize: 12, fontWeight: 700, marginBottom: 4 }}>必须讲透要点</div>
                    <ul style={{ paddingLeft: 18, fontSize: 13, color: 'var(--text-secondary)' }}>
                      {req.must_explain.map((item, i) => (
                        <li key={i} style={{ marginBottom: 3 }}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {req.visualization && req.visualization.length > 0 && (
                  <div>
                    <div style={{ fontSize: 12, fontWeight: 700, marginBottom: 4 }}>白板图示建议</div>
                    <ul style={{ paddingLeft: 18, fontSize: 13, color: 'var(--text-secondary)' }}>
                      {req.visualization.map((item, i) => (
                        <li key={i} style={{ marginBottom: 3 }}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {req.examples && req.examples.length > 0 && (
                  <div>
                    <div style={{ fontSize: 12, fontWeight: 700, marginBottom: 4 }}>推荐教学案例</div>
                    <ul style={{ paddingLeft: 18, fontSize: 13, color: 'var(--text-secondary)' }}>
                      {req.examples.map((item, i) => (
                        <li key={i} style={{ marginBottom: 3 }}>
                          {item}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            </div>
          )}

        {/* Prerequisites */}
        {prereqs.length > 0 && (
          <div>
            <div className="field-label" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <GitBranch size={13} color="#64748B" /> 前置依赖知识点（点击跳转查看）
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {prereqs.map((pid) => {
                const target = kpMap[pid];
                return target && onSelectKp ? (
                  <button
                    key={pid}
                    type="button"
                    className="kp-pill"
                    onClick={() => onSelectKp(target)}
                  >
                    {pid} · {target.name}
                  </button>
                ) : (
                  <Badge key={pid} tone="gray">
                    {pid}
                  </Badge>
                );
              })}
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}

export interface KnowledgeListModalProps {
  open: boolean;
  title: string;
  subtitle?: string;
  points: KnowledgePoint[];
  loading?: boolean;
  onClose: () => void;
  onSelectKp: (kp: KnowledgePoint) => void;
}

export function KnowledgeListModal({
  open,
  title,
  subtitle,
  points,
  loading = false,
  onClose,
  onSelectKp,
}: KnowledgeListModalProps) {
  const [query, setQuery] = useState('');
  const [impFilter, setImpFilter] = useState<'all' | 'core' | 'important' | 'extended'>('all');

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return points.filter((kp) => {
      if (impFilter !== 'all') {
        if (impFilter === 'extended') {
          if (kp.importance !== 'extended' && kp.importance !== 'supplementary') return false;
        } else if (kp.importance !== impFilter) {
          return false;
        }
      }
      if (!q) return true;
      return (
        kp.knowledge_id.toLowerCase().includes(q) ||
        kp.name.toLowerCase().includes(q) ||
        (kp.description || '').toLowerCase().includes(q)
      );
    });
  }, [points, query, impFilter]);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={title}
      subtitle={subtitle || `共 ${points.length} 个知识点，点击任意一条查看完整原文溯源与教学要求`}
      maxWidth={860}
      footer={<Button onClick={onClose}>关闭</Button>}
    >
      {loading ? (
        <div className="card-sub">正在加载知识点列表…</div>
      ) : (
        <div>
          <div style={{ display: 'flex', gap: 10, marginBottom: 14, flexWrap: 'wrap', alignItems: 'center' }}>
            <div style={{ position: 'relative', flex: 1, minWidth: 220 }}>
              <Search
                size={14}
                color="#94A3B8"
                style={{ position: 'absolute', left: 10, top: '50%', transform: 'translateY(-50%)' }}
              />
              <input
                className="input"
                style={{ paddingLeft: 32 }}
                placeholder="搜索知识点编号、名称或描述…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            <div style={{ display: 'flex', gap: 6 }}>
              {(['all', 'core', 'important', 'extended'] as const).map((k) => (
                <Button
                  key={k}
                  size="sm"
                  variant={impFilter === k ? 'primary' : 'secondary'}
                  onClick={() => setImpFilter(k)}
                >
                  {k === 'all' ? '全部' : k === 'core' ? '核心' : k === 'important' ? '重要' : '拓展'}
                </Button>
              ))}
            </div>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: '56vh', overflowY: 'auto' }}>
            {filtered.length === 0 ? (
              <div className="card-sub" style={{ padding: 20, textAlign: 'center' }}>
                没有匹配的知识点
              </div>
            ) : (
              filtered.map((kp) => (
                <button
                  key={kp.knowledge_id}
                  type="button"
                  className="lesson-row-card"
                  style={{ marginBottom: 0, textAlign: 'left', width: '100%' }}
                  onClick={() => onSelectKp(kp)}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 4 }}>
                    <Badge tone={importanceTone(kp.importance)}>{kp.knowledge_id}</Badge>
                    <strong style={{ flex: 1 }}>{kp.name}</strong>
                    {kp.source?.pdf_pages && kp.source.pdf_pages.length > 0 && (
                      <span className="mono card-sub">P{kp.source.pdf_pages[0]}</span>
                    )}
                    <Badge tone={importanceTone(kp.importance)}>
                      {importanceLabel(kp.importance)}
                    </Badge>
                  </div>
                  {kp.description && (
                    <div
                      className="card-sub"
                      style={{
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        display: '-webkit-box',
                        WebkitLineClamp: 2,
                        WebkitBoxOrient: 'vertical',
                      }}
                    >
                      {kp.description}
                    </div>
                  )}
                </button>
              ))
            )}
          </div>
        </div>
      )}
    </Modal>
  );
}
