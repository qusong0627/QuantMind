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

/** Catmull-Rom → 三次贝塞尔：与桌面 echarts 的 smooth:true 观感一致 */
function smoothPath(points: Array<[number, number]>): string {
  if (!points.length) return '';
  if (points.length === 1) return `M${points[0][0]},${points[0][1]}`;
  let d = `M${points[0][0].toFixed(1)},${points[0][1].toFixed(1)}`;
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[i - 1] ?? points[i];
    const p1 = points[i];
    const p2 = points[i + 1];
    const p3 = points[i + 2] ?? p2;
    const c1x = p1[0] + (p2[0] - p0[0]) / 6;
    const c1y = p1[1] + (p2[1] - p0[1]) / 6;
    const c2x = p2[0] - (p3[0] - p1[0]) / 6;
    const c2y = p2[1] - (p3[1] - p1[1]) / 6;
    d += `C${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  return d;
}

/** 指数线配色（与桌面大盘分析同族：多指数叠加时靠颜色+图例区分） */
export const INDEX_LINE_COLORS = ['#f59e0b', '#8b5cf6', '#10b981', '#ef4444', '#06b6d4', '#ec4899'];

export interface RegimeChartIndex {
  code: string;
  name: string;
  points: Array<{ date: string; close: number }>;
}

/** 通用柱状图（支持负值、分组多序列）：零轴基线、数值标注、组标签。
 *  用于训练指标（训练/验证/测试）与测试集实盘力（TopN 收益/超额、十分位）。 */
export const BarChart: React.FC<{
  groups: Array<{
    label: string;
    bars: Array<{ value: number | null; color?: string; name?: string }>;
  }>;
  height?: number;
  format?: (v: number) => string;
  /** 未指定 color 时，按正负用红涨绿跌 */
  signed?: boolean;
  /** 纵轴上下限（上限固定便于跨模型比较；超出会自动扩展，绝不裁真实值） */
  yMin?: number;
  yMax?: number;
  /** 参考线（如 IC 的 0.05 / 0.10 阈值） */
  refLines?: Array<{ value: number; color: string; dashed?: boolean }>;
}> = ({ groups, height = 150, format, signed = true, yMin, yMax, refLines = [] }) => {
  const boxRef = React.useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = React.useState(320);
  React.useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth || 320));
    ro.observe(el);
    setWidth(el.clientWidth || 320);
    return () => ro.disconnect();
  }, []);

  const fmt = format ?? ((v: number) => (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(2)));
  const allVals = groups.flatMap((g) => g.bars.map((b) => b.value)).filter((v): v is number => v != null && Number.isFinite(v));
  if (!groups.length || !allVals.length) {
    return <div style={{ height }} className="rounded-xl bg-slate-50" aria-hidden />;
  }
  const lo = yMin != null ? Math.min(yMin, Math.min(0, ...allVals)) : Math.min(0, ...allVals);
  const hi = yMax != null ? Math.max(yMax, Math.max(0, ...allVals)) : Math.max(0, ...allVals);
  const span = hi - lo || 1;
  const padTop = 12;
  const padBottom = 18;
  const innerH = height - padTop - padBottom;
  const zeroY = padTop + innerH * (hi / span);
  const groupW = width / groups.length;
  const seriesCount = Math.max(...groups.map((g) => g.bars.length), 1);
  const barGap = 2;
  const barW = Math.max(3, Math.min(18, (groupW * 0.62) / seriesCount - barGap));

  const colorOf = (b: { value: number | null; color?: string }) => {
    if (b.color) return b.color;
    if (!signed || b.value == null || b.value === 0) return 'var(--m-muted)';
    return b.value > 0 ? 'var(--m-up)' : 'var(--m-down)';
  };

  return (
    <div ref={boxRef}>
      <svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label="柱状图">
        <line x1={0} x2={width} y1={zeroY} y2={zeroY} stroke="var(--m-line-strong)" strokeWidth="0.8" />
        {refLines.map((rl, i) => {
          const yy = padTop + innerH - ((rl.value - lo) / span) * innerH;
          if (yy < padTop || yy > height - padBottom) return null;
          return (
            <line
              key={i}
              x1={0}
              x2={width}
              y1={yy}
              y2={yy}
              stroke={rl.color}
              strokeWidth="0.9"
              strokeDasharray={rl.dashed === false ? undefined : '5 3'}
              opacity="0.75"
            />
          );
        })}
        {groups.map((g, gi) => {
          const totalW = g.bars.length * barW + (g.bars.length - 1) * barGap;
          const startX = gi * groupW + (groupW - totalW) / 2;
          return (
            <g key={`${g.label}-${gi}`}>
              {g.bars.map((b, bi) => {
                const v = b.value;
                const x = startX + bi * (barW + barGap);
                if (v == null || !Number.isFinite(v)) {
                  return <rect key={bi} x={x} y={zeroY - 1} width={barW} height={2} fill="var(--m-line-strong)" opacity="0.5" />;
                }
                const h = Math.max(1, (Math.abs(v) / span) * innerH);
                const y = v >= 0 ? zeroY - h : zeroY;
                return (
                  <g key={bi}>
                    <rect x={x} y={y} width={barW} height={h} rx={2} fill={colorOf(b)} opacity="0.9" />
                    <text
                      x={x + barW / 2}
                      y={v >= 0 ? y - 2.5 : y + h + 8}
                      fontSize="7.5"
                      textAnchor="middle"
                      fill="var(--m-sub)"
                    >
                      {fmt(v)}
                    </text>
                  </g>
                );
              })}
              <text x={gi * groupW + groupW / 2} y={height - 4} fontSize="8.5" textAnchor="middle" fill="var(--m-muted)">
                {g.label}
              </text>
            </g>
          );
        })}
      </svg>
      {/* 图例（多序列且带名字时） */}
      {groups[0]?.bars.some((b) => b.name) ? (
        <div className="mt-0.5 flex flex-wrap items-center justify-center gap-x-3 gap-y-0.5 px-1 text-[9px] text-slate-500">
          {groups[0].bars.map((b, i) => (
            <span key={i} className="inline-flex items-center gap-1">
              <span className="h-2 w-2 rounded-sm" style={{ background: colorOf(b) }} />
              {b.name ?? `序列${i + 1}`}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  );
};

/** 通用多序列折线图（可带面积）：轴标注 + 图例 + 点按十字线读数。
 *  用于机构择时净值、情绪压力历史这类「看走势」的数据。 */
export const LineChart: React.FC<{
  x: string[];
  series: Array<{ name: string; values: Array<number | null>; color?: string; area?: boolean }>;
  height?: number;
  format?: (v: number) => string;
  yMin?: number;
  yMax?: number;
  /** 背景区间（如情绪分带） */
  bands?: Array<{ from: number; to: number; color: string; opacity?: number }>;
}> = ({ x, series, height = 130, format, yMin, yMax, bands = [] }) => {
  const gid = useId().replace(/[:]/g, '');
  const boxRef = React.useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = React.useState(320);
  const [active, setActive] = React.useState<number | null>(null);
  React.useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth || 320));
    ro.observe(el);
    setWidth(el.clientWidth || 320);
    return () => ro.disconnect();
  }, []);

  const n = x.length;
  const allVals = series.flatMap((s) => s.values).filter((v): v is number => v != null && Number.isFinite(v));
  if (n < 2 || !allVals.length) {
    return <div style={{ height }} className="rounded-xl bg-slate-50" aria-hidden />;
  }
  const fmt = format ?? ((v: number) => (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(2)));
  const padTop = 8;
  const padBottom = 16;
  const innerH = height - padTop - padBottom;
  const bottom = padTop + innerH;
  const lo = yMin ?? Math.min(...allVals);
  const hi = yMax ?? Math.max(...allVals);
  const span = hi - lo || 1;
  const y = (v: number) => bottom - ((v - lo) / span) * innerH;
  const xAt = (i: number) => (i / (n - 1)) * width;
  const colors = ['#6366f1', '#94a3b8', '#f59e0b', '#10b981'];

  const pick = (clientX: number) => {
    const rect = boxRef.current?.getBoundingClientRect();
    if (!rect) return;
    const rel = Math.min(Math.max(0, clientX - rect.left), width);
    setActive(Math.min(n - 1, Math.max(0, Math.round((rel / width) * (n - 1)))));
  };

  return (
    <div ref={boxRef} className="select-none">
      <svg
        width="100%"
        height={height}
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label="走势图"
        onPointerDown={(e) => pick(e.clientX)}
        onPointerMove={(e) => {
          if (e.pressure > 0 || e.pointerType === 'mouse') pick(e.clientX);
        }}
        onPointerLeave={() => setActive(null)}
      >
        <defs>
          <linearGradient id={`lc-${gid}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={series[0].color ?? colors[0]} stopOpacity="0.18" />
            <stop offset="100%" stopColor={series[0].color ?? colors[0]} stopOpacity="0" />
          </linearGradient>
        </defs>
        {bands.map((b, i) => (
          <rect
            key={i}
            x={0}
            y={y(b.to)}
            width={width}
            height={Math.max(0, y(b.from) - y(b.to))}
            fill={b.color}
            opacity={b.opacity ?? 0.07}
          />
        ))}
        {series.map((s, si) => {
          const color = s.color ?? colors[si % colors.length];
          const pts: Array<[number, number]> = [];
          s.values.forEach((v, i) => {
            if (v != null && Number.isFinite(v)) pts.push([xAt(i), y(v)]);
          });
          if (pts.length < 2) return null;
          const d = smoothPath(pts);
          return (
            <g key={s.name}>
              {s.area ? <path d={`${d} L${width},${bottom} L0,${bottom} Z`} fill={`url(#lc-${gid})`} /> : null}
              <path d={d} fill="none" stroke={color} strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
            </g>
          );
        })}
        {active != null ? (
          <line x1={xAt(active)} x2={xAt(active)} y1={padTop} y2={bottom} stroke="var(--m-line-strong)" strokeWidth="1" />
        ) : null}
        <text x={2} y={padTop + 4} fontSize="8" fill="var(--m-muted)">{fmt(hi)}</text>
        <text x={2} y={bottom - 1} fontSize="8" fill="var(--m-muted)">{fmt(lo)}</text>
        <text x={2} y={height - 2} fontSize="8" fill="var(--m-muted)">{x[0]?.slice(5)}</text>
        <text x={width - 2} y={height - 2} fontSize="8" fill="var(--m-muted)" textAnchor="end">{x[n - 1]?.slice(5)}</text>
      </svg>
      <div className="mt-0.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-0.5 px-1 text-[9px] text-slate-500">
        <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5">
          {series.map((s, si) => (
            <span key={s.name} className="inline-flex items-center gap-1">
              <span className="h-0.5 w-3 rounded" style={{ background: s.color ?? colors[si % colors.length] }} />
              {s.name}
              {active != null ? (
                <b className="m-num font-semibold text-slate-700">
                  {s.values[active] == null ? '—' : fmt(s.values[active] as number)}
                </b>
              ) : null}
            </span>
          ))}
        </span>
        {active != null ? <span className="m-num text-slate-400">{x[active]}</span> : null}
      </div>
    </div>
  );
};

