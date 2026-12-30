import React, { useMemo, useState } from 'react';
import { pctTextClass } from './heat';
import { upRatioOf, type LiveIndustry } from './types';

interface Props {
  data: LiveIndustry[];
  onSelect?: (code: string) => void;
}

type RankTab = 'gain' | 'lose' | 'money' | 'breadth';

const TABS: Array<{ value: RankTab; label: string }> = [
  { value: 'gain', label: '涨幅' },
  { value: 'lose', label: '跌幅' },
  { value: 'money', label: '资金' },
  { value: 'breadth', label: '宽度' },
];

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

/** 右侧行业榜单：涨幅 / 跌幅 / 资金 / 宽度 四视角，点击行下钻成分股 */
export const RankPanel: React.FC<Props> = ({ data, onSelect }) => {
  const [tab, setTab] = useState<RankTab>('gain');

  const { rows, maxAbsPct, maxTurnover } = useMemo(() => {
    const list = [...data];
    if (tab === 'gain') list.sort((a, b) => b.pct - a.pct);
    else if (tab === 'lose') list.sort((a, b) => a.pct - b.pct);
    else if (tab === 'money') list.sort((a, b) => b.turnover_yi - a.turnover_yi);
    else list.sort((a, b) => upRatioOf(b) - upRatioOf(a));
    return {
      rows: list,
      maxAbsPct: Math.max(0.5, ...data.map((x) => Math.abs(x.pct))),
      maxTurnover: Math.max(0.01, ...data.map((x) => x.turnover_yi)),
    };
  }, [data, tab]);

  return (
    <div className="flex h-full min-h-0 flex-col gap-2.5">
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-100 pb-2.5">
        <div>
          <h3 className="text-sm font-black text-slate-800">行业排行</h3>
          <p className="text-[11px] text-slate-400">点击任意行下钻成分股</p>
        </div>
        <div className="flex items-center rounded-full border border-slate-200/80 bg-slate-100/80 p-0.5">
          {TABS.map((t) => {
            const active = t.value === tab;
            return (
              <button
                key={t.value}
                type="button"
                onClick={() => setTab(t.value)}
                className={`rounded-full px-2.5 py-1 text-[11px] font-bold transition-colors ${
                  active ? 'bg-white text-indigo-600 shadow-sm ring-1 ring-slate-200/70' : 'text-slate-500 hover:text-slate-700'
                }`}
              >
                {t.label}
              </button>
            );
          })}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto pr-1 custom-scrollbar space-y-1">
        {rows.map((x, idx) => {
          const ratio = upRatioOf(x);
          const barPct =
            tab === 'money'
              ? (x.turnover_yi / maxTurnover) * 100
              : tab === 'breadth'
                ? ratio * 100
                : (Math.abs(x.pct) / maxAbsPct) * 100;
          const barCls =
            tab === 'money'
              ? 'bg-indigo-500'
              : tab === 'breadth'
                ? ratio >= 0.5
                  ? 'bg-red-500'
                  : 'bg-emerald-500'
                : x.pct >= 0
                  ? 'bg-red-500'
                  : 'bg-emerald-500';
          return (
            <button
              key={x.code}
              type="button"
              onClick={() => onSelect?.(x.code)}
              className="w-full rounded-lg border border-transparent px-2.5 py-2 text-left transition-colors hover:border-slate-200/80 hover:bg-slate-50"
            >
              <div className="flex items-center justify-between gap-2 text-xs">
                <div className="flex min-w-0 items-center gap-2">
                  <span className="w-5 font-mono text-[11px] font-bold text-slate-400">
                    {String(idx + 1).padStart(2, '0')}
                  </span>
                  <span className="truncate font-bold text-slate-800">{x.name}</span>
                </div>
                <div className="flex shrink-0 items-center gap-2 font-mono">
                  {tab === 'money' ? (
                    <span className="font-bold text-slate-800">{x.turnover_yi.toFixed(1)} 亿</span>
                  ) : tab === 'breadth' ? (
                    <span className={`font-bold ${ratio >= 0.5 ? 'text-red-600' : 'text-emerald-600'}`}>
                      {(ratio * 100).toFixed(0)}%
                    </span>
                  ) : (
                    <span className={`font-bold ${pctTextClass(x.pct)}`}>{fmtPct(x.pct)}</span>
                  )}
                </div>
              </div>
              <div className="mt-1.5 flex items-center gap-2 pl-7">
                <div className="h-1 flex-1 overflow-hidden rounded-full bg-slate-100">
                  <div className={`h-full rounded-full ${barCls}`} style={{ width: `${Math.max(3, barPct)}%` }} />
                </div>
                <span className="font-mono text-[10px] text-slate-400 shrink-0">
                  {x.up}涨/{x.down}跌
                </span>
              </div>
            </button>
          );
        })}
      </div>
    </div>
  );
};
