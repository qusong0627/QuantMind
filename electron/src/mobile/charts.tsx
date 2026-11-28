/** 移动端轻量图表：用内联 SVG 画迷你走势，不引 echarts（首屏更轻、无 resize 抖动）。
 *  复杂图表（行业分布、直方图）后续再按需接 echarts。 */

import React, { useId } from 'react';

export const Sparkline: React.FC<{
  values: number[];
  width?: number;
  height?: number;
  /** 涨红跌绿：按首尾比色；false 时用固定强调色 */
  byDirection?: boolean;
  strokeWidth?: number;
  fill?: boolean;
}> = ({ values, width = 120, height = 36, byDirection = true, strokeWidth = 1.6, fill = true }) => {
  const gid = useId().replace(/[:]/g, '');
  const pts = values.filter((v) => Number.isFinite(v));
  if (pts.length < 2) {
    return <div style={{ width, height }} aria-hidden className="rounded bg-slate-50" />;
  }
  const min = Math.min(...pts);
  const max = Math.max(...pts);
  const span = max - min || 1;
  const stepX = width / (pts.length - 1);
  const points = pts.map((v, i) => [i * stepX, height - ((v - min) / span) * (height - 4) - 2]);
  const d = points.map(([x, y], i) => `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`).join(' ');
  const area = `${d} L${width},${height} L0,${height} Z`;
  const up = pts[pts.length - 1] >= pts[0];
  const color = byDirection ? (up ? 'var(--m-up)' : 'var(--m-down)') : 'var(--m-accent)';

  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-hidden>
      {fill ? (
        <>
          <defs>
            <linearGradient id={`sp-${gid}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={color} stopOpacity="0.18" />
              <stop offset="100%" stopColor={color} stopOpacity="0" />
            </linearGradient>
          </defs>
          <path d={area} fill={`url(#sp-${gid})`} />
        </>
      ) : null}
      <path d={d} fill="none" stroke={color} strokeWidth={strokeWidth} strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
};

export const MiniBar: React.FC<{ value: number; max: number; tone?: 'ok' | 'warn' | 'bad' | 'accent' }> = ({
  value,
  max,
  tone = 'accent',
}) => {
  const pct = max > 0 ? Math.min(100, Math.max(0, (value / max) * 100)) : 0;
  const color =
    tone === 'ok' ? 'var(--m-ok)' : tone === 'warn' ? 'var(--m-warn)' : tone === 'bad' ? 'var(--m-bad)' : 'var(--m-accent)';
  return (
    <div className="h-1 w-full overflow-hidden rounded-full bg-slate-100" aria-hidden>
      <div className="h-full rounded-full transition-[width] duration-300" style={{ width: `${pct}%`, background: color }} />
    </div>
  );
};
