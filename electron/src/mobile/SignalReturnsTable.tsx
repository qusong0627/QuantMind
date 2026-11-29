/** 推理收益（T+N 兑现）表格：每期信号日的 TopN 实际收益，横向可滑、首列吸左。
 *  口径与投研平台一致：T+1 开盘买入 → T+N 收盘卖出，对标沪深300 同窗口。 */

import React from 'react';
import { Card, Chip, SkeletonBlock } from './ui';
import { useSignalReturns, type SignalReturnRow } from './api';
import { errText } from './errors';

const pct = (v: number | null | undefined, digits = 2): string => {
  if (v == null || !Number.isFinite(v)) return '—';
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}%`;
};

const tone = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) || v === 0 ? 'text-slate-500' : v > 0 ? 'm-up' : 'm-down';

const md = (d: string): string => (d && d.length >= 8 ? `${d.slice(4, 6)}-${d.slice(6, 8)}` : d || '—');

const HeadCell: React.FC<{ children: React.ReactNode; className?: string }> = ({ children, className = '' }) => (
  <th className={`whitespace-nowrap px-2 py-1.5 text-right text-[10px] font-semibold text-slate-500 ${className}`}>
    {children}
  </th>
);

export const SignalReturnsTable: React.FC<{
  modelId: string;
  days?: number;
  topN?: number;
  title?: string;
  /** 首页紧凑版：只显示前 5 行 */
  compact?: boolean;
}> = ({ modelId, days, topN = 20, title = '推理收益 · T+N', compact = false }) => {
  // 回看跨度：缺省 = 模型一个训练周期（后端按 target_horizon_days）；可切 10/20/40 期
  const [span, setSpan] = React.useState<number | undefined>(days);
  const q = useSignalReturns(modelId, span, topN);
  const d = q.data;
  const rows = compact ? (d?.rows ?? []).slice(0, 5) : d?.rows ?? [];

  return (
    <Card
      title={title}
      extra={d ? `${d.exit} · 前 ${d.topN} 名 · ${d.rows.length} 期` : ''}
      padded={false}
    >
      {q.isLoading ? (
        <div className="space-y-2 px-4 py-3">
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
        </div>
      ) : q.isError ? (
        <div className="px-4 py-3 text-[12px] text-slate-500">{errText(q.error)}</div>
      ) : !d || (!d.rows.length && !d.pending.length) ? (
        <div className="px-4 py-3 text-[12px] text-slate-500">
          还没有可兑现的推理周期（需要先有推理，且行情走到 T+{d?.horizonDays ?? 'N'}）。
        </div>
      ) : (
        <>
          {!compact ? (
            <div className="m-scroll-x flex items-center gap-2 px-3 pb-1.5 pt-2">
              <span className="shrink-0 text-[10px] text-slate-400">回看</span>
              {[
                { v: undefined as number | undefined, label: '一个周期' },
                { v: 10, label: '10 期' },
                { v: 20, label: '20 期' },
                { v: 40, label: '40 期' },
              ].map((opt) => (
                <Chip
                  key={String(opt.v ?? 'cycle')}
                  active={(span ?? undefined) === opt.v}
                  onClick={() => setSpan(opt.v)}
                >
                  {opt.label}
                </Chip>
              ))}
            </div>
          ) : null}
          <div className="m-scroll-x">
            <table className="w-full min-w-[480px] border-collapse">
              <thead>
                <tr className="border-b border-slate-100 bg-slate-50/70">
                  <th className="sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5 text-left text-[10px] font-semibold text-slate-500">
                    信号日 / 区间
                  </th>
                  <HeadCell>数量</HeadCell>
                  <HeadCell>平均</HeadCell>
                  <HeadCell>中位</HeadCell>
                  <HeadCell>胜率</HeadCell>
                  <HeadCell>沪深300</HeadCell>
                  <HeadCell className="pr-2.5">超额</HeadCell>
                </tr>
              </thead>
              <tbody>
                {/* 待兑现：压成一行，别占满屏 */}
                {!compact && d.pending.length ? (
                  <tr className="border-b border-slate-50">
                    <td className="sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5 text-left">
                      <span className="rounded bg-slate-100 px-1 py-0.5 text-[9px] text-slate-500">待兑现</span>
                    </td>
                    <td className="m-num whitespace-nowrap px-2 py-1.5 text-[10px] text-slate-400" colSpan={6}>
                      {d.pending.length} 期已推理、行情未走到 {d.exit}（最近 {d.pending[0]?.date.slice(5)}）
                    </td>
                  </tr>
                ) : null}
                {rows.map((r: SignalReturnRow) => (
                  <tr key={r.date} className="border-b border-slate-50 last:border-0">
                    <td className="sticky left-0 z-10 whitespace-nowrap bg-[var(--m-card)] px-2.5 py-1.5 text-left">
                      <span className="m-num block text-[11px] font-semibold leading-tight text-slate-700">
                        {r.date.slice(5)}
                      </span>
                      <span className="m-num block text-[9px] leading-tight text-slate-400">
                        {md(r.entryDate)}→{md(r.exitDate)}
                      </span>
                    </td>
                    <td className="m-num px-2 py-1.5 text-right text-[10px] text-slate-500">{r.count}</td>
                    <td className={`m-num px-2 py-1.5 text-right text-[11px] font-bold ${tone(r.avg)}`}>
                      {pct(r.avg)}
                    </td>
                    <td className={`m-num px-2 py-1.5 text-right text-[10.5px] ${tone(r.median)}`}>
                      {pct(r.median)}
                    </td>
                    <td className="m-num px-2 py-1.5 text-right text-[10.5px] text-slate-600">
                      {r.winRate == null ? '—' : `${Math.round(r.winRate * 100)}%`}
                    </td>
                    <td className={`m-num px-2 py-1.5 text-right text-[10.5px] ${tone(r.benchmark)}`}>
                      {pct(r.benchmark)}
                    </td>
                    <td className={`m-num px-2 py-1.5 pr-2.5 text-right text-[11px] font-bold ${tone(r.excess)}`}>
                      {pct(r.excess)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex items-center justify-between gap-2 px-3 py-1.5 text-[10px] text-slate-400">
            <span className="truncate">
              前 {d.topN} 名等权 · {d.entry}→{d.exit}
            </span>
            <span className="shrink-0">红涨绿跌 · 可左右滑动</span>
          </div>
        </>
      )}
    </Card>
  );
};
