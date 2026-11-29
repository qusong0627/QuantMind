/** 模拟盘 · 账户与持仓（移动端）
 *
 * 数据源：trade 服务 `/api/v1/simulation/mobile-summary`（复用 /account 的补算字段，
 * positions 字典摊平成按市值排序的列表，并补中文名）。盈亏染色按 A 股口径红涨绿跌。
 */

import React from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronLeft, RefreshCw, TrendingDown, TrendingUp } from 'lucide-react';
import { Card, EmptyState, ErrorState, SectionHeader, SkeletonBlock } from '../ui';
import { useSimSummary, type SimPosition } from '../api';
import { TradingHealthCard } from '../TradingHealthCard';
import { errText } from '../errors';
import { money, pct, signed, toneOf } from '../money';

const WD = ['日', '一', '二', '三', '四', '五', '六'];
const weekdayOf = (iso: string): string => {
  const d = new Date(`${iso}T00:00:00`);
  return Number.isNaN(d.getTime()) ? '' : `周${WD[d.getDay()]}`;
};

/** 账户卡的金额要「逐分对账」：不用万/亿缩写，带千分位两位小数 */
const yuan = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v)
    ? '—'
    : v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const signedYuan = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v)
    ? '—'
    : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toLocaleString('zh-CN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })}`;
/** 仓位这类「占比」不带正号 */
const plainPct = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(2)}%`;

const PositionRow: React.FC<{ p: SimPosition }> = ({ p }) => (
  <div className="flex items-center justify-between gap-2 border-b border-slate-100 px-4 py-2 last:border-0">
    <div className="min-w-0">
      <div className="truncate text-[13px] font-semibold text-slate-800">{p.name || p.symbol}</div>
      <div className="m-num truncate text-[10px] text-slate-400">
        {p.symbol} · {p.volume.toLocaleString('zh-CN')} 股 · 成本 {p.costPrice.toFixed(2)}
      </div>
    </div>
    <div className="shrink-0 text-right">
      <div className="m-num text-[12.5px] font-bold text-slate-900">
        现价 {p.price.toFixed(2)}
        <span className="ml-1 text-[10px] font-normal text-slate-400">市值 {money(p.marketValue)}</span>
      </div>
      <div className={`m-num text-[11px] font-semibold ${toneOf(p.pnlRatio)}`}>
        {signed(p.pnl)}（{pct(p.pnlRatio)}）
      </div>
    </div>
  </div>
);

const RankList: React.FC<{ title: string; rows: SimPosition[]; up: boolean }> = ({ title, rows, up }) => (
  <Card
    title={
      <span className="inline-flex items-center gap-1">
        {up ? <TrendingUp size={13} className="text-rose-500" /> : <TrendingDown size={13} className="text-emerald-500" />}
        {title}
      </span>
    }
    padded={false}
  >
    {!rows.length ? (
      <div className="px-4 py-2 text-[11px] text-slate-400">暂无</div>
    ) : (
      rows.map((p) => (
        <div key={p.symbol} className="flex items-center justify-between gap-2 px-3.5 py-1.5">
          <span className="min-w-0 truncate text-[12px] text-slate-700">{p.name || p.symbol}</span>
          <span className={`m-num shrink-0 text-[12px] font-bold ${toneOf(p.pnlRatio)}`}>{pct(p.pnlRatio)}</span>
        </div>
      ))
    )}
  </Card>
);

const SimAccountPage: React.FC = () => {
  const navigate = useNavigate();
  const q = useSimSummary(40);
  const d = q.data;

  return (
    <div className="m-page">
      <div className="flex items-center justify-between gap-2 px-1">
        <button
          type="button"
          onClick={() => navigate('/mine')}
          className="m-hit w-fit shrink-0 gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
        >
          <ChevronLeft size={14} /> 返回我的
        </button>
        <button
          type="button"
          aria-label="刷新"
          onClick={() => void q.refetch()}
          className="m-hit w-9 shrink-0 justify-center rounded-full border border-slate-200 bg-white text-slate-600"
        >
          <RefreshCw size={14} className={q.isFetching ? 'animate-spin' : ''} />
        </button>
      </div>

      <header className="px-1">
        <div className="text-[20px] font-black tracking-tight text-slate-900">模拟盘</div>
        <div className="mt-0.5 text-[11px] text-slate-500">A股 · 30 秒刷新 · 仅纸面撮合</div>
      </header>

      {q.isLoading ? (
        <Card>
          <SkeletonBlock h={56} />
        </Card>
      ) : q.isError ? (
        <Card>
          <ErrorState message={errText(q.error)} onRetry={() => void q.refetch()} />
        </Card>
      ) : !d ? null : !d.initialized ? (
        <Card>
          <EmptyState
            title="模拟账户还没初始化"
            hint="在桌面端「模拟盘 / 个人中心」重置为 100 万初始资金后再回来。"
          />
        </Card>
      ) : (
        <>
          <Card>
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="text-[10px] font-bold uppercase tracking-widest text-slate-400">
                  账户权益 · 总资产
                </div>
                <div className="m-num text-[30px] font-black leading-tight text-slate-900">
                  {yuan(d.totalAsset)}
                </div>
                <div className="mt-0.5 text-[10px] text-slate-400">
                  初始权益 / 收益计算基线{' '}
                  <b className="m-num text-slate-600">{yuan(d.initialEquity)}</b>
                </div>
              </div>
              <div className="w-24 shrink-0">
                <div className="text-right text-[9.5px] text-slate-400">仓位</div>
                <div className="m-num text-right text-[17px] font-black text-slate-900">
                  {plainPct(d.positionRatio)}
                </div>
                <div className="mt-1 h-1.5 rounded-full bg-slate-100">
                  <div
                    className="h-full rounded-full bg-indigo-500"
                    style={{
                      width: `${Math.max(0, Math.min(100, (d.positionRatio ?? 0) * 100))}%`,
                    }}
                  />
                </div>
                <div className="mt-0.5 text-right text-[9px] text-slate-400">
                  {d.positionCount} 只持仓
                </div>
              </div>
            </div>

            <div className="mt-3 grid grid-cols-2 gap-2">
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">累计总盈亏</div>
                <div className={`m-num truncate text-[14px] font-black ${toneOf(d.totalPnl)}`}>
                  {signedYuan(d.totalPnl)}
                </div>
                <div className={`m-num mt-0.5 text-[9.5px] font-semibold ${toneOf(d.totalReturnRatio)}`}>
                  {pct(d.totalReturnRatio)}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">今日盈亏</div>
                <div className={`m-num truncate text-[14px] font-black ${toneOf(d.todayPnl)}`}>
                  {signedYuan(d.todayPnl)}
                </div>
                <div className={`m-num mt-0.5 text-[9.5px] font-semibold ${toneOf(d.dailyReturnRatio)}`}>
                  {pct(d.dailyReturnRatio)}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">浮动盈亏</div>
                <div className={`m-num truncate text-[14px] font-black ${toneOf(d.floatingPnl)}`}>
                  {d.floatingPnl == null ? '—' : signedYuan(d.floatingPnl)}
                </div>
                <div
                  className={`m-num mt-0.5 text-[9.5px] font-semibold ${
                    d.floatingPnlRatio == null ? 'text-slate-400' : toneOf(d.floatingPnlRatio)
                  }`}
                >
                  {d.floatingPnlRatio == null ? '成本缺失，不估算' : pct(d.floatingPnlRatio)}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">持仓市值</div>
                <div className="m-num truncate text-[14px] font-black text-slate-800">
                  {yuan(d.marketValue)}
                </div>
                <div className="mt-0.5 text-[9.5px] text-slate-400">{d.positionCount} 只</div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">可用资金</div>
                <div className="m-num truncate text-[14px] font-black text-slate-800">{yuan(d.cash)}</div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">冻结</div>
                <div className="m-num truncate text-[14px] font-black text-slate-800">
                  {yuan(d.frozenCash)}
                </div>
              </div>
            </div>
          </Card>

          <TradingHealthCard market="CN" />

          <SectionHeader title="超额与调仓" />
          <Card padded={false}>
            <div className="px-4 py-3">
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-[11px] text-slate-500">超额收益（对基准）</span>
                <span className={`m-num text-[24px] font-black leading-none ${toneOf(d.excessReturnRatio)}`}>
                  {pct(d.excessReturnRatio)}
                </span>
              </div>
              <div className="mt-1 flex items-center justify-between text-[10.5px] text-slate-500">
                <span>
                  账户 <b className={`m-num ${toneOf(d.totalReturnRatio)}`}>{pct(d.totalReturnRatio)}</b>
                  <span className="mx-1 text-slate-300">|</span>
                  基准{' '}
                  <b className={`m-num ${toneOf(d.benchmark?.returnRatio)}`}>
                    {pct(d.benchmark?.returnRatio)}
                  </b>
                  {d.benchmark ? <span className="ml-1 text-slate-400">{d.benchmark.name}</span> : null}
                </span>
                <span className="m-num text-slate-400">
                  {d.inceptionDate ? d.inceptionDate.slice(5) : '—'}
                  {d.benchmark ? ` ~ ${d.benchmark.endDate.slice(5, 10)}` : ''}
                </span>
              </div>
              {d.benchmark == null ? (
                <div className="mt-1 text-[10px] text-slate-400">
                  基准数据不可得（本地缺 index_daily 或账户还没有日快照），超额暂不计算。
                </div>
              ) : null}
            </div>
            <div className="border-t border-slate-100 px-4 py-2.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] text-slate-500">下次调仓</span>
                {d.nextRebalance ? (
                  <span className="m-num text-[13px] font-bold text-slate-900">
                    {d.nextRebalance.date.slice(5)} {weekdayOf(d.nextRebalance.date)}{' '}
                    {d.nextRebalance.time}
                  </span>
                ) : (
                  <span className="text-[12px] text-slate-400">无活跃策略</span>
                )}
              </div>
              {d.nextRebalance ? (
                <div className="mt-0.5 text-[10px] text-slate-400">
                  {d.nextRebalance.strategy || '当前策略'}
                  {d.nextRebalance.phase === 'SELL' ? ' · 先卖后买' : ''}
                  {d.nextRebalance.scheduleType === 'interval'
                    ? ` · 每 ${d.nextRebalance.rebalanceDays} 个交易日`
                    : ''}
                </div>
              ) : (
                <div className="mt-0.5 text-[10px] text-slate-400">
                  在桌面端启动「模拟盘」策略后，这里显示下一次自动调仓时间。
                </div>
              )}
            </div>
          </Card>

          <SectionHeader title="持仓" extra={`按市值前 ${d.positions.length} / 共 ${d.positionTotal}`} />
          <Card padded={false}>
            {!d.positions.length ? (
              <EmptyState title="当前没有持仓" hint="策略下单后这里会显示每只票的成本、现价与浮盈亏。" />
            ) : (
              d.positions.map((p) => <PositionRow key={p.symbol} p={p} />)
            )}
          </Card>

          <div className="grid grid-cols-2 gap-2">
            <RankList title="盈利榜" rows={d.topGainers} up />
            <RankList title="亏损榜" rows={d.topLosers} up={false} />
          </div>

          <div className="px-1 text-[11px] leading-relaxed text-slate-500">
            模拟盘按收盘/盘中快照撮合，不产生真实委托；盈亏仅用于策略验证，不构成投资建议。
          </div>
        </>
      )}
    </div>
  );
};

export default SimAccountPage;
