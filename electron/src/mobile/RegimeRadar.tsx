/** 市场阶段 · 当前状态雷达（六块评分）——桌面同款六边形：
 *  紫=当前、灰虚线=20 日前；点底部任意一块可看读数的口径。
 *  分数域固定 −2 ~ +2：中心=−2，外圈=+2，零分落在半径一半处，负分不会被吃掉。 */

import React, { useState } from 'react';
import type { RegimeBlockRow } from './api';

const W = 300;
const H = 236;
const CX = W / 2;
const CY = 112;
const R = 78;

const angleOf = (i: number, n: number): number => (-Math.PI / 2) + (i * 2 * Math.PI) / n;
const radiusOf = (score: number): number => ((Math.max(-2, Math.min(2, score)) + 2) / 4) * R;
const pointOf = (i: number, n: number, score: number): [number, number] => {
  const a = angleOf(i, n);
  const rr = radiusOf(score);
  return [CX + Math.cos(a) * rr, CY + Math.sin(a) * rr];
};

const polygon = (points: Array<[number, number]>): string =>
  points.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(' ');

const toneOf = (score: number): string => (score > 0 ? 'text-rose-600' : score < 0 ? 'text-emerald-600' : 'text-slate-500');

export const RegimeRadar: React.FC<{
  blocks: RegimeBlockRow[];
  prev: Record<string, number | null>;
}> = ({ blocks, prev }) => {
  const [selected, setSelected] = useState<string | null>(blocks[0]?.key ?? null);
  const n = blocks.length || 1;
  const current = blocks.map((b, i) => pointOf(i, n, b.score));
  const previous = blocks.map((b, i) => pointOf(i, n, prev[b.key] ?? b.score));
  const sel = blocks.find((b) => b.key === selected) ?? blocks[0] ?? null;
  const selPrev = sel ? prev[sel.key] : null;
  const delta = sel && selPrev != null ? sel.score - selPrev : null;

  return (
    <div>
      <svg width="100%" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="当前状态雷达（六块评分）">
        {/* 网格：0 / +1 / +2 三圈（−2 塌缩在圆心） */}
        {[0, 1, 2].map((lv) => (
          <polygon
            key={lv}
            points={polygon(blocks.map((_, i) => pointOf(i, n, lv)))}
            fill={lv === 0 ? 'rgba(148,163,184,0.06)' : 'none'}
            stroke="#e2e8f0"
            strokeWidth="1"
          />
        ))}
        {blocks.map((_, i) => {
          const [x, y] = pointOf(i, n, 2);
          return <line key={i} x1={CX} y1={CY} x2={x} y2={y} stroke="#eef2f7" strokeWidth="1" />;
        })}

        {/* 20 日前：灰虚线 */}
        <polygon
          points={polygon(previous)}
          fill="none"
          stroke="#94a3b8"
          strokeWidth="1.2"
          strokeDasharray="4 3"
          opacity="0.8"
        />
        {/* 当前：紫色 */}
        <polygon
          points={polygon(current)}
          fill="rgba(139,92,246,0.16)"
          stroke="#8b5cf6"
          strokeWidth="2"
          strokeLinejoin="round"
        />
        {current.map(([x, y], i) => (
          <circle key={i} cx={x} cy={y} r={blocks[i]?.key === sel?.key ? 4 : 2.6} fill="#8b5cf6" />
        ))}

        {/* 轴标签：分数 + 名称 */}
        {blocks.map((b, i) => {
          const a = angleOf(i, n);
          const lx = CX + Math.cos(a) * (R + 22);
          const ly = CY + Math.sin(a) * (R + 22);
          const anchor = Math.abs(Math.cos(a)) < 0.25 ? 'middle' : Math.cos(a) > 0 ? 'start' : 'end';
          return (
            <g key={b.key}>
              <text x={lx} y={ly - 2} textAnchor={anchor} fontSize="9.5" fill="#64748b" fontWeight="600">
                {b.label}
              </text>
              <text
                x={lx}
                y={ly + 10}
                textAnchor={anchor}
                fontSize="9"
                fontWeight="700"
                fill={b.score > 0 ? '#e11d48' : b.score < 0 ? '#059669' : '#94a3b8'}
              >
                {b.score > 0 ? `+${b.score}` : b.score}
              </text>
            </g>
          );
        })}
        {/* 图例 */}
        <g>
          <line x1={16} y1={H - 8} x2={30} y2={H - 8} stroke="#8b5cf6" strokeWidth="2" />
          <text x={34} y={H - 5} fontSize="8.5" fill="#64748b">
            当前
          </text>
          <line x1={64} y1={H - 8} x2={78} y2={H - 8} stroke="#94a3b8" strokeWidth="1.2" strokeDasharray="4 3" />
          <text x={82} y={H - 5} fontSize="8.5" fill="#64748b">
            20 日前
          </text>
        </g>
      </svg>

      {sel ? (
        <div className="mt-1 rounded-lg border border-purple-200 bg-purple-50/60 px-2.5 py-1.5">
          <div className="flex flex-wrap items-baseline gap-x-2 text-[10px]">
            <span className="font-bold text-purple-700">{sel.label}</span>
            <span className="text-slate-600">
              {sel.read}
              {sel.read ? '：' : ''}
              {sel.value}
              {sel.unit}
            </span>
            <span className="text-slate-400">
              20日前 {selPrev ?? '—'} → 当前 {sel.score}
              {delta != null ? `（${delta > 0 ? '+' : ''}${delta}）` : ''}
            </span>
          </div>
        </div>
      ) : null}

      <div className="mt-2 grid grid-cols-3 gap-1.5">
        {blocks.map((b) => {
          const active = b.key === sel?.key;
          return (
            <button
              key={b.key}
              type="button"
              onClick={() => setSelected(active ? null : b.key)}
              className={`rounded-lg border px-1 py-1.5 text-center transition ${
                active
                  ? 'border-purple-400 bg-purple-50 ring-1 ring-purple-300'
                  : b.score >= 0
                    ? 'border-rose-100 bg-rose-50'
                    : 'border-emerald-100 bg-emerald-50'
              }`}
            >
              <span className="block text-[9px] font-medium text-slate-500">{b.label}</span>
              <span className={`text-[12px] font-black ${toneOf(b.score)}`}>
                {b.score > 0 ? `+${b.score}` : b.score}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
};
