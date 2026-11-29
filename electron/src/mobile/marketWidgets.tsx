/** 市场阶段页的视觉元件：综合分刻度条 + 广度压力分半圆仪表。 */

import React from 'react';

/** −12 ~ +12 的分刻度条（负=绿、正=红，A 股口径）；用于深色“综合状态”头图。 */
export const ScoreMeter: React.FC<{ score: number | null; min?: number; max?: number }> = ({
  score,
  min = -12,
  max = 12,
}) => {
  const span = max - min || 1;
  const pct =
    score == null || !Number.isFinite(score)
      ? null
      : ((Math.max(min, Math.min(max, score)) - min) / span) * 100;
  return (
    <div>
      <div className="relative h-2 rounded-full bg-white/10">
        <div
          className="absolute inset-0 rounded-full opacity-70"
          style={{
            background:
              'linear-gradient(90deg, rgba(16,185,129,0.55) 0%, rgba(148,163,184,0.15) 50%, rgba(225,29,72,0.55) 100%)',
          }}
        />
        <div className="absolute left-1/2 top-0 h-full w-px bg-white/25" aria-hidden />
        {pct != null ? (
          <div
            className="absolute top-1/2 h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-slate-900 shadow-[0_0_0_3px_rgba(255,255,255,0.2)]"
            style={{ left: `${Math.max(1.5, Math.min(98.5, pct))}%` }}
          />
        ) : null}
      </div>
      <div className="mt-1 flex justify-between text-[8.5px] font-semibold tracking-wide text-white/35">
        <span>{min}</span>
        <span>0</span>
        <span>+{max}</span>
      </div>
    </div>
  );
};

const polar = (cx: number, cy: number, r: number, deg: number): [number, number] => [
  cx + r * Math.cos((deg * Math.PI) / 180),
  cy + r * Math.sin((deg * Math.PI) / 180),
];

const arcPath = (cx: number, cy: number, r: number, a0: number, a1: number): string => {
  const [x0, y0] = polar(cx, cy, r, a0);
  const [x1, y1] = polar(cx, cy, r, a1);
  const large = Math.abs(a1 - a0) > 180 ? 1 : 0;
  return `M ${x0.toFixed(2)} ${y0.toFixed(2)} A ${r} ${r} 0 ${large} 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`;
};

/** 广度压力分半圆仪表：0=过热（左）→ 100=极压（右），指针按分数落位。 */
export const StressGauge: React.FC<{ score: number | null; zoneLabel?: string }> = ({
  score,
  zoneLabel,
}) => {
  const W = 260;
  const H = 138;
  const CX = W / 2;
  const CY = 118;
  const R = 92;
  const v = score == null || !Number.isFinite(score) ? null : Math.max(0, Math.min(100, score));
  const a1 = 180 + ((v ?? 0) / 100) * 180;
  const [px, py] = v == null ? [0, 0] : polar(CX, CY, R, a1);
  return (
    <svg width="100%" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="广度压力分仪表">
      <defs>
        <linearGradient id="stressGrad" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stopColor="#fb7185" />
          <stop offset="45%" stopColor="#cbd5e1" />
          <stop offset="100%" stopColor="#34d399" />
        </linearGradient>
      </defs>
      {/* 轨道 */}
      <path d={arcPath(CX, CY, R, 180, 360)} fill="none" stroke="#eef2f7" strokeWidth="14" strokeLinecap="round" />
      {v != null ? (
        <path
          d={arcPath(CX, CY, R, 180, Math.max(180.6, a1))}
          fill="none"
          stroke="url(#stressGrad)"
          strokeWidth="14"
          strokeLinecap="round"
        />
      ) : null}
      {/* 刻度 20/40/60/80（0/100 由两端「过热/极压」承担，避免与指针重叠） */}
      {[20, 40, 60, 80].map((t) => {
        const a = 180 + (t / 100) * 180;
        const [x1, y1] = polar(CX, CY, R - 9, a);
        const [x2, y2] = polar(CX, CY, R - 15, a);
        const [lx, ly] = polar(CX, CY, R - 27, a);
        return (
          <g key={t}>
            <line x1={x1} y1={y1} x2={x2} y2={y2} stroke="#cbd5e1" strokeWidth="1" />
            <text x={lx} y={ly + 3} textAnchor="middle" fontSize="8" fill="#94a3b8">
              {t}
            </text>
          </g>
        );
      })}
      {v != null ? (
        <>
          {/* 指针只画外侧一段，避免穿过中间的大数字 */}
          <line
            x1={polar(CX, CY, 34, a1)[0]}
            y1={polar(CX, CY, 34, a1)[1]}
            x2={px}
            y2={py}
            stroke="#0f172a"
            strokeWidth="2"
            strokeLinecap="round"
            opacity="0.65"
          />
          <circle cx={px} cy={py} r="5" fill="#0f172a" stroke="#fff" strokeWidth="2" />
        </>
      ) : null}
      <text x={CX} y={CY - 32} textAnchor="middle" fontSize="32" fontWeight="900" fill="#0f172a">
        {v == null ? '—' : v.toFixed(1)}
      </text>
      <text x={CX} y={CY - 15} textAnchor="middle" fontSize="9.5" fill="#94a3b8">
        /100 · {zoneLabel || '压力分'}
      </text>
      <text x={CX - R + 4} y={CY + 18} textAnchor="middle" fontSize="8.5" fill="#fb7185">
        过热
      </text>
      <text x={CX + R - 4} y={CY + 18} textAnchor="middle" fontSize="8.5" fill="#10b981">
        极压
      </text>
    </svg>
  );
};

/** 0~100 的横向小分条（主力买入 / 派发 / 散户）。 */
export const MiniScore: React.FC<{ value: number | null; color: string; label: string; hint?: string }> = ({
  value,
  color,
  label,
  hint,
}) => (
  <div className="min-w-0">
    <div className="flex items-baseline justify-between gap-2">
      <span className="truncate text-[9.5px] text-slate-500">{label}</span>
      <span className="m-num text-[12px] font-black text-slate-800">
        {value == null ? '—' : Math.round(value)}
        <span className="text-[8px] font-normal text-slate-400">/100</span>
      </span>
    </div>
    <div className="mt-0.5 h-1.5 rounded-full bg-slate-100">
      {value != null ? (
        <div
          className="h-full rounded-full"
          style={{ width: `${Math.max(2, Math.min(100, value))}%`, background: color }}
        />
      ) : null}
    </div>
    {hint ? <div className="mt-0.5 truncate text-[8.5px] text-slate-400">{hint}</div> : null}
  </div>
);
