import React, { useMemo, useState } from 'react';
import { ArrowLeft, Search } from 'lucide-react';
import { pctTextClass } from './heat';
import { upRatioOf, type LiveDetailStock, type LiveIndustry } from './types';

interface Props {
  industry: LiveIndustry;
  stocks: LiveDetailStock[];
  loading: boolean;
  onBack: () => void;
}

type StockSort = 'amount' | 'gain' | 'lose';

const SORT_OPTIONS: Array<{ value: StockSort; label: string }> = [
  { value: 'amount', label: '成交额' },
  { value: 'gain', label: '涨幅' },
  { value: 'lose', label: '跌幅' },
];

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

/** 右侧行业下钻面板：概览 + 内部宽度 + 成分股明细 */
export const IndustryDetailPanel: React.FC<Props> = ({ industry, stocks, loading, onBack }) => {
  const [sort, setSort] = useState<StockSort>('amount');
  const [query, setQuery] = useState('');

  const rows = useMemo(() => {
    const q = query.trim().toLowerCase();
    const filtered = q
      ? stocks.filter((s) => s.name.toLowerCase().includes(q) || s.symbol.toLowerCase().includes(q))
      : stocks;
    const list = [...filtered];
    if (sort === 'amount') list.sort((a, b) => b.amount_yi - a.amount_yi);
    else if (sort === 'gain') list.sort((a, b) => b.pct - a.pct);
    else list.sort((a, b) => a.pct - b.pct);
    return list;
  }, [stocks, sort, query]);

  const total = Math.max(1, industry.up + industry.flat + industry.down);
  const ratio = upRatioOf(industry);

  return (
    <div className="flex h-full min-h-0 flex-col gap-2.5">
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-100 pb-2.5">
        <button
          type="button"
          onClick={onBack}
          className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-white px-3 py-1 text-[11px] font-bold text-slate-600 transition-colors hover:border-[#007aff]/25 hover:text-[#007aff]"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          返回榜单
        </button>
        <span className="font-mono text-[10px] font-bold text-slate-400">Esc 退出</span>
      </div>

      <div className="shrink-0 rounded-xl border border-slate-200/70 bg-slate-50/70 p-3">
        <div className="flex items-baseline justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <h3 className="truncate text-base font-black text-slate-800">{industry.name}</h3>
            <span className="rounded-md border border-slate-200/70 bg-[#f2f2f7] px-1.5 py-0.5 font-mono text-[10px] font-bold text-[#007aff]">
              {industry.code}
            </span>
          </div>
          <span className={`font-mono text-base font-black ${pctTextClass(industry.pct)}`}>
            {fmtPct(industry.pct)}
          </span>
        </div>
        <div className="mt-2 flex items-center justify-between text-[11px] font-mono text-slate-500">
          <span>成交 {industry.turnover_yi.toFixed(2)} 亿</span>
          <span>上涨占比 {(ratio * 100).toFixed(0)}%</span>
          <span>
            {industry.covered}/{industry.members} 只
          </span>
        </div>
        <div className="mt-1.5 flex h-1.5 w-full overflow-hidden rounded-full bg-slate-200/80">
          <div className="h-full bg-red-500" style={{ width: `${(industry.up / total) * 100}%` }} />
          <div className="h-full bg-slate-300" style={{ width: `${(industry.flat / total) * 100}%` }} />
          <div className="h-full bg-emerald-500" style={{ width: `${(industry.down / total) * 100}%` }} />
        </div>
      </div>

      <div className="flex shrink-0 items-center justify-between gap-2">
        <div className="relative flex-1">
          <Search className="absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜代码 / 名称"
            className="w-full rounded-full border border-slate-200 bg-white py-1 pl-8 pr-3 text-xs text-slate-700 placeholder-slate-400 outline-none focus:border-[#007aff]/30"
          />
        </div>
        <div className="flex items-center rounded-full border border-slate-200/80 bg-slate-100/80 p-0.5 shrink-0">
          {SORT_OPTIONS.map((o) => (
            <button
              key={o.value}
              type="button"
              onClick={() => setSort(o.value)}
              className={`rounded-full px-2.5 py-1 text-[11px] font-bold transition-colors ${
                sort === o.value
                  ? 'bg-white text-[#007aff] shadow-sm ring-1 ring-slate-200/70'
                  : 'text-slate-500 hover:text-slate-700'
              }`}
            >
              {o.label}
            </button>
          ))}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto pr-1 custom-scrollbar">
        {loading && stocks.length === 0 ? (
          <div className="py-12 text-center text-xs text-slate-400">加载成分股…</div>
        ) : rows.length === 0 ? (
          <div className="py-12 text-center text-xs text-slate-400">暂无匹配股票</div>
        ) : (
          <div className="divide-y divide-slate-100">
            {rows.map((s) => (
              <div key={s.symbol} className="flex items-center justify-between gap-2 px-1 py-2 text-xs">
                <div className="min-w-0">
                  <div className="truncate font-bold text-slate-800">{s.name}</div>
                  <div className="font-mono text-[10px] text-slate-400">{s.symbol}</div>
                </div>
                <div className="flex items-center gap-3 font-mono shrink-0">
                  <div className="text-right">
                    <div className="font-bold text-slate-700">{s.price.toFixed(2)}</div>
                    <div className="text-[10px] text-slate-400">{s.amount_yi.toFixed(2)} 亿</div>
                  </div>
                  <span className={`w-16 text-right font-black ${pctTextClass(s.pct)}`}>
                    {fmtPct(s.pct)}
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};
