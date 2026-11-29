/** 测试集实盘力（模型详情「训练指标」下面）：监控线判定 + TopN 收益柱状图 + 十分位柱状图。
 *  数据源：`/api/v1/models/{id}/signal-eval`（滚动 3 个月、T+1 开盘买 → T+N 收盘卖、含双边成本）。
 *  报表里收益类字段是**小数**（0.023 = 2.3%），IC 类保持小数原样。 */

import React from 'react';
import { Card, PrimaryButton, SkeletonBlock } from './ui';
import { BarChart, MiniBar } from './charts';
import { useRefreshSignalEval, useSignalEval } from './api';
import { errText } from './errors';
import { TopNStrictTable } from './TopNStrictTable';

const pctOf = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v * 100).toFixed(digits)}%`;

const tone = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) || v === 0 ? 'text-slate-500' : v > 0 ? 'm-up' : 'm-down';

const PassChip: React.FC<{ ok: boolean; label: string }> = ({ ok, label }) => (
  <span
    className={`rounded px-1.5 py-0.5 text-[9.5px] font-bold ${
      ok ? 'bg-emerald-50 text-emerald-600' : 'bg-rose-50 text-rose-600'
    }`}
  >
    {label} {ok ? '✓' : '✗'}
  </span>
);

const Stat: React.FC<{ label: string; value: React.ReactNode; tone?: string }> = ({ label, value, tone: t }) => (
  <div className="min-w-0">
    <div className="truncate text-[10px] text-slate-400">{label}</div>
    <div className={`m-num truncate text-[13px] font-bold ${t ?? 'text-slate-800'}`}>{value}</div>
  </div>
);

export const SignalEvalPanel: React.FC<{ modelId: string }> = ({ modelId }) => {
  const q = useSignalEval(modelId);
  const refresh = useRefreshSignalEval(modelId);
  const d = q.data;
  const status = d?.status ?? 'missing';
  const running = status === 'running';
  // 重算期间后端会带出上一次结果（cached_report）：继续显示旧报告，不清空页面
  const report = d?.report ?? (running ? d?.cachedReport ?? null : null);

  const header = report?.window
    ? `${report.window.start} ~ ${report.window.end} · T+${report.window.horizon}`
    : '';

  return (
    <Card title="测试集实盘力" extra={header} padded={false}>
      {q.isLoading ? (
        <div className="space-y-2 px-4 py-3">
          <SkeletonBlock h={20} />
          <SkeletonBlock h={100} />
        </div>
      ) : q.isError ? (
        <div className="px-4 py-3 text-[12px] text-slate-500">{errText(q.error)}</div>
      ) : status === 'running' && !report ? (
        <div className="space-y-2 px-4 py-3">
          <div className="flex items-center justify-between text-[12px] text-slate-700">
            <span>{d?.step || '计算中…'}</span>
            <span className="m-num">{Math.round(d?.progress ?? 0)}%</span>
          </div>
          <MiniBar value={d?.progress ?? 0} max={100} tone="accent" />
          {d?.message ? <div className="text-[10px] text-slate-400">{d.message}</div> : null}
        </div>
      ) : status === 'unavailable' ? (
        <div className="px-4 py-3 text-[12px] text-slate-500">{d?.reason || '本市场暂不支持测试集实盘力'}</div>
      ) : status === 'missing' || !report ? (
        <div className="space-y-2 px-4 py-3">
          <div className="text-[12px] text-slate-500">
            {d?.reason || '还没有生成过统计'}。计算需要推理结果与行情（滚动近 3 个月）。
          </div>
          <PrimaryButton onClick={() => refresh.mutate()} loading={refresh.isPending}>
            计算测试集实盘力
          </PrimaryButton>
        </div>
      ) : (
        (() => {
          const m = report.metrics ?? {};
          const raw = m.rank_ic ?? {};
          const neutral = m.neutral_ic ?? {};
          const quant = m.quantiles ?? {};
          const stab = m.stability ?? {};
          const topn: any[] = Array.isArray(report.topn) ? report.topn : [];
          const verdict = report.verdict ?? {};
          const buckets: number[] = Array.isArray(quant.buckets) ? quant.buckets : [];
          const top20 = topn.find((r) => r.n === 20) ?? {};
          return (
            <div className="px-4 py-3">
              {status === 'stale' ? (
                <div className="mb-2 flex items-center justify-between gap-2 rounded-lg bg-amber-50 px-2.5 py-1.5 text-[10.5px] text-amber-700">
                  <span className="truncate">{d?.reason || '推理或行情已更新，建议重算'}</span>
                  <button
                    type="button"
                    onClick={() => refresh.mutate()}
                    disabled={refresh.isPending}
                    className="shrink-0 font-bold text-amber-800 underline disabled:opacity-50"
                  >
                    重算
                  </button>
                </div>
              ) : null}

              {running ? (
                <div className="mb-2 rounded-lg bg-indigo-50 px-2.5 py-1.5 text-[10.5px] text-indigo-700">
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate">
                      重算中 · {d?.step || '…'}
                      {d?.message ? ` · ${d.message}` : ''} · 先显示上次结果
                    </span>
                    <span className="m-num shrink-0 font-bold">{Math.round(d?.progress ?? 0)}%</span>
                  </div>
                  <div className="mt-1">
                    <MiniBar value={d?.progress ?? 0} max={100} tone="accent" />
                  </div>
                </div>
              ) : null}

              {/* 监控线判定 */}
              <div className="flex flex-wrap items-center gap-1">
                <PassChip ok={Boolean(verdict.ranking_pass)} label="排序" />
                <PassChip ok={Boolean(verdict.neutral_pass)} label="中性" />
                <PassChip ok={Boolean(verdict.decile_pass)} label="十分位" />
                <PassChip ok={Boolean(verdict.long_pass)} label="长多" />
                <PassChip ok={Boolean(verdict.stability_pass)} label="稳定" />
              </div>
              <div className="mt-1.5 text-[11px] leading-relaxed text-slate-600">{verdict.summary || '—'}</div>

              {/* 核心指标 */}
              <div className="mt-2 grid grid-cols-3 gap-x-2 gap-y-2 border-t border-slate-100 pt-2">
                <Stat
                  label="RankIC 均值"
                  value={raw.mean == null ? '—' : Number(raw.mean).toFixed(4)}
                  tone={tone(raw.mean)}
                />
                <Stat label="HAC t" value={raw.hac_t == null ? '—' : Number(raw.hac_t).toFixed(2)} />
                <Stat
                  label="中性 IC"
                  value={neutral.mean == null ? '—' : Number(neutral.mean).toFixed(4)}
                  tone={tone(neutral.mean)}
                />
                <Stat
                  label="十分位单调性"
                  value={quant.monotonicity == null ? '—' : Number(quant.monotonicity).toFixed(2)}
                />
                <Stat
                  label="Top20 超额"
                  value={pctOf(top20.excess)}
                  tone={tone(top20.excess)}
                />
                <Stat
                  label="Top20 夏普"
                  value={top20.sharpe == null ? '—' : Number(top20.sharpe).toFixed(2)}
                />
              </div>

              {/* TopN 长多（可执行口径）· 严格实盘：电脑端同款列，放不下横滑 */}
              {topn.length ? (
                <>
                  <div className="mb-1 mt-3 text-[11px] font-semibold text-slate-600">
                    TopN 长多（可执行口径）· 严格实盘
                  </div>
                  <TopNStrictTable rows={topn} execution={report.execution} />
                </>
              ) : null}

              {/* 十分位收益 */}
              {buckets.length ? (
                <>
                  <div className="mb-1 mt-3 text-[11px] font-semibold text-slate-600">
                    十分位平均收益（Q1 低分 → Q{buckets.length} 高分）
                  </div>
                  <BarChart
                    groups={buckets.map((b, i) => ({
                      label: `Q${i + 1}`,
                      bars: [{ value: b == null || !Number.isFinite(b) ? null : b * 100 }],
                    }))}
                    height={130}
                    format={(v) => `${v > 0 ? '+' : ''}${v.toFixed(1)}%`}
                  />
                  <div className="mt-0.5 text-[10px] text-slate-400">
                    价差 Q10−Q1 {pctOf(quant.spread_mean)} · t={quant.spread_t == null ? '—' : Number(quant.spread_t).toFixed(2)}
                    · 秩自相关 {stab.rank_autocorr_daily == null ? '—' : Number(stab.rank_autocorr_daily).toFixed(2)}
                  </div>
                </>
              ) : null}

              <div className="mt-2 text-[10px] leading-relaxed text-slate-400">
                口径：{report.execution?.entry || 'T+1 开盘'}买 → {report.execution?.exit || 'T+N 收盘'}卖，
                双边成本 {report.execution?.cost_bps_per_side ?? '—'}bp；涨停买不进剔除、ST 剔除。
                {report.computed_at ? ` 计算于 ${report.computed_at}` : ''}
              </div>
            </div>
          );
        })()
      )}
    </Card>
  );
};
