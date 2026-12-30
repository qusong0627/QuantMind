import React, { useMemo } from 'react';
import { Activity, ArrowDownRight, ArrowUpRight, Gauge, Wallet } from 'lucide-react';
import type { LiveIndustry, LiveMarketSummary } from './types';

interface Props {
  market?: LiveMarketSummary;
  industries: LiveIndustry[];
  onSelect?: (code: string) => void;
}

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

const CARD =
  'flex flex-col items-center justify-between gap-1.5 rounded-xl border border-slate-200/70 bg-white px-4 py-3 text-center shadow-sm min-w-0';

/** 全景概览四卡：市场温度 / 涨跌家数 / 成交额与行业宽度 / 领涨领跌（指标居中对齐） */
export const PulseCards: React.FC<Props> = ({ market, industries, onSelect }) => {
  const stats = useMemo(() => {
    const total = industries.reduce((s, x) => s + x.turnover_yi, 0);
    const weighted = total > 0 ? industries.reduce((s, x) => s + x.pct * x.turnover_yi, 0) / total : 0;
    const upIndustries = industries.filter((x) => x.pct > 0).length;
    const sorted = [...industries].sort((a, b) => b.pct - a.pct);
    const leader = sorted[0] || null;
    const laggard = sorted[sorted.length - 1] || null;

    const up = market?.up ?? 0;
    const down = market?.down ?? 0;
    const upRatio = up + down > 0 ? up / (up + down) : 0.5;
    const raw = 50 + (upRatio - 0.5) * 90 + Math.max(-3, Math.min(3, weighted)) * 6;
    const score = Math.max(0, Math.min(100, Math.round(raw)));
    const label = score >= 75 ? '过热' : score >= 60 ? '偏暖' : score >= 45 ? '中性' : score >= 30 ? '偏冷' : '冰点';
    const badgeCls =
      score >= 60
        ? 'bg-red-50 text-red-700 border-red-200'
        : score >= 45
          ? 'bg-amber-50 text-amber-700 border-amber-200'
          : 'bg-emerald-50 text-emerald-700 border-emerald-200';
    const barCls = score >= 60 ? 'bg-red-500' : score >= 45 ? 'bg-amber-500' : 'bg-emerald-500';

    return { weighted, upIndustries, leader, laggard, score, label, badgeCls, barCls };
  }, [market, industries]);

  const up = market?.up ?? 0;
  const flat = market?.flat ?? 0;
  const down = market?.down ?? 0;
  const totalStocks = Math.max(1, up + flat + down);

  return (
    <section className="grid shrink-0 grid-cols-1 gap-2.5 sm:grid-cols-2 xl:grid-cols-4">
      {/* 市场温度 */}
      <div className={CARD}>
        <div className="flex items-center justify-center gap-2">
          <span className="flex items-center gap-1.5 text-xs font-bold text-slate-500">
            <Gauge className="h-3.5 w-3.5 text-indigo-600" />
            市场温度
          </span>
          <span className={`rounded-full border px-2 py-0.5 text-[10px] font-bold ${stats.badgeCls}`}>
            {stats.label}
          </span>
        </div>
        <span className="font-mono text-2xl font-black tracking-tight text-slate-800">
          {stats.score}
          <span className="ml-1 text-xs font-semibold text-slate-400">/ 100</span>
        </span>
        <span className="font-mono text-[11px] text-slate-500">
          加权 {fmtPct(stats.weighted)}
        </span>
        <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
          <div className={`h-full rounded-full ${stats.barCls}`} style={{ width: `${stats.score}%` }} />
        </div>
      </div>

      {/* 涨跌家数 */}
      <div className={CARD}>
        <span className="flex items-center justify-center gap-1.5 text-xs font-bold text-slate-500">
          <Activity className="h-3.5 w-3.5 text-indigo-600" />
          涨跌家数
        </span>
        <div className="flex items-baseline justify-center gap-3 font-mono text-sm font-black">
          <span className="text-red-600">涨 {up}</span>
          <span className="text-slate-400">平 {flat}</span>
          <span className="text-emerald-600">跌 {down}</span>
        </div>
        <span className="font-mono text-[11px] text-slate-400">
          A股 {market?.stocks ?? 0} 只
        </span>
        <div className="flex h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
          <div className="h-full bg-red-500" style={{ width: `${(up / totalStocks) * 100}%` }} />
          <div className="h-full bg-slate-300" style={{ width: `${(flat / totalStocks) * 100}%` }} />
          <div className="h-full bg-emerald-500" style={{ width: `${(down / totalStocks) * 100}%` }} />
        </div>
      </div>

      {/* 成交额与行业宽度 */}
      <div className={CARD}>
        <span className="flex items-center justify-center gap-1.5 text-xs font-bold text-slate-500">
          <Wallet className="h-3.5 w-3.5 text-indigo-600" />
          总成交额
        </span>
        <div className="font-mono text-2xl font-black tracking-tight text-slate-800">
          {((market?.turnover_yi ?? 0) / 10000).toFixed(2)}
          <span className="ml-1 text-xs font-semibold text-slate-400">万亿</span>
        </div>
        <div className="font-mono text-[11px] text-slate-400">
          {(market?.turnover_yi ?? 0).toFixed(0)} 亿元 · 上涨行业 {stats.upIndustries}/{industries.length}
        </div>
      </div>

      {/* 领涨 / 领跌行业 */}
      <div className={CARD}>
        <div className="text-xs font-bold text-slate-500">领涨 / 领跌行业</div>
        <div className="flex w-full flex-col gap-1.5">
          {stats.leader ? (
            <button
              type="button"
              onClick={() => onSelect?.(stats.leader!.code)}
              className="flex w-full items-center justify-center gap-2 rounded-full border border-red-200/70 bg-red-50 px-3 py-1 transition-colors hover:bg-red-100/70"
            >
              <span className="flex items-center gap-1 text-xs font-bold text-red-700 truncate">
                <ArrowUpRight className="h-3.5 w-3.5 shrink-0" />
                {stats.leader.name}
              </span>
              <span className="font-mono text-xs font-black text-red-700">
                {fmtPct(stats.leader.pct)}
              </span>
            </button>
          ) : (
            <div className="text-xs text-slate-400">--</div>
          )}
          {stats.laggard ? (
            <button
              type="button"
              onClick={() => onSelect?.(stats.laggard!.code)}
              className="flex w-full items-center justify-center gap-2 rounded-full border border-emerald-200/70 bg-emerald-50 px-3 py-1 transition-colors hover:bg-emerald-100/70"
            >
              <span className="flex items-center gap-1 text-xs font-bold text-emerald-700 truncate">
                <ArrowDownRight className="h-3.5 w-3.5 shrink-0" />
                {stats.laggard.name}
              </span>
              <span className="font-mono text-xs font-black text-emerald-700">
                {fmtPct(stats.laggard.pct)}
              </span>
            </button>
          ) : null}
        </div>
      </div>
    </section>
  );
};
