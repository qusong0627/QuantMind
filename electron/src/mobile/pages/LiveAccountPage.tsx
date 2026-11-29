/** 实盘账户（手机端只读）：部署开启 ENABLE_REAL_TRADING 时从「我的」进入。
 *  数据来自券商快照 `/api/v1/real-trading/account`；手机端不下单、不改配置。 */

import React from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronLeft, Landmark, RefreshCw } from 'lucide-react';
import { Card, EmptyState, ErrorState, SectionHeader, SkeletonBlock } from '../ui';
import { useLiveAccount, useTradingFlags, type LivePosition } from '../api';
import { TradingHealthCard } from '../TradingHealthCard';
import { money, pct, signed, toneOf } from '../money';

/** 账户卡金额逐分对账：千分位两位小数（与桌面顶栏一致） */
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
const plainPct = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(2)}%`;

const PositionRow: React.FC<{ p: LivePosition }> = ({ p }) => (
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
        {p.pnl == null ? '—' : signed(p.pnl)}
        {p.pnlRatio != null ? `（${pct(p.pnlRatio)}）` : ''}
      </div>
    </div>
  </div>
);

const LiveAccountPage: React.FC = () => {
  const navigate = useNavigate();
  const flags = useTradingFlags();
  const liveOn = flags.data?.realTradingEnabled === true;
  const q = useLiveAccount(liveOn);
  const d = q.data;
  const ratio =
    d?.marketValue != null && d?.totalAsset != null && d.totalAsset > 0
      ? d.marketValue / d.totalAsset
      : null;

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
        <div className="text-[9px] font-black uppercase tracking-[0.22em] text-rose-500">Live Account</div>
        <div className="mt-0.5 text-[20px] font-black tracking-tight text-slate-900">实盘账户</div>
        <div className="mt-0.5 text-[11px] text-slate-500">只读 · 手机不下单 · 数据随券商快照刷新</div>
      </header>

      {flags.isLoading ? (
        <Card>
          <SkeletonBlock h={56} />
        </Card>
      ) : !liveOn ? (
        <Card>
          <EmptyState
            title="本部署未开启实盘交易"
            hint="后端 ENABLE_REAL_TRADING=false。开启流程见桌面端「实盘」栏目与部署文档。"
          />
        </Card>
      ) : q.isLoading ? (
        <Card>
          <div className="mb-2 text-[10.5px] text-slate-400">读取券商快照…（券商离线时约几秒）</div>
          <SkeletonBlock h={56} />
        </Card>
      ) : q.isError ? (
        <Card>
          <ErrorState
            message={d?.reason === 'forbidden' ? '没有实盘查看权限' : '实盘账户读取失败'}
            onRetry={() => void q.refetch()}
          />
        </Card>
      ) : !d?.available ? (
        <Card>
          <EmptyState
            title="实盘账户暂不可用"
            hint={
              d?.reason === 'unbound'
                ? '当前账户还没有绑定券商 / QMT 账户（在桌面端「实盘」栏目绑定）。'
                : '券商端还没有上报账户快照；确认 QMT / TDX 桥在线后再刷新。'
            }
          />
          <div className="mt-2 text-center text-[10px] text-slate-400">
            手机端只做展示，绑定与下单请回桌面端。
          </div>
        </Card>
      ) : d ? (
        <>
          <Card>
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="flex items-center gap-1 text-[10px] font-bold uppercase tracking-widest text-slate-400">
                  <Landmark size={11} /> 账户权益 · 总资产
                </div>
                <div className="m-num text-[30px] font-black leading-tight text-slate-900">
                  {yuan(d.totalAsset)}
                </div>
                <div className="mt-0.5 text-[10px] text-slate-400">
                  初始权益 <b className="m-num text-slate-600">{yuan(d.initialEquity)}</b>
                  <span className="mx-1 text-slate-300">·</span>
                  {d.isOnline === false ? (
                    <span className="text-amber-600">券商离线（显示最近快照）</span>
                  ) : (
                    <span className="text-emerald-600">在线快照</span>
                  )}
                </div>
              </div>
              <div className="w-24 shrink-0">
                <div className="text-right text-[9.5px] text-slate-400">仓位</div>
                <div className="m-num text-right text-[17px] font-black text-slate-900">{plainPct(ratio)}</div>
                <div className="mt-1 h-1.5 rounded-full bg-slate-100">
                  <div
                    className="h-full rounded-full bg-rose-500"
                    style={{ width: `${Math.max(0, Math.min(100, (ratio ?? 0) * 100))}%` }}
                  />
                </div>
                <div className="mt-0.5 text-right text-[9px] text-slate-400">{d.positionCount ?? 0} 只持仓</div>
              </div>
            </div>

            <div className="mt-3 grid grid-cols-2 gap-2">
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">今日盈亏</div>
                <div className={`m-num truncate text-[14px] font-black ${toneOf(d.todayPnl)}`}>
                  {signedYuan(d.todayPnl)}
                </div>
                <div className={`m-num mt-0.5 text-[9.5px] font-semibold ${toneOf(d.dailyReturnRatio)}`}>
                  {d.dailyReturnRatio != null ? pct(d.dailyReturnRatio) : '—'}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">累计总盈亏</div>
                <div className={`m-num truncate text-[14px] font-black ${toneOf(d.totalPnl)}`}>
                  {signedYuan(d.totalPnl)}
                </div>
                <div className={`m-num mt-0.5 text-[9.5px] font-semibold ${toneOf(d.totalReturnRatio)}`}>
                  {d.totalReturnRatio != null ? pct(d.totalReturnRatio) : '—'}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">浮动盈亏</div>
                <div className={`m-num truncate text-[14px] font-black ${toneOf(d.floatingPnl)}`}>
                  {signedYuan(d.floatingPnl)}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">持仓市值</div>
                <div className="m-num truncate text-[14px] font-black text-slate-800">
                  {yuan(d.marketValue)}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">可用资金</div>
                <div className="m-num truncate text-[14px] font-black text-slate-800">
                  {yuan(d.cash)}
                </div>
              </div>
              <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                <div className="text-[9.5px] text-slate-400">冻结</div>
                <div className="m-num truncate text-[14px] font-black text-slate-800">
                  {yuan(d.frozenCash)}
                </div>
              </div>
            </div>
            {d.updatedAt ? (
              <div className="mt-2 text-[9px] text-slate-400">快照时间 {d.updatedAt.slice(0, 19).replace('T', ' ')}</div>
            ) : null}
          </Card>

          <TradingHealthCard market="CN" />

          <SectionHeader title="持仓" extra={`共 ${d.positionCount ?? d.positions.length} 只`} />
          <Card padded={false}>
            {!d.positions.length ? (
              <EmptyState title="当前没有持仓" hint="券商快照里没有 volume > 0 的持仓。" />
            ) : (
              d.positions.map((p) => <PositionRow key={p.symbol} p={p} />)
            )}
          </Card>

          <div className="px-1 text-[11px] leading-relaxed text-slate-500">
            实盘展示只读：绑券商、启动/停止、下单与撤单都在桌面端完成。快照可能有延迟，以券商成交回报为准。
          </div>
        </>
      ) : null}
    </div>
  );
};

export default LiveAccountPage;
