/** 市场阶段 · 情绪（手机全量版）：综合状态头图 / 六块雷达 / 六层判断 / 大盘情绪 / 板块热力。
 *  数据源与桌面同口径：/market-analysis/regime、/market-analysis/sentiment、/market-analysis/heatmap。 */

import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Anchor,
  ChevronLeft,
  ChevronRight,
  Gauge,
  LayoutGrid,
  Radar as RadarIcon,
  ShieldAlert,
  Sparkles,
  TrendingUp,
} from 'lucide-react';
import { Card, Chip, ErrorState, SkeletonBlock } from '../ui';
import { RegimeRadar } from '../RegimeRadar';
import { SectorTreemap } from '../SectorTreemap';
import { BREADTH_READINGS } from '../breadthReadings';
import { MiniScore, ScoreMeter, StressGauge } from '../marketWidgets';
import {
  useHeatmapDrill,
  useHeatmapTop,
  useMarketRegimeDetail,
  useMarketSentimentDetail,
  type SentimentIndicatorRow,
} from '../api';
import { errText } from '../errors';

const DOT: Record<string, string> = {
  green: '#16a34a',
  yellow: '#eab308',
  orange: '#f97316',
  red: '#dc2626',
  neutral: '#94a3b8',
};

const STATE_EXPLAIN: Record<string, string> = {
  防守: '趋势与广度同时走弱，优先控制回撤；只做超跌反抽，不做趋势加仓。',
  偏空: '多数维度偏弱，反弹持续性差；控制仓位，等趋势或广度修复。',
  震荡: '多空分歧、指数与广度不同步；轻仓做结构，不赌方向。',
  偏多: '趋势与广度共振向上；可持有或回踩加仓，但不追高。',
  风险偏好高: '多数维度同向偏强；可提高暴露，但仍需止损。',
};

const STATE_TONE: Record<string, string> = {
  偏多: 'text-rose-300',
  风险偏好高: 'text-rose-300',
  偏空: 'text-emerald-300',
  防守: 'text-emerald-300',
};

