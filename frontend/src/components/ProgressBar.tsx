export function ProgressBar({
  percent,
  tone = 'blue',
}: {
  percent: number;
  tone?: 'blue' | 'green' | 'amber';
}) {
  const clamped = Math.max(0, Math.min(100, Math.round(percent)));
  const toneClass = tone === 'blue' ? '' : tone;
  return (
    <div className="progress-track">
      <div className={`progress-fill ${toneClass}`.trim()} style={{ width: `${clamped}%` }} />
    </div>
  );
}
