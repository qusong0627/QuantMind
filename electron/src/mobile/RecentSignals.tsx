/** 推理信号 · 最近 N 个交易日（默认 5 天）分数 + 排名并排。
 *
 * 口径：每天取前 top 只（后端直读 pred.parquet 分片），同一只票按 symbol 横向对齐；
 * 某天不在前 top 里显示「—」（不代表没分数，只是没进当日榜单）。分数是模型原始输出，
 * 不做涨跌染色——展示面只表达"位置/分数"，不写买卖。
 *
 * 列序：**左旧右新**（最新一天在最右列并高亮），日期不够时右侧对齐。
 */

import React from 'react';
import { Card, SkeletonBlock } from './ui';
import { useSignalHistory } from './api';
import { errText } from './errors';

const WD = ['日', '一', '二', '三', '四', '五', '六'];

const md = (iso: string): string => (iso ? iso.slice(5, 10) : '—');
const weekday = (iso: string): string => {
  const d = new Date(`${iso}T00:00:00`);
  return Number.isNaN(d.getTime()) ? '' : `周${WD[d.getDay()]}`;
};

const score3 = (v: number | undefined): string =>
  v === undefined || v === null || !Number.isFinite(v) ? '—' : v.toFixed(3);

/** 每天的分数 + 排名（同日同 symbol 在 top 里才有） */
interface Cell {
  score: number;
  rank: number;
}

export const RecentSignals: React.FC<{
  modelId: string;
  /** 截止数据日 YYYY-MM-DD；缺省=最新 */
  endDate?: string;
  top?: number;
  days?: number;
  title?: string;
}> = ({ modelId, endDate = '', top = 20, days = 5, title = '推理信号 · 最近 5 天' }) => {
  const q = useSignalHistory(modelId, days, top, endDate);
  const newestFirst = q.data?.days ?? [];
  // 展示顺序：左旧右新；日期不够时右边对齐（最新永远在最右列）
  const ordered = [...newestFirst].reverse();
  const offset = Math.max(0, days - ordered.length);
  const dayAt = (i: number) => (i >= offset ? ordered[i - offset] : undefined);
  const maps = Array.from({ length: days }, (_, i) => {
    const d = dayAt(i);
    return d ? new Map(d.top.map((x) => [x.symbol, { score: x.score, rank: x.rank }])) : undefined;
  });
  const latest = ordered[ordered.length - 1];
  const rows = latest?.top ?? [];

  // 每列的最大绝对分：把分数映射成底色深浅（红=正分、绿=负分，越深越强）
  const maxAbs = maps.map((m) => {
    let mx = 0;
    rows.forEach((r) => {
      const c = m?.get(r.symbol);
      if (c) mx = Math.max(mx, Math.abs(c.score));
    });
    return mx || 1;
  });

  // 注意：这是 inline style 的 gridTemplateColumns，必须用真空格——
  // 写成 Tailwind 类时才用下划线占位，混用会让浏览器整条作废（表现为数字竖着堆）。
  const cols = `minmax(0, 1fr) repeat(${days}, 2.72rem)`;

  return (
    <Card
      title={title}
      extra={
        latest
          ? `${latest.total.toLocaleString()} 只 · 均分 ${latest.avgScore == null ? '—' : latest.avgScore.toFixed(3)}`
          : ''
      }
      padded={false}
    >
      {q.isLoading ? (
        <div className="space-y-2 px-4 py-3">
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
          <SkeletonBlock h={16} />
        </div>
      ) : q.isError ? (
        <div className="px-4 py-3 text-[12px] text-slate-500">{errText(q.error)}</div>
      ) : !newestFirst.length ? (
        <div className="px-4 py-3 text-[12px] text-slate-500">
          没有可读的推理结果（pred.parquet 未覆盖该日期）。
        </div>
      ) : (
        <>
          {/* 表头：标的 + 各数据日（左旧右新，最新在最后一列高亮） */}
          <div
            className="grid items-center gap-x-1 border-b border-slate-100 bg-slate-50/70 px-3 py-1.5 text-[10px] text-slate-500"
            style={{ gridTemplateColumns: cols }}
          >
            <span>标的</span>
            {Array.from({ length: days }).map((_, i) => {
              const d = dayAt(i);
              const isLatest = i === days - 1;
              return (
                <span
                  key={i}
                  className={`m-num text-right ${isLatest ? 'font-bold text-slate-700' : ''}`}
                >
                  {d ? md(d.date) : '—'}
                </span>
              );
            })}
          </div>

          <div className="divide-y divide-slate-100">
            {rows.map((r) => (
              <div
                key={r.symbol}
                className="grid items-center gap-x-1 px-3 py-[5px]"
                style={{ gridTemplateColumns: cols }}
              >
                <span className="flex min-w-0 items-center gap-1">
                  <span className="truncate text-[12px] font-semibold leading-tight text-slate-800">
                    {r.name || r.symbol}
                  </span>
                  {r.industry ? (
                    <span className="max-w-[5.2em] shrink-0 truncate rounded bg-slate-100 px-[3px] text-[8px] leading-[1.7] text-slate-500">
                      {r.industry}
                    </span>
                  ) : null}
                </span>
                {Array.from({ length: days }).map((_, i) => {
                  const c: Cell | undefined = maps[i]?.get(r.symbol);
                  const isLatest = i === days - 1;
                  const strength = c ? Math.min(1, Math.abs(c.score) / maxAbs[i]) : 0;
                  const bg = c
                    ? c.score > 0
                      ? `rgba(225,29,72,${(0.05 + 0.22 * strength).toFixed(3)})`
                      : c.score < 0
                        ? `rgba(16,185,129,${(0.05 + 0.22 * strength).toFixed(3)})`
                        : undefined
                    : undefined;
                  return (
                    <span key={i} className="m-num whitespace-nowrap text-right leading-tight">
                      <span
                        className={`inline-block rounded-[3px] px-[3px] py-[1px] text-[9.5px] ${
                          c === undefined
                            ? 'text-slate-300'
                            : c.score > 0
                              ? `m-up ${isLatest ? 'font-bold' : ''}`
                              : c.score < 0
                                ? `m-down ${isLatest ? 'font-bold' : ''}`
                                : 'text-slate-500'
                        }`}
                        style={bg ? { background: bg } : undefined}
                      >
                        {score3(c?.score)}
                        {c !== undefined ? (
                          <span className="ml-0.5 text-[6.5px] font-normal text-slate-400">#{c.rank}</span>
                        ) : null}
                      </span>
                    </span>
                  );
                })}
              </div>
            ))}
          </div>

          <div className="flex items-center justify-between px-3 py-1.5 text-[10px] text-slate-400">
            <span>
              {weekday(latest.date)} · 前 {rows.length} 名（共 {latest.total.toLocaleString()} 只）
            </span>
            <span>红=正分 绿=负分 · 「—」= 未进前 {top}</span>
          </div>
        </>
      )}
    </Card>
  );
};