const pctRaw = (v: number | null | undefined, digits = 2): string => {
  if (v == null || !Number.isFinite(v)) return '—';
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}%`;
};
const tone = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) || v === 0 ? 'text-slate-500' : v > 0 ? 'm-up' : 'm-down';

const DIST_BUCKETS: Array<{ key: string; label: string; color: string }> = [
  { key: 'dist_limit_up', label: '涨停', color: '#b91c1c' },
  { key: 'dist_up_big', label: '涨>5%', color: '#ef4444' },
  { key: 'dist_up_small', label: '涨0~5%', color: '#fca5a5' },
  { key: 'dist_flat', label: '平', color: '#cbd5e1' },
  { key: 'dist_down_small', label: '跌0~5%', color: '#86efac' },
  { key: 'dist_down_big', label: '跌>5%', color: '#22c55e' },
  { key: 'dist_limit_down', label: '跌停', color: '#15803d' },
];

const IndicatorRow: React.FC<{ row: SentimentIndicatorRow }> = ({ row }) => {
  const meta = BREADTH_READINGS[row.key];
  return (
    <div className="py-1.5">
      <div className="flex items-baseline justify-between gap-2">
        <span className="min-w-0 truncate text-[11px] font-medium text-slate-600">{meta?.short ?? row.label}</span>
        <span className="m-num shrink-0 text-[12px] font-bold text-slate-800">
          {row.value == null ? '—' : row.value}
          <span className="ml-0.5 text-[9px] font-normal text-slate-400">{row.unit}</span>
        </span>
      </div>
      <div className="mt-1 flex items-center justify-between gap-2">
        <span className="min-w-0 truncate text-[9px] text-slate-400">{meta?.reading(row.value) ?? ''}</span>
        <div className="relative h-1.5 w-[44%] shrink-0 rounded-full bg-slate-100">
          <div className="absolute inset-y-0 left-1/2 w-px bg-slate-200" aria-hidden />
          {row.pct != null ? (
            <div
              className="absolute top-1/2 h-2.5 w-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white bg-indigo-500 shadow"
              style={{ left: `${Math.max(2, Math.min(98, row.pct * 100))}%` }}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
};

/** 分组小标题（eyebrow） */
const Eyebrow: React.FC<{ icon?: React.ReactNode; children: React.ReactNode; extra?: React.ReactNode }> = ({
  icon,
  children,
  extra,
}) => (
  <div className="flex items-center justify-between gap-2 px-1">
    <div className="flex items-center gap-1.5 text-[11px] font-black uppercase tracking-[0.14em] text-slate-500">
      {icon}
      {children}
    </div>
    {extra ? <div className="min-w-0 truncate text-[10px] text-slate-400">{extra}</div> : null}
  </div>
);

const SECTION_NAV = [
  { id: 'mkt-overview', label: '综合' },
  { id: 'mkt-radar', label: '雷达' },
  { id: 'mkt-layers', label: '六层' },
  { id: 'mkt-sentiment', label: '情绪' },
  { id: 'mkt-heatmap', label: '板块' },
];

const jumpTo = (id: string) => {
  document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
};

const MarketPage: React.FC = () => {
  const navigate = useNavigate();
  const regime = useMarketRegimeDetail();
  const sent = useMarketSentimentDetail();
  const [sentIdx, setSentIdx] = useState('');
  const idxRows = sent.data?.indices ?? [];
  useEffect(() => {
    if (sentIdx) return;
    if (!idxRows.length) return;
    const preferred = idxRows.find((i) => /上证|沪深300/.test(i.name)) ?? idxRows[0];
    setSentIdx(preferred.key);
  }, [idxRows, sentIdx]);
  const activeIdx = idxRows.find((i) => i.key === sentIdx) ?? idxRows[0] ?? null;

  // 板块热力：分类 / 周期 / 下钻
  const [hmCat, setHmCat] = useState<'shenwan' | 'industry1' | 'concept'>('shenwan');
  const [hmPeriod, setHmPeriod] = useState<'1d' | '5d' | '20d'>('1d');
  const [drillName, setDrillName] = useState<string | null>(null);
  useEffect(() => {
    setDrillName(null);
  }, [hmCat, hmPeriod]);
  const heatTop = useHeatmapTop(hmCat, hmPeriod);
  const heatDrill = useHeatmapDrill(hmCat, drillName);

  const r = regime.data;
  const blocks = r?.blocks ?? [];
  const drags = useMemo(
    () => [...blocks].filter((b) => b.score < 0).sort((a, b) => a.score - b.score).slice(0, 3),
    [blocks],
  );
  const supports = useMemo(
    () => [...blocks].filter((b) => b.score > 0).sort((a, b) => b.score - a.score).slice(0, 3),
    [blocks],
  );
  const deltas = useMemo(
    () =>
      blocks
        .map((b) => ({
          label: b.label,
          delta: r?.blocksPrev[b.key] == null ? null : b.score - (r!.blocksPrev[b.key] as number),
        }))
        .filter((x) => x.delta != null && x.delta !== 0)
        .sort((a, b) => Math.abs(b.delta as number) - Math.abs(a.delta as number))
        .slice(0, 4),
    [blocks, r],
  );

  const dist =
    (activeIdx?.distribution && Object.keys(activeIdx.distribution).length
      ? activeIdx.distribution
      : sent.data?.distribution) ?? {};
  const distTotal = DIST_BUCKETS.reduce((s, b) => s + (dist[b.key] ?? 0), 0);
  const indicators = activeIdx?.indicators?.length ? activeIdx.indicators : sent.data?.indicators ?? [];
  const stress = activeIdx?.stress?.score != null ? activeIdx.stress : sent.data?.stress;
  const dispersion = activeIdx?.dispersion ?? sent.data?.dispersion;

  const heatItems = useMemo(() => {
    if (drillName) {
      return (heatDrill.data ?? []).map((x) => ({ name: x.name, value: x.value, pct: x.pct, key: x.symbol }));
    }
    return (heatTop.data ?? []).map((x) => ({ name: x.name, value: x.value, pct: x.pct }));
  }, [drillName, heatDrill.data, heatTop.data]);

  const stateTone = r ? STATE_TONE[r.summary.state] ?? 'text-slate-200' : 'text-slate-200';

  return (
    <div className="m-page">
      {/* 标题 */}
      <div className="sticky top-0 z-20 -mx-[var(--m-pad)] border-b border-slate-100/80 bg-[var(--m-bg)] px-[var(--m-pad)] pb-2 pt-1">
        <header className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="text-[9px] font-black uppercase tracking-[0.22em] text-indigo-500">
              Market Regime
            </div>
            <div className="mt-0.5 text-[21px] font-black tracking-tight text-slate-900">市场阶段 · 情绪</div>
          </div>
          <button
            type="button"
            onClick={() => navigate('/home')}
            className="m-hit shrink-0 gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
          >
            <ChevronLeft size={14} /> 首页
          </button>
        </header>
        <div className="mt-1 flex items-center gap-2 text-[10px] text-slate-500">
          <span className="rounded-full bg-slate-100 px-2 py-0.5 font-semibold text-slate-600">
            {r?.date ? `信号日 ${r.date}` : '—'}
          </span>
          <span className="truncate">长期定天花板 · 中期定仓位 · 短期定买点</span>
        </div>
        <div className="m-scroll-x mt-1.5 flex gap-1.5">
          {SECTION_NAV.map((s) => (
            <button
              key={s.id}
              type="button"
              onClick={() => jumpTo(s.id)}
              className="shrink-0 rounded-full border border-slate-200 bg-white px-2.5 py-0.5 text-[10px] font-semibold text-slate-500 active:bg-slate-50"
            >
              {s.label}
            </button>
          ))}
        </div>
      </div>

      {regime.isLoading ? (
        <Card>
          <SkeletonBlock h={60} />
          <div className="mt-2 space-y-2">
            <SkeletonBlock h={120} />
            <SkeletonBlock h={40} />
          </div>
        </Card>
      ) : regime.isError ? (
        <Card>
          <ErrorState message={errText(regime.error)} onRetry={() => void regime.refetch()} />
        </Card>
      ) : r ? (
        <>
          {/* 综合状态头图 */}
          <section id="mkt-overview" style={{ scrollMarginTop: 112 }}>
            <div className="relative overflow-hidden rounded-2xl bg-gradient-to-br from-slate-900 via-slate-800 to-slate-900 p-4 text-white shadow-[0_18px_40px_-24px_rgba(15,23,42,0.8)]">
              <div
                aria-hidden
                className="pointer-events-none absolute inset-0 opacity-40"
                style={{
                  background:
                    'radial-gradient(circle at 82% 8%, rgba(99,102,241,0.35), transparent 42%), radial-gradient(circle at 8% 92%, rgba(16,185,129,0.18), transparent 45%)',
                }}
              />
              <div className="relative">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="text-[9px] font-bold uppercase tracking-[0.2em] text-white/40">综合状态</div>
                    <div className="mt-1 flex items-baseline gap-2">
                      <span className={`text-[30px] font-black leading-none tracking-tight ${stateTone}`}>
                        {r.summary.state || '—'}
                      </span>
                      <span className="m-num text-[12px] font-bold text-white/50">
                        {r.summary.score != null ? `${r.summary.score > 0 ? '+' : ''}${r.summary.score}` : '—'} / ±12
                      </span>
                    </div>
                  </div>
                  <div className="shrink-0 rounded-xl border border-white/10 bg-white/5 px-3 py-2 text-right">
                    <div className="text-[8.5px] font-bold uppercase tracking-widest text-white/40">基础暴露</div>
                    <div className="m-num text-[20px] font-black leading-tight">
                      {r.exposure.actual != null ? r.exposure.actual.toFixed(2) : '—'}
                    </div>
                    <div className="text-[8.5px] text-white/40">
                      天花板 {r.exposure.ceiling != null ? r.exposure.ceiling.toFixed(1) : '—'}
                    </div>
                  </div>
                </div>

                <div className="mt-3">
                  <ScoreMeter score={r.summary.score} />
                </div>

                <p className="mt-3 text-[12px] font-semibold leading-relaxed text-white/90">
                  {r.summary.oneLiner || '—'}
                </p>
                <p className="mt-1 text-[10px] leading-relaxed text-white/45">
                  {STATE_EXPLAIN[r.summary.state] ?? ''}
                </p>

                <div className="mt-3 space-y-1.5 border-t border-white/10 pt-2.5 text-[10px]">
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="w-14 shrink-0 font-bold text-emerald-300/90">拖累项</span>
                    {drags.length ? (
                      drags.map((b) => (
                        <span
                          key={b.key}
                          className="m-num rounded-md border border-emerald-400/20 bg-emerald-400/10 px-1.5 py-0.5 font-bold text-emerald-200"
                        >
                          {b.label} {b.score}
                        </span>
                      ))
                    ) : (
                      <span className="text-white/35">无</span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="w-14 shrink-0 font-bold text-rose-300/90">支撑项</span>
                    {supports.length ? (
                      supports.map((b) => (
                        <span
                          key={b.key}
                          className="m-num rounded-md border border-rose-400/20 bg-rose-400/10 px-1.5 py-0.5 font-bold text-rose-200"
                        >
                          {b.label} +{b.score}
                        </span>
                      ))
                    ) : (
                      <span className="text-white/35">无</span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="w-14 shrink-0 font-bold text-white/50">较20日前</span>
                    {deltas.length ? (
                      deltas.map((x) => (
                        <span
                          key={x.label}
                          className={`m-num rounded-md border px-1.5 py-0.5 font-bold ${
                            (x.delta as number) > 0
                              ? 'border-rose-400/20 bg-rose-400/10 text-rose-200'
                              : 'border-emerald-400/20 bg-emerald-400/10 text-emerald-200'
                          }`}
                        >
                          {x.label} {(x.delta as number) > 0 ? '+' : ''}
                          {x.delta}
                        </span>
                      ))
                    ) : (
                      <span className="text-white/35">—</span>
                    )}
                  </div>
                </div>

                <div className="mt-3 grid grid-cols-2 gap-2">
                  <div className="rounded-xl border border-white/10 bg-white/5 px-2.5 py-2">
                    <div className="flex items-center gap-1 text-[8.5px] font-bold uppercase tracking-widest text-amber-300/80">
                      <ShieldAlert size={11} /> 顶风险
                    </div>
                    <div className="mt-0.5 line-clamp-2 text-[9.5px] leading-snug text-white/60">
                      {r.topRisk.text || '无'}
                    </div>
                  </div>
                  <div className="rounded-xl border border-white/10 bg-white/5 px-2.5 py-2">
                    <div className="flex items-center gap-1 text-[8.5px] font-bold uppercase tracking-widest text-sky-300/80">
                      <Anchor size={11} /> 底部
                    </div>
                    <div className="mt-0.5 line-clamp-2 text-[9.5px] leading-snug text-white/60">
                      {r.bottom.text || '—'}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </section>

          {/* 六块雷达 */}
          <section id="mkt-radar" style={{ scrollMarginTop: 112 }}>
            <Eyebrow icon={<RadarIcon size={12} className="text-indigo-500" />} extra="紫=当前 · 灰虚线=20日前">
              当前状态雷达
            </Eyebrow>
            <Card>
              <RegimeRadar blocks={blocks} prev={r.blocksPrev} />
            </Card>
          </section>

          {/* 六层判断 */}
          <section id="mkt-layers" style={{ scrollMarginTop: 112 }}>
            <Eyebrow icon={<Sparkles size={12} className="text-indigo-500" />} extra={r.universeLabel || ''}>
              六层判断
            </Eyebrow>
            <Card padded={false}>
              <div className="relative ml-6 mr-3 py-1">
                <span className="absolute bottom-3 left-[5px] top-3 w-px bg-slate-100" aria-hidden />
                {r.layers.map((l) => (
                  <div key={l.key} className="relative border-b border-slate-50 py-3 pl-4 last:border-0">
                    <span
                      className="absolute -left-[1px] top-[18px] h-[11px] w-[11px] rounded-full ring-4 ring-[var(--m-card)]"
                      style={{ background: DOT[l.color] ?? '#94a3b8' }}
                    />
                    <div className="flex items-center gap-1.5">
                      <span className="text-[12.5px] font-black text-slate-800">{l.label}</span>
                      <span className="rounded-md bg-slate-100 px-1.5 py-0.5 text-[10px] font-bold text-slate-600">
                        {l.stage || '—'}
                      </span>
                      <span
                        className={`m-num ml-auto rounded-md px-1.5 py-0.5 text-[11px] font-black ${
                          (l.score ?? 0) > 0
                            ? 'bg-rose-50 text-rose-600'
                            : (l.score ?? 0) < 0
                              ? 'bg-emerald-50 text-emerald-600'
                              : 'bg-slate-50 text-slate-500'
                        }`}
                      >
                        {l.score != null ? (l.score > 0 ? `+${l.score}` : l.score) : '—'}
                      </span>
                    </div>
                    {l.metrics.length ? (
                      <div className="mt-1 grid grid-cols-2 gap-x-4 gap-y-0.5">
                        {l.metrics.map((m) => (
                          <div key={m.label} className="flex items-baseline justify-between gap-2">
                            <span className="truncate text-[9.5px] text-slate-400">{m.label}</span>
                            <span className="m-num shrink-0 text-[10.5px] font-semibold text-slate-700">
                              {m.value == null || m.value === '' ? '—' : m.value}
                              {m.unit}
                            </span>
                          </div>
                        ))}
                      </div>
                    ) : null}
                    {l.action ? (
                      <div className="mt-1 text-[9.5px] leading-relaxed text-slate-400">{l.action}</div>
                    ) : null}
                    {l.key === 'sector' && r.sector.list.length ? (
                      <div className="mt-1 flex flex-wrap gap-1">
                        {[...r.sector.list]
                          .sort((a, b) => (b.upShare ?? 0) - (a.upShare ?? 0))
                          .slice(0, 6)
                          .map((s) => (
                            <span key={s.name} className="rounded-md bg-slate-50 px-1.5 py-0.5 text-[9.5px] text-slate-600">
                              {s.name} <b className={tone(s.ret)}>{pctRaw(s.ret, 1)}</b>
                            </span>
                          ))}
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            </Card>
          </section>
        </>
      ) : null}

      {/* 大盘情绪 */}
      <section id="mkt-sentiment" style={{ scrollMarginTop: 112 }}>
        <Eyebrow
          icon={<Gauge size={12} className="text-indigo-500" />}
          extra={
            sent.data?.tradeDate
              ? `${sent.data.tradeDate}${sent.data.stress.phase ? ` · ${sent.data.stress.phase}` : ''}`
              : ''
          }
        >
          大盘情绪
        </Eyebrow>
        {sent.isLoading ? (
          <Card>
            <SkeletonBlock h={80} />
          </Card>
        ) : sent.isError ? (
          <Card>
            <ErrorState message={errText(sent.error)} onRetry={() => void sent.refetch()} />
          </Card>
        ) : sent.data ? (
          <>
            <Card padded={false}>
              <div className="px-3.5 pt-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-[10px] font-bold text-slate-500">
                    广度压力分 · {activeIdx?.name ?? '沪深300'}
                  </span>
                  <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[9.5px] font-bold text-slate-600">
                    {stress?.zoneLabel || stress?.zone || '—'}
                  </span>
                </div>
                <div className="mt-0.5">
                  <StressGauge score={stress?.score ?? null} zoneLabel={stress?.zoneLabel ?? stress?.zone} />
                </div>
                <div className="mt-1 grid grid-cols-3 gap-2 border-t border-slate-100 pt-2">
                  <div className="text-center">
                    <div className="text-[9px] text-slate-400">历史分位</div>
                    <div className="m-num text-[13px] font-black text-slate-800">
                      {stress?.percentile != null ? `P${Math.round(stress.percentile * 100)}` : '—'}
                    </div>
                  </div>
                  <div className="text-center">
                    <div className="text-[9px] text-slate-400">个股分化度</div>
                    <div className="m-num text-[13px] font-black text-slate-800">
                      {dispersion?.value != null ? `${dispersion.value.toFixed(2)}%` : '—'}
                    </div>
                  </div>
                  <div className="text-center">
                    <div className="text-[9px] text-slate-400">分化分位</div>
                    <div className="m-num text-[13px] font-black text-slate-800">
                      {dispersion?.pct != null ? `${Math.round(dispersion.pct * 100)}%` : '—'}
                    </div>
                  </div>
                </div>
                <div className="mt-1.5 text-[9.5px] leading-relaxed text-slate-500">
                  {sent.data.stress.zoneNote ||
                    sent.data.stress.phaseDetail ||
                    '分数越高＝越多股票在跌、市场越冷；80 以上属于极端超卖区。'}
                </div>
              </div>
            </Card>

            {/* 指数对比 */}
            <Card padded={false}>
              <div className="flex items-center justify-between px-3.5 pt-2.5">
                <span className="text-[10px] font-bold text-slate-600">指数对比 · 条件收益</span>
                <span className="text-[8.5px] text-slate-400">点行切换上方口径 · 横滑看 T+</span>
              </div>
              <div className="m-scroll-x mt-1">
                <table className="w-full min-w-[560px] border-collapse">
                  <thead>
                    <tr className="border-y border-slate-100 bg-slate-50/70">
                      <th className="sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5 text-left text-[9px] font-semibold text-slate-500">
                        指数
                      </th>
                      <th className="px-2 py-1.5 text-right text-[9px] font-semibold text-slate-500">涨跌</th>
                      <th className="px-2 py-1.5 text-right text-[9px] font-semibold text-slate-500">压力分</th>
                      <th className="px-2 py-1.5 text-right text-[9px] font-semibold text-slate-500">状态</th>
                      <th className="px-2 py-1.5 text-right text-[9px] font-semibold text-slate-500">分位</th>
                      {[5, 10, 20].map((h) => (
                        <th key={h} className="px-2 py-1.5 text-right text-[9px] font-semibold text-slate-500">
                          T+{h}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {idxRows.map((i) => {
                      const active = i.key === activeIdx?.key;
                      return (
                        <tr
                          key={i.key}
                          onClick={() => setSentIdx(i.key)}
                          className={`border-b border-slate-50 last:border-0 ${
                            active ? 'bg-indigo-50/50' : ''
                          }`}
                        >
                          <td
                            className={`sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5 text-[10.5px] font-bold ${
                              active
                                ? 'border-l-2 border-indigo-500 pl-2 text-indigo-700'
                                : 'text-slate-700'
                            }`}
                          >
                            {i.name}
                          </td>
                          <td className={`m-num px-2 py-1.5 text-right text-[10px] font-bold ${tone(i.changePct)}`}>
                            {pctRaw(i.changePct)}
                          </td>
                          <td className="m-num px-2 py-1.5 text-right text-[10.5px] font-bold text-slate-700">
                            {i.stress.score != null ? i.stress.score.toFixed(1) : '—'}
                          </td>
                          <td className="px-2 py-1.5 text-right text-[9.5px] text-slate-600">
                            {i.stress.zoneLabel || '—'}
                          </td>
                          <td className="m-num px-2 py-1.5 text-right text-[9.5px] text-slate-500">
                            {i.stress.percentile != null ? `P${Math.round(i.stress.percentile * 100)}` : '—'}
                          </td>
                          {i.forecasts.map((f) => (
                            <td key={f.h} className="px-2 py-1.5 text-right">
                              <span className={`m-num block text-[10px] font-bold ${tone(f.pred)}`}>
                                {pctRaw(f.pred)}
                              </span>
                              <span className="m-num block text-[8px] text-slate-400">
                                {f.probUp != null ? `涨${Math.round(f.probUp * 100)}%` : '—'}
                              </span>
                            </td>
                          ))}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              <div className="px-3 py-1.5 text-[8.5px] leading-relaxed text-slate-400">
                压力分 = 100 − 状态分（越高越承压）；分位 = 近 560 日扩张分位；T+5/10/20 = 同压力分位桶条件收益 / 胜率（样本有限）。
              </div>
            </Card>

            {/* 涨跌分布 + 广度分项 */}
            <Card padded={false}>
              {distTotal > 0 ? (
                <div className="px-3.5 py-2.5">
                  <div className="flex items-center justify-between">
                    <span className="text-[10px] font-bold text-slate-600">涨跌分布</span>
                    <span className="m-num text-[8.5px] text-slate-400">合计 {distTotal} 只</span>
                  </div>
                  <div className="mt-1.5 flex h-3.5 w-full overflow-hidden rounded-full">
                    {DIST_BUCKETS.map((b) => {
                      const v = dist[b.key] ?? 0;
                      if (!v) return null;
                      return (
                        <div key={b.key} style={{ width: `${(v / distTotal) * 100}%`, background: b.color }} />
                      );
                    })}
                  </div>
                  <div className="mt-1.5 grid grid-cols-4 gap-x-2 gap-y-1">
                    {DIST_BUCKETS.map((b) => (
                      <div key={b.key} className="min-w-0">
                        <div className="flex items-center gap-1 text-[9px] text-slate-400">
                          <span className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: b.color }} />
                          <span className="truncate">{b.label}</span>
                        </div>
                        <div className="m-num text-[11px] font-bold text-slate-700">{dist[b.key] ?? 0}</div>
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}

              {indicators.length ? (
                <div className="border-t border-slate-100 px-3.5 py-2.5">
                  <div className="flex items-center justify-between">
                    <span className="text-[10px] font-bold text-slate-600">广度分项 · 冷热</span>
                    <span className="text-[8.5px] text-slate-400">方向已统一 · 越靠右越冷</span>
                  </div>
                  <div className="mt-0.5 divide-y divide-slate-50">
                    {indicators.map((row) => (
                      <IndicatorRow key={row.key} row={row} />
                    ))}
                  </div>
                </div>
              ) : null}
            </Card>

            {/* 主力 / 散户 */}
            {sent.data.mainForce || sent.data.retail ? (
              <div className="grid grid-cols-1 gap-[var(--m-gap)]">
                {sent.data.mainForce ? (
                  <Card>
                    <div className="flex items-center justify-between">
                      <span className="inline-flex items-center gap-1.5 text-[11px] font-black text-slate-700">
                        <TrendingUp size={12} className="text-rose-500" /> 主力视角 · 冷热
                      </span>
                      <span className="text-[9px] text-slate-400">超大单 + 大单</span>
                    </div>
                    <div className="mt-1.5 grid grid-cols-2 gap-3">
                      <MiniScore value={sent.data.mainForce.score} color="#e11d48" label="主力买入" />
                      <MiniScore value={sent.data.mainForce.pressure} color="#10b981" label="派发分" />
                    </div>
                    <div className="mt-1 divide-y divide-slate-50">
                      {sent.data.mainForce.indicators.map((row) => (
                        <IndicatorRow key={row.key} row={row} />
                      ))}
                    </div>
                    <div className="mt-1 text-[8.5px] leading-relaxed text-slate-400">
                      主力=超大单+大单（不是散户）。强度=主力净额/成交额；广度=主力净买入的股票占比；额广度按成交额加权。
                    </div>
                  </Card>
                ) : null}
                {sent.data.retail ? (
                  <Card>
                    <div className="flex items-center justify-between">
                      <span className="inline-flex items-center gap-1.5 text-[11px] font-black text-slate-700">
                        <LayoutGrid size={12} className="text-emerald-500" /> 散户视角 · 冷热
                      </span>
                      <span className="text-[9px] text-slate-400">中单 + 小单</span>
                    </div>
                    <div className="mt-1.5 flex items-center gap-2">
                      <span className="rounded-md bg-rose-50 px-2 py-0.5 text-[10px] font-bold text-rose-600">
                        {sent.data.retail.verdict.label || '—'}
                      </span>
                      <MiniScore
                        value={sent.data.retail.score}
                        color="#8b5cf6"
                        label="散户分"
                        hint={sent.data.retail.verdict.hint}
                      />
                    </div>
                    <div className="mt-1 divide-y divide-slate-50">
                      {sent.data.retail.indicators.map((row) => (
                        <IndicatorRow key={row.key} row={row} />
                      ))}
                    </div>
                    <div className="mt-1 text-[8.5px] leading-relaxed text-slate-400">
                      散户=中单+小单。只有「散户追涨相关（10日均）」经 2022-2026 历史验证具反向价值：&gt;0.20=追涨过热→之后偏弱，&lt;0.10=不追→之后偏强。
                    </div>
                  </Card>
                ) : null}
              </div>
            ) : null}
          </>
        ) : null}
      </section>

      {/* 板块热力矩形图谱 */}
      <section id="mkt-heatmap" style={{ scrollMarginTop: 112 }}>
        <Eyebrow
          icon={<LayoutGrid size={12} className="text-indigo-500" />}
          extra={drillName ? `下钻 · ${drillName}` : '面积=市值 · 颜色=涨跌幅'}
        >
          板块热力矩形图谱
        </Eyebrow>
        <Card padded={false}>
          <div className="m-scroll-x flex items-center gap-1.5 px-3 pb-1.5 pt-2">
            {[
              { id: 'shenwan', label: '二级行业' },
              { id: 'industry1', label: '一级行业' },
              { id: 'concept', label: '概念板块' },
            ].map((c) => (
              <Chip key={c.id} active={hmCat === c.id} onClick={() => setHmCat(c.id as typeof hmCat)}>
                {c.label}
              </Chip>
            ))}
            <span className="mx-1 h-3 w-px shrink-0 bg-slate-200" />
            {[
              { id: '1d', label: '1日' },
              { id: '5d', label: '5日' },
              { id: '20d', label: '20日' },
            ].map((p) => (
              <Chip key={p.id} active={hmPeriod === p.id} onClick={() => setHmPeriod(p.id as typeof hmPeriod)}>
                {p.label}
              </Chip>
            ))}
          </div>
          <div className="flex items-center gap-1.5 px-3 pb-1 text-[8.5px] text-slate-400">
            <span className="shrink-0">跌&gt;5%</span>
            <div
              className="h-1.5 flex-1 rounded-full"
              style={{
                background:
                  'linear-gradient(90deg,#15803d,#22c55e,#86efac,#e2e8f0,#fca5a5,#ef4444,#b91c1c)',
              }}
            />
            <span className="shrink-0">涨&gt;5%</span>
          </div>
          {drillName ? (
            <button
              type="button"
              onClick={() => setDrillName(null)}
              className="mx-3 mb-1 flex items-center gap-1 rounded-lg bg-slate-50 px-2 py-1 text-[10.5px] font-semibold text-slate-600"
            >
              <ChevronLeft size={12} /> 返回分类
              <ChevronRight size={12} className="text-slate-300" />
              <span className="text-slate-800">{drillName}</span>
            </button>
          ) : null}
          {heatTop.isLoading || (drillName && heatDrill.isLoading) ? (
            <div className="px-3 py-2">
              <SkeletonBlock h={220} />
            </div>
          ) : heatTop.isError || (drillName && heatDrill.isError) ? (
            <div className="px-3 py-3 text-[11px] text-slate-500">
              {errText(drillName ? heatDrill.error : heatTop.error)}
            </div>
          ) : !heatItems.length ? (
            <div className="px-3 py-3 text-[11px] text-slate-500">暂无热力数据（快照尚未生成）</div>
          ) : (
            <div className="px-2 pb-1">
              <SectorTreemap
                items={heatItems}
                height={260}
                onSelect={drillName ? undefined : (name) => setDrillName(name)}
              />
            </div>
          )}
          <div className="flex items-center justify-between gap-2 px-3 py-1.5 text-[8.5px] text-slate-400">
            <span className="truncate">
              面积=总市值 · 颜色=涨跌幅{drillName ? '（个股当日口径）' : ''} · 点方块下钻个股
            </span>
            <span className="shrink-0">红涨绿跌</span>
          </div>
        </Card>
      </section>

      <div className="px-1 pb-2 text-[9.5px] leading-relaxed text-slate-400">
        口径：压力分/分位/条件收益按各指数自己的宇宙计算（PIT 流通市值排名代理，无前视）；板块热力走 QuantDB 实时全量。
      </div>
    </div>
  );
};

export default MarketPage;