/** 大盘分析图（对齐桌面「模型管理 → 大盘分析」的图表口径）：
 *  - 均分（左轴，蓝色平滑线 + 面积）
 *  - 指数按窗口首个有效日归一为 100（右轴），可多条叠加
 *  - 点按出十字线，读数显示在上方读数条
 *  - 背景带按三态阈值分带（偏强/震荡/偏弱），是桌面没有的补充信息
 */
export const RegimeChart: React.FC<{
  series: Array<{ date: string; score: number | null }>;
  indices?: RegimeChartIndex[];
  thresholds?: { bull: number; bear: number };
  height?: number;
}> = ({ series, indices = [], thresholds = { bull: 0.01, bear: 0 }, height = 190 }) => {
  const gid = useId().replace(/[:]/g, '');
  const boxRef = React.useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = React.useState(320);
  const [active, setActive] = React.useState<number | null>(null);

  React.useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth || 320));
    ro.observe(el);
    setWidth(el.clientWidth || 320);
    return () => ro.disconnect();
  }, []);

  const pts = series.filter((p) => p.score != null && Number.isFinite(p.score)) as Array<{
    date: string;
    score: number;
  }>;
  if (pts.length < 2) {
    return <div style={{ height }} className="rounded-xl bg-slate-50" aria-hidden />;
  }

  const padTop = 10;
  const padBottom = 18;
  const innerH = height - padTop - padBottom;
  const bottom = padTop + innerH;

  const scores = pts.map((p) => p.score);
  const lo = Math.min(...scores, thresholds.bear, 0);
  const hi = Math.max(...scores, thresholds.bull, 0);
  const span = hi - lo || 1;
  const y = (v: number) => bottom - ((v - lo) / span) * innerH;
  const stepX = width / (pts.length - 1);
  const x = (i: number) => i * stepX;
  const dateIndex = new Map(pts.map((p, i) => [p.date, i]));

  // 指数：按首个有效日归一为 100（与桌面一致），右轴独立缩放到画布
  const lines = indices.map((idx, k) => {
    const vals = idx.points.filter((p) => p.close > 0);
    const base = vals.length ? vals[0].close : 0;
    const rebased = vals.map((p) => ({ date: p.date, v: base > 0 ? (p.close / base) * 100 : 0 }));
    return {
      code: idx.code,
      name: idx.name,
      color: INDEX_LINE_COLORS[k % INDEX_LINE_COLORS.length],
      rebased,
      byDate: new Map(rebased.map((p) => [p.date, p.v])),
      last: rebased[rebased.length - 1]?.v ?? null,
    };
  });
  const allRebased = lines.flatMap((l) => l.rebased.map((p) => p.v));
  const rLo = allRebased.length ? Math.min(...allRebased) : 100;
  const rHi = allRebased.length ? Math.max(...allRebased) : 100;
  const rSpan = rHi - rLo || 1;
  const yr = (v: number) => bottom - ((v - rLo) / rSpan) * innerH;

  const scorePathPts: Array<[number, number]> = pts.map((p, i) => [x(i), y(p.score)]);
  const scorePath = smoothPath(scorePathPts);
  const areaPath = `${scorePath} L${width},${bottom} L0,${bottom} Z`;

  const pick = (clientX: number) => {
    const rect = boxRef.current?.getBoundingClientRect();
    if (!rect) return;
    const rel = Math.min(Math.max(0, clientX - rect.left), width);
    const i = Math.round(rel / (stepX || 1));
    setActive(Math.min(pts.length - 1, Math.max(0, i)));
  };

  const at = active == null ? null : pts[active];
  const last = pts[pts.length - 1];

  return (
    <div ref={boxRef} className="select-none">
      {/* 读数条：默认最新；点按显示手指位置 */}
      <div className="mb-1 flex flex-wrap items-baseline justify-between gap-x-2 px-1 text-[10px]">
        <span className="m-num text-slate-500">
          {(at ?? last).date}
          {active != null ? <span className="ml-1 text-slate-400">点按</span> : null}
        </span>
        <span className="m-num flex flex-wrap items-baseline gap-x-2 text-slate-700">
          <span>
            均分 <b className="text-[#3b82f6]">{(at ?? last).score.toFixed(4)}</b>
          </span>
          {at
            ? lines.map((l) => {
                const v = l.byDate.get(at.date);
                return v == null ? null : (
                  <span key={l.code} style={{ color: l.color }}>
                    {l.name} {v.toFixed(2)}
                  </span>
                );
              })
            : null}
        </span>
      </div>

      <svg
        width="100%"
        height={height}
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label="模型日均分与指数走势（指数首日=100）"
        onPointerDown={(e) => pick(e.clientX)}
        onPointerMove={(e) => {
          if (e.pressure > 0 || e.pointerType === 'mouse') pick(e.clientX);
        }}
        onPointerLeave={() => setActive(null)}
      >
        <defs>
          <linearGradient id={`rg-${gid}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#3b82f6" stopOpacity="0.16" />
            <stop offset="100%" stopColor="#3b82f6" stopOpacity="0" />
          </linearGradient>
        </defs>

        {/* 三态背景带：偏强（上）/ 震荡（中）/ 偏弱（下） */}
        <rect x={0} y={0} width={width} height={Math.max(0, y(thresholds.bull))} fill="var(--m-up)" opacity="0.05" />
        <rect
          x={0}
          y={y(thresholds.bull)}
          width={width}
          height={Math.max(0, y(thresholds.bear) - y(thresholds.bull))}
          fill="var(--m-muted)"
          opacity="0.07"
        />
        <rect x={0} y={y(thresholds.bear)} width={width} height={Math.max(0, bottom - y(thresholds.bear))} fill="var(--m-down)" opacity="0.05" />

        {/* 阈值线 */}
        <line x1={0} x2={width} y1={y(thresholds.bull)} y2={y(thresholds.bull)} stroke="var(--m-up)" strokeDasharray="3 3" strokeWidth="0.8" opacity="0.45" />
        <line x1={0} x2={width} y1={y(thresholds.bear)} y2={y(thresholds.bear)} stroke="var(--m-down)" strokeDasharray="3 3" strokeWidth="0.8" opacity="0.45" />

        {/* 指数线（首日=100，右轴） */}
        {lines.map((l) => {
          const ps = l.rebased
            .filter((p) => dateIndex.has(p.date))
            .map((p) => [x(dateIndex.get(p.date) as number), yr(p.v)] as [number, number]);
          const d = smoothPath(ps);
          return d ? <path key={l.code} d={d} fill="none" stroke={l.color} strokeWidth="1.3" opacity="0.9" /> : null;
        })}

        {/* 均分曲线（左轴） */}
        <path d={areaPath} fill={`url(#rg-${gid})`} />
        <path d={scorePath} fill="none" stroke="#3b82f6" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" />
        <circle cx={x(pts.length - 1)} cy={y(last.score)} r="2.6" fill="#3b82f6" />

        {/* 十字线 */}
        {active != null && at ? (
          <>
            <line x1={x(active)} x2={x(active)} y1={padTop} y2={bottom} stroke="var(--m-line-strong)" strokeWidth="1" />
            <circle cx={x(active)} cy={y(at.score)} r="3" fill="#3b82f6" />
            {lines.map((l) => {
              const v = l.byDate.get(at.date);
              return v == null ? null : <circle key={l.code} cx={x(active)} cy={yr(v)} r="2.2" fill={l.color} />;
            })}
          </>
        ) : null}

        {/* 轴标注 */}
        <text x={2} y={padTop + 4} fontSize="8" fill="var(--m-muted)">{hi.toFixed(3)}</text>
        <text x={2} y={bottom - 2} fontSize="8" fill="var(--m-muted)">{lo.toFixed(3)}</text>
        {lines.length ? (
          <>
            <text x={width - 2} y={padTop + 4} fontSize="8" fill="var(--m-muted)" textAnchor="end">{rHi.toFixed(1)}</text>
            <text x={width - 2} y={bottom - 2} fontSize="8" fill="var(--m-muted)" textAnchor="end">{rLo.toFixed(1)}</text>
          </>
        ) : null}
        <text x={2} y={height - 3} fontSize="8" fill="var(--m-muted)">{pts[0].date.slice(5)}</text>
        <text x={width - 2} y={height - 3} fontSize="8" fill="var(--m-muted)" textAnchor="end">{last.date.slice(5)}</text>
      </svg>

      {/* 图例 */}
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 px-1 text-[9.5px] text-slate-500">
        <span className="inline-flex items-center gap-1">
          <span className="h-0.5 w-3 rounded" style={{ background: '#3b82f6' }} />
          均分
        </span>
        {lines.map((l) => (
          <span key={l.code} className="inline-flex items-center gap-1">
            <span className="h-0.5 w-3 rounded" style={{ background: l.color }} />
            {l.name}
            {l.last != null ? <span className="m-num text-slate-400">({l.last.toFixed(1)})</span> : null}
          </span>
        ))}
        {lines.length ? <span className="text-slate-400">指数首日=100</span> : null}
      </div>
    </div>
  );
};
