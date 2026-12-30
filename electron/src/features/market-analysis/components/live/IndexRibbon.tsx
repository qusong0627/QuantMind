import React from 'react';
import { pctTextClass } from './heat';
import type { LiveIndexQuote } from './types';

interface Props {
  indices: LiveIndexQuote[];
}

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

/** 顶部 6 大核心指数带（浅色 slate/indigo 规范，红涨绿跌语义色） */
export const IndexRibbon: React.FC<Props> = ({ indices }) => {
  if (indices.length === 0) return null;

  return (
    <section className="shrink-0 grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6">
      {indices.map((x) => {
        const up = x.pct >= 0;
        const strength = Math.min(Math.abs(x.pct) / 3, 1) * 100;
        return (
          <div
            key={x.code}
            className="flex flex-col items-center gap-0.5 rounded-xl border border-slate-200/70 bg-white px-3 py-1.5 text-center shadow-sm"
          >
            <div className="flex w-full items-center justify-between gap-1.5 leading-none">
              <span className="truncate text-[11px] font-bold text-slate-600">{x.name}</span>
              <span className="shrink-0 font-mono text-[9px] text-slate-400">{x.code.split('.')[0]}</span>
            </div>
            <div className="flex items-baseline justify-center gap-1.5 leading-tight">
              <span className="font-mono text-sm font-black text-slate-800">
                {x.price.toFixed(2)}
              </span>
              <span className={`font-mono text-[11px] font-extrabold ${pctTextClass(x.pct)}`}>
                {fmtPct(x.pct)}
              </span>
            </div>
            <span className="text-[9px] font-mono leading-none text-slate-400">
              {x.change >= 0 ? '+' : ''}
              {x.change.toFixed(2)} · {x.turnover_yi.toFixed(0)} 亿
            </span>
            <span className="mt-0.5 h-1 w-full overflow-hidden rounded-full bg-slate-100">
              <span
                className={`block h-full rounded-full ${up ? 'bg-red-500' : 'bg-emerald-500'}`}
                style={{ width: `${Math.max(strength, 4)}%` }}
              />
            </span>
          </div>
        );
      })}
    </section>
  );
};
