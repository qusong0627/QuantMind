/** TopN 长多（可执行口径）· 严格实盘表：对齐电脑端「测试集实盘力 → TopN 长多」的列口径。
 *  收益 / 打分池超额 / 四大指数超额 / 风险 / 容量 五组；手机放不下 → 横向滑动，组合列吸左。
 *  纯展示组件：数据与状态由上层（SignalEvalPanel）统一取，避免同页重复请求。 */

import React from 'react';

const pct = (v: number | null | undefined, digits = 2): string => {
  if (v == null || !Number.isFinite(v)) return '—';
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v * 100).toFixed(digits)}%`;
};
const num = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : v.toFixed(digits);
const wan = (v: number | null | undefined): string => {
  if (v == null || !Number.isFinite(v)) return '—';
  const abs = Math.abs(v);
  if (abs >= 1e8) return `${(v / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${(v / 1e4).toFixed(0)}万`;
  return v.toFixed(0);
};
const tone = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) || v === 0 ? 'text-slate-500' : v > 0 ? 'm-up' : 'm-down';

const Th: React.FC<{ children: React.ReactNode; className?: string; title?: string }> = ({
  children,
  className = '',
  title,
}) => (
  <th
    title={title}
    className={`whitespace-nowrap px-2 py-1.5 text-right text-[9px] font-semibold text-slate-500 ${className}`}
  >
    {children}
  </th>
);

export const TopNStrictTable: React.FC<{
  rows: any[];
  execution?: Record<string, any>;
}> = ({ rows, execution }) => (
  <>
    <div className="m-scroll-x">
      <table className="w-full min-w-[860px] border-collapse">
        <thead>
          <tr className="border-b border-slate-100 bg-slate-50/70">
            <th className="sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5 text-left text-[9px] font-semibold text-slate-500">
              组合
            </th>
            <Th>近 3 月</Th>
            <Th title="相对同窗口打分池等权收益">超额·打分池</Th>
            <Th title="相对沪深300（open→open）">沪深300</Th>
            <Th title="相对上证指数">上证</Th>
            <Th title="相对深证成指">深证</Th>
            <Th title="相对中证1000">中证1000</Th>
            <Th title="持有期内最大回撤">回撤</Th>
            <Th>夏普</Th>
            <Th title="通过 ADV/涨停/ST 过滤后的平均持仓只数">持仓</Th>
            <Th className="pr-2.5" title="5% 参与率估算容量">
              容量5%
            </Th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.n} className="border-b border-slate-50 last:border-0">
              <td className="sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5">
                <span className="m-num rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-black text-slate-700">
                  Top{row.n}
                </span>
              </td>
              <td className={`m-num px-2 py-1.5 text-right text-[11px] font-bold ${tone(row.total_return)}`}>
                {pct(row.total_return)}
              </td>
              <td className="m-num px-2 py-1.5 text-right text-[10.5px]">
                <span className={tone(row.excess)}>{pct(row.excess)}</span>
                <span className="ml-1 text-[8px] text-slate-400">t {num(row.excess_t, 1)}</span>
              </td>
              <td className={`m-num px-2 py-1.5 text-right text-[10.5px] ${tone(row.excess_hs300)}`}>
                {pct(row.excess_hs300)}
              </td>
              <td className={`m-num px-2 py-1.5 text-right text-[10.5px] ${tone(row.excess_sse)}`}>
                {pct(row.excess_sse)}
              </td>
              <td className={`m-num px-2 py-1.5 text-right text-[10.5px] ${tone(row.excess_szse)}`}>
                {pct(row.excess_szse)}
              </td>
              <td className={`m-num px-2 py-1.5 text-right text-[10.5px] ${tone(row.excess_zz1000)}`}>
                {pct(row.excess_zz1000)}
              </td>
              <td className="m-num px-2 py-1.5 text-right text-[10.5px] text-slate-500">{pct(row.mdd)}</td>
              <td className="m-num px-2 py-1.5 text-right text-[10.5px] text-slate-600">{num(row.sharpe)}</td>
              <td className="m-num px-2 py-1.5 text-right text-[10.5px] text-slate-600">
                {num(row.avg_names, 1)}
              </td>
              <td className="m-num px-2 py-1.5 pr-2.5 text-right text-[10.5px] text-slate-600">
                {wan(row.capacity_p5)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    <div className="flex items-center justify-between gap-2 py-1.5 text-[10px] text-slate-400">
      <span className="truncate">
        {execution?.entry || 'T+1 开盘'}买 → {execution?.exit || 'T+N 收盘'}卖 · 双边{' '}
        {execution?.cost_bps_per_side ?? '—'}bp · 涨停买不进剔除 / ST 剔除
      </span>
      <span className="shrink-0">红涨绿跌 · 左右滑动</span>
    </div>
  </>
);
