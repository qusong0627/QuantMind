import React, { useMemo } from 'react';
import { breadthColor, breadthTextColor, pctColor, pctTextColor } from './heat';
import { upRatioOf, type ColorMetric, type LiveIndustry, type WallSort } from './types';

interface Props {
  data: LiveIndustry[];
  selectedCode?: string | null;
  onSelect?: (code: string) => void;
  colorMetric?: ColorMetric;
  sortBy?: WallSort;
}

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

/** 行业热力墙：90 类一屏铺开，每格含行业名 + 涨跌幅 + 内部涨/平/跌宽度条 */
export const HeatWall: React.FC<Props> = ({
  data,
  selectedCode,
  onSelect,
  colorMetric = 'pct',
  sortBy = 'pct',
}) => {
  const rows = useMemo(() => {
    const list = [...data];
    if (sortBy === 'pct') list.sort((a, b) => b.pct - a.pct);
    else if (sortBy === 'members') list.sort((a, b) => b.members - a.members);
    else list.sort((a, b) => b.turnover_yi - a.turnover_yi);
    return list;
  }, [data, sortBy]);

  if (rows.length === 0) {
    return (
      <div className="flex h-full w-full items-center justify-center rounded-xl border border-dashed border-slate-200 bg-slate-50/60 text-xs text-slate-400">
        暂无数据
      </div>
    );
  }

  return (
    <div className="h-full min-h-[380px] overflow-y-auto pr-1 custom-scrollbar">
      <div className="grid grid-cols-3 gap-1.5 sm:grid-cols-5 xl:grid-cols-10">
        {rows.map((x) => {
          const ratio = upRatioOf(x);
          const bg = colorMetric === 'breadth' ? breadthColor(ratio) : pctColor(x.pct);
          const fg = colorMetric === 'breadth' ? breadthTextColor(ratio) : pctTextColor(x.pct);
          const total = Math.max(1, x.up + x.flat + x.down);
          const selected = selectedCode === x.code;
          return (
            <button
              key={x.code}
              type="button"
              onClick={() => onSelect?.(x.code)}
              title={`${x.name} ${fmtPct(x.pct)} · ${x.turnover_yi.toFixed(2)} 亿 · 涨 ${x.up} / 平 ${x.flat} / 跌 ${x.down}`}
              style={{ backgroundColor: bg }}
              className={`flex flex-col items-center justify-center gap-0.5 rounded-lg border px-1 py-1.5 text-center transition-all hover:opacity-90 ${
                selected
                  ? 'border-indigo-600 ring-2 ring-indigo-500/40 ring-offset-1'
                  : 'border-white/80'
              }`}
            >
              <span className="w-full truncate text-[11px] font-bold leading-none" style={{ color: fg }}>
                {x.name}
              </span>
              <span className="font-mono text-[10px] font-extrabold leading-none" style={{ color: fg }}>
                {colorMetric === 'breadth' ? `${(ratio * 100).toFixed(0)}%` : fmtPct(x.pct)}
              </span>
              <span className="mt-0.5 flex h-1 w-full overflow-hidden rounded-full bg-white/80">
                <span className="h-full bg-red-500" style={{ width: `${(x.up / total) * 100}%` }} />
                <span className="h-full bg-slate-300" style={{ width: `${(x.flat / total) * 100}%` }} />
                <span className="h-full bg-emerald-500" style={{ width: `${(x.down / total) * 100}%` }} />
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
};
