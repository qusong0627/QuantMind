import React, { useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, Cpu, Database, MessageSquare, Moon, RefreshCw, Sun } from 'lucide-react';
import { Card, ErrorState, SectionHeader, SkeletonBlock } from '../ui';
import { BarChart, LineChart, MiniBar } from '../charts';
import { useBackfillJobs, useHoldingAlerts, useIndexQuotes, useModelSignals, useModels, useRegimeDigest, useSentimentDigest, useSimSummary, useSystemLoad, useTiming, useTradingFlags } from '../api';
import { money, pct, signed, toneOf } from '../money';
import { AlertRow } from '../AlertRow';
import { SignalReturnsTable } from '../SignalReturnsTable';
import { usePrefs, resolveTheme, setPrefs } from '../prefs';
import { errText, isUnauthorized } from '../errors';

const todayText = (): string => {
  const d = new Date();
  const wd = ['日', '一', '二', '三', '四', '五', '六'][d.getDay()];
  return `${d.getMonth() + 1} 月 ${d.getDate()} 日 · 周${wd}`;
};

const QuickTile: React.FC<{
  icon: React.ReactNode;
  label: string;
  hint: string;
  onClick: () => void;
}> = ({ icon, label, hint, onClick }) => (
  <button
    type="button"
    onClick={onClick}
    className="m-card flex flex-col items-start gap-1 px-3 py-3 text-left transition-transform duration-150 active:scale-[0.98]"
  >
    <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
      {icon}
    </span>
    <span className="text-[13px] font-bold text-slate-800">{label}</span>
    <span className="text-[11px] text-slate-500">{hint}</span>
  </button>
);

const QuoteModeNote: React.FC<{ mode?: 'realtime' | 'last_tick' | 'eod'; asOf?: string; fallback?: string }> = ({
  mode,
  asOf,
  fallback,
}) => {
  if (!mode) return <>—</>;
  const clock = asOf ? asOf.slice(11, 19) || asOf : '';
  if (mode === 'realtime') {
    return (
      <span className="inline-flex items-center gap-1 font-semibold text-slate-700">
        <span className="relative flex h-1.5 w-1.5" aria-hidden>
          <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-rose-500 opacity-60" />
          <span className="relative inline-flex h-1.5 w-1.5 rounded-full bg-rose-500" />
        </span>
        实时 {clock}
      </span>
    );
  }
  if (mode === 'last_tick') {
    const when = asOf ? asOf.slice(5, 16) : fallback || '';
    return (
      <span className="inline-flex items-center gap-1">
        <span className="h-1.5 w-1.5 rounded-full bg-slate-400" aria-hidden />
        收盘 {when}
      </span>
    );
  }
  return <>日线 {fallback ? fallback.slice(5) : ''}</>;
};

/** 资源占用条：绿=正常 / 黄=偏高 / 红=紧张；无数据时条与数值都空（不假填 0） */
const LoadMeter: React.FC<{
  label: string;
  pct: number | null | undefined;
  right: string;
  sub?: string;
}> = ({ label, pct, right, sub }) => {
  const v = pct == null ? null : Math.min(100, Math.max(0, pct));
  const tone =
    v == null ? 'bg-slate-200' : v >= 85 ? 'bg-rose-500' : v >= 60 ? 'bg-amber-500' : 'bg-emerald-500';
  return (
    <div>
      <div className="flex items-baseline justify-between gap-2">
        <span className="w-9 shrink-0 text-[11px] font-semibold text-slate-500">{label}</span>
        <span className="m-num truncate text-right text-[12px] font-bold text-slate-800">{right}</span>
      </div>
      <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-slate-100">
        <div
          className={`h-full rounded-full ${tone} transition-[width] duration-500`}
          style={{ width: `${v ?? 0}%` }}
        />
      </div>
      {sub ? <div className="mt-0.5 truncate text-[10px] text-slate-400">{sub}</div> : null}
    </div>
  );
};

const HomePage: React.FC = () => {
  const navigate = useNavigate();
  const prefs = usePrefs();
  const market = useIndexQuotes();
  const timing = useTiming();
  const load = useSystemLoad();
  const models = useModels();
  const jobs = useBackfillJobs();
  const defaultModel = useMemo(() => {
    const cn = (models.data ?? []).filter((m) => m.market === 'CN' && !m.isSystem);
    const pool = cn.length ? cn : (models.data ?? []).filter((m) => !m.isSystem);
    return [...pool].sort((a, b) => (b.lastPredDate || '').localeCompare(a.lastPredDate || ''))[0] ?? null;
  }, [models.data]);
  const runningJob = (jobs.data ?? []).find((j) => ['running', 'queued', 'pending'].includes(j.status.toLowerCase()));
  const regime = useRegimeDigest();
  const sentiment = useSentimentDigest();
  const sim = useSimSummary(5);
  const tradingFlags = useTradingFlags();
  const liveOn = tradingFlags.data?.realTradingEnabled === true;
  // 实盘开启后允许隐藏模拟持仓；实盘未开时模拟盘必须显示
  const simVisible = !liveOn || prefs.showSimulation;
  const alerts = useHoldingAlerts('active', 5);
  // 今日信号：默认模型 + 它的最近推理日，直读 pred.parquet（秒级）
  const topSignals = useModelSignals(defaultModel?.id ?? '', defaultModel?.lastPredDate ?? '', 5);

  const block = (id: keyof typeof prefs.homeBlocks) => prefs.homeBlocks[id] !== false;

  if (market.isError && isUnauthorized(market.error)) {
    return (
      <div className="m-page">
        <div className="m-card">
          <ErrorState
            message="登录已过期或未登录，请重新登录。"
            onRetry={() => navigate('/login')}
          />
        </div>
      </div>
    );
  }

  return (
    <div className="m-page">
      <header className="flex items-end justify-between px-1 pt-1">
        <div>
          <div className="text-[20px] font-black tracking-tight text-slate-900">QuantMind</div>
          <div className="mt-0.5 text-[11px] text-slate-500">{todayText()}</div>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            aria-label={resolveTheme(prefs) === 'dark' ? '切换到浅色' : '切换到深色'}
            onClick={() => setPrefs({ theme: resolveTheme(prefs) === 'dark' ? 'light' : 'dark' })}
            className="m-hit w-10 justify-center rounded-full border border-slate-200 bg-white text-slate-600"
          >
            {resolveTheme(prefs) === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
          </button>
          <button
            type="button"
            aria-label="刷新"
            onClick={() => {
              void market.refetch();
              void timing.refetch();
              void load.refetch();
            }}
            className="m-hit w-10 justify-center rounded-full border border-slate-200 bg-white text-slate-600"
          >
            <RefreshCw size={16} className={market.isFetching ? 'animate-spin' : ''} />
          </button>
        </div>
      </header>

      {block('index') && (
        <Card
          title="大盘"
          extra={
            <QuoteModeNote
              mode={market.data?.mode}
              asOf={market.data?.asOf}
              fallback={market.data?.indices[0]?.tradeDate}
            />
          }
        >
          {market.isLoading ? (
            <div className="grid grid-cols-2 gap-3">
              <SkeletonBlock h={44} />
              <SkeletonBlock h={44} />
              <SkeletonBlock h={44} />
              <SkeletonBlock h={44} />
            </div>
          ) : market.isError ? (
            <ErrorState message={errText(market.error)} onRetry={() => void market.refetch()} />
          ) : (
            <div className="grid grid-cols-2 gap-2">
              {(market.data?.indices ?? []).slice(0, 6).map((q) => {
                const up = q.changePct > 0;
                const flat = q.changePct === 0;
                const chip = flat
                  ? 'bg-slate-100 text-slate-500'
                  : up
                    ? 'bg-rose-50 text-rose-600'
                    : 'bg-emerald-50 text-emerald-600';
                return (
                  <div key={q.symbol} className="rounded-xl border border-slate-100 bg-slate-50/50 px-3 py-2">
                    <div className="flex items-baseline justify-between gap-2">
                      <span className="flex min-w-0 items-center gap-1 text-[11px] font-medium text-slate-500">
                        {q.source !== 'eod' ? (
                          <span
                            className={`h-1 w-1 shrink-0 rounded-full ${q.source === 'realtime' ? 'bg-rose-500' : 'bg-slate-400'}`}
                            aria-hidden
                          />
                        ) : null}
                        <span className="truncate">{q.name}</span>
                      </span>
                      <span className="m-num shrink-0 text-[15px] font-black text-slate-900">
                        {q.price ? q.price.toFixed(2) : '—'}
                      </span>
                    </div>
                    <div className="mt-1 flex items-center justify-between gap-2">
                      <span className={`m-num text-[11px] ${flat ? 'm-flat' : up ? 'm-up' : 'm-down'}`}>
                        {q.change > 0 ? '+' : q.change < 0 ? '−' : ''}
                        {Math.abs(q.change).toFixed(2)}
                      </span>
                      <span className={`rounded-md px-1.5 py-0.5 text-[11px] font-bold ${chip}`}>
                        {q.changePct > 0 ? '+' : q.changePct < 0 ? '−' : ''}
                        {Math.abs(q.changePct).toFixed(2)}%
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </Card>
      )}

      {block('stage') ? (
        <Card
          title="市场阶段 · 情绪"
          extra={regime.isError && sentiment.isError ? '暂不可用' : '六块雷达 / 大盘情绪 / 板块热力 ›'}
          onClick={() => navigate('/market')}
        >
          <div className="grid grid-cols-2 gap-3">
            <div className="min-w-0">
              <div className="text-[11px] text-slate-500">市场阶段</div>
              <div className="truncate text-[17px] font-black text-slate-900">
                {regime.data?.state || '—'}
              </div>
              <div className="m-num text-[11px] text-slate-500">
                分数 {regime.data?.score != null ? Math.round(regime.data.score) : '—'}
              </div>
            </div>
            <div className="min-w-0">
              <div className="text-[11px] text-slate-500">大盘情绪</div>
              <div className="truncate text-[17px] font-black text-slate-900">
                {sentiment.data?.zoneLabel || sentiment.data?.phase || '—'}
              </div>
              <div className="m-num text-[11px] text-slate-500">
                压力分 {sentiment.data?.score != null ? Math.round(sentiment.data.score) : '—'}
                {sentiment.data?.percentile != null
                  ? ` · 分位 ${Math.round(sentiment.data.percentile * 100)}%`
                  : ''}
              </div>
            </div>
          </div>

          {/* 五层打分（长期/中期/短期/当日/个股）：正红负绿 */}
          {regime.data?.layers?.length ? (
            <div className="mt-2">
              <div className="mb-0.5 text-[10px] text-slate-500">五层打分（-2 ~ +2）</div>
              <BarChart
                groups={regime.data.layers.map((l) => ({
                  label: l.label,
                  bars: [{ value: l.score }],
                }))}
                height={96}
                format={(v) => v.toFixed(0)}
              />
            </div>
          ) : null}

          {/* 情绪压力历史（近 250 个交易日，越高越承压） */}
          {(sentiment.data?.stressHistory?.length ?? 0) > 2 ? (
            <div className="mt-2">
              <div className="mb-0.5 flex items-center justify-between text-[10px] text-slate-500">
                <span>情绪压力 · 近 {sentiment.data?.stressHistory.length} 日</span>
                <span className="m-num">当前 {sentiment.data?.score != null ? sentiment.data.score.toFixed(1) : '—'}</span>
              </div>
              <LineChart
                x={(sentiment.data?.stressHistory ?? []).map((h) => h.date)}
                series={[
                  {
                    name: '情绪压力',
                    values: (sentiment.data?.stressHistory ?? []).map((h) => h.stress),
                    color: '#f59e0b',
                    area: true,
                  },
                ]}
                height={104}
                format={(v) => v.toFixed(0)}
              />
            </div>
          ) : null}

          <div className="mt-2 line-clamp-2 text-[11px] leading-relaxed text-slate-500">
            {regime.data?.oneLiner || sentiment.data?.detail || sentiment.data?.phase || '—'}
          </div>
        </Card>
      ) : null}

      {block('timing') && (
        <Card
          title="机构择时"
          extra={timing.data?.asOf ? `信号日 ${timing.data.asOf}` : '影子盘'}
          onClick={() => navigate('/inference')}
        >
          {timing.isLoading ? (
            <SkeletonBlock h={56} />
          ) : !timing.data ? (
            <div className="text-[12px] text-slate-500">快照尚未生成（盘后自动计算）</div>
          ) : (
            <div>
              <div className="flex items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="flex items-baseline gap-2">
                    <span className="m-num text-[30px] font-black leading-none text-slate-900">
                      {Math.round((timing.data.exposure ?? 0) * 100)}%
                    </span>
                    <span className="rounded-full bg-indigo-50 px-2 py-0.5 text-[11px] font-bold text-indigo-700">
                      {timing.data.label}
                    </span>
                  </div>
                  <div className="mt-1.5 flex gap-3 text-[11px] text-slate-500">
                    <span>
                      TFT z <b className="m-num text-slate-700">{timing.data.tftZ?.toFixed(2) ?? '—'}</b>
                    </span>
                    <span>
                      MLP z <b className="m-num text-slate-700">{timing.data.mlpZ?.toFixed(2) ?? '—'}</b>
                    </span>
                    <span>
                      Sharpe <b className="m-num text-slate-700">{timing.data.sharpe?.toFixed(2) ?? '—'}</b>
                    </span>
                  </div>
                </div>
                {timing.data.ann != null ? (
                  <div className="shrink-0 text-right">
                    <div className="text-[10px] text-slate-400">年化</div>
                    <div className={`m-num text-[13px] font-bold ${timing.data.ann >= 0 ? 'm-up' : 'm-down'}`}>
                      {(timing.data.ann * 100).toFixed(1)}%
                    </div>
                  </div>
                ) : null}
              </div>

              {/* 净值曲线：策略 vs 买入持有（首日=100） */}
              {timing.data.equity.length > 2 ? (
                (() => {
                  const base = timing.data!.equity[0]?.nav || 1;
                  const ns = (arr: Array<{ nav: number }>) =>
                    arr.map((p) => (base > 0 ? (p.nav / base) * 100 : null));
                  const bh = timing.data!.equityBuyHold;
                  const useBh = bh.length === timing.data!.equity.length && bh[0]?.nav;
                  return (
                    <div className="mt-2">
                      <div className="mb-0.5 text-[10px] text-slate-500">净值（首日=100）</div>
                      <LineChart
                        x={timing.data!.equity.map((p) => p.date)}
                        series={[
                          { name: '择时策略', values: ns(timing.data!.equity), color: '#6366f1', area: true },
                          ...(useBh
                            ? [{ name: '买入持有', values: ns(bh), color: '#94a3b8' }]
                            : []),
                        ]}
                        height={124}
                        format={(v) => v.toFixed(0)}
                      />
                    </div>
                  );
                })()
              ) : null}

              {/* 月度收益柱状图（近 12 个月） */}
              {(timing.data.monthly?.length ?? 0) > 0 ? (
                <div className="mt-2">
                  <div className="mb-0.5 text-[10px] text-slate-500">
                    月度收益 · 近 {Math.min(12, timing.data.monthly.length)} 个月
                    {timing.data.monthly.length
                      ? `（${timing.data.monthly[Math.max(0, timing.data.monthly.length - 12)]?.month} ~ ${timing.data.monthly[timing.data.monthly.length - 1]?.month}）`
                      : ''}
                  </div>
                  <BarChart
                    groups={timing.data.monthly.slice(-12).map((m) => ({
                      label: m.month.slice(5),
                      bars: [{ value: m.ret * 100 }],
                    }))}
                    height={88}
                    format={(v) => `${v > 0 ? '+' : ''}${v.toFixed(1)}%`}
                  />
                </div>
              ) : null}
            </div>
          )}
        </Card>
      )}

      {block('holding') && simVisible ? (
        <Card
          title="模拟持仓"
          extra={
            sim.data?.initialized
              ? `${sim.data.positionTotal} 只 · 今日 ${signed(sim.data.todayPnl)}`
              : ''
          }
          onClick={() => navigate('/mine/sim')}
        >
          {sim.isLoading ? (
            <SkeletonBlock h={60} />
          ) : sim.isError || !sim.data ? (
            <div className="text-[12px] text-slate-500">模拟盘暂不可用（trade 服务未就绪）</div>
          ) : !sim.data.initialized ? (
            <div className="text-[12px] text-slate-500">模拟账户还没初始化，去「我的 → 模拟盘」查看说明。</div>
          ) : (
            <>
              <div className="flex items-baseline justify-between gap-2">
                <div className="text-[11px] text-slate-500">总资产</div>
                <div className="m-num text-[17px] font-black text-slate-900">
                  {sim.data.totalAsset.toLocaleString('zh-CN', {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                  })}
                </div>
              </div>
              <div className="mt-0.5 flex items-center justify-between text-[10px] text-slate-500">
                <span>
                  累计{' '}
                  <b className={`m-num ${toneOf(sim.data.totalReturnRatio)}`}>
                    {pct(sim.data.totalReturnRatio)}
                  </b>
                  {sim.data.excessReturnRatio != null ? (
                    <>
                      <span className="mx-1 text-slate-300">·</span>
                      超额{' '}
                      <b className={`m-num ${toneOf(sim.data.excessReturnRatio)}`}>
                        {pct(sim.data.excessReturnRatio)}
                      </b>
                    </>
                  ) : null}
                </span>
                <span>
                  可用 {money(sim.data.cash)} · 市值 {money(sim.data.marketValue)}
                </span>
              </div>
              {sim.data.positions.length ? (
                <div className="mt-2 divide-y divide-slate-100 border-t border-slate-100 pt-1">
                  {sim.data.positions.slice(0, 5).map((p) => (
                    <div key={p.symbol} className="flex items-center justify-between py-1">
                      <div className="flex min-w-0 items-baseline gap-1.5">
                        <span className="truncate text-[12.5px] font-semibold text-slate-800">
                          {p.name || p.symbol}
                        </span>
                        <span className="m-num shrink-0 text-[9.5px] text-slate-400">{p.symbol}</span>
                      </div>
                      <div className="shrink-0 text-right">
                        <span className="m-num text-[11px] text-slate-600">{p.price.toFixed(2)}</span>
                        <span className={`m-num ml-1.5 text-[11px] font-bold ${toneOf(p.pnlRatio)}`}>
                          {pct(p.pnlRatio)}
                        </span>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="mt-2 text-[11px] text-slate-400">当前没有持仓</div>
              )}
              {sim.data.nextRebalance ? (
                <div className="mt-1.5 flex items-center justify-between border-t border-slate-100 pt-1.5 text-[10px] text-slate-500">
                  <span>下次调仓</span>
                  <span className="m-num font-semibold text-slate-700">
                    {sim.data.nextRebalance.date.slice(5)} {sim.data.nextRebalance.time}
                  </span>
                </div>
              ) : null}
            </>
          )}
        </Card>
      ) : null}

      {/* 快捷入口：常驻（核心导航，不给开关——此前被本地偏好误关会整块消失） */}
      <SectionHeader title="快捷" />
      <div className="grid grid-cols-2 gap-[var(--m-gap)] sm:grid-cols-4">
        <QuickTile icon={<Cpu size={16} />} label="推理" hint="一键补推 + 大盘" onClick={() => navigate('/inference')} />
        <QuickTile icon={<MessageSquare size={16} />} label="QuantBot" hint="问数据 / 跑任务" onClick={() => navigate('/chat')} />
        <QuickTile icon={<Database size={16} />} label="数据同步" hint="看进度 / 立即同步" onClick={() => navigate('/mine/sync')} />
        <QuickTile icon={<ArrowRight size={16} />} label="更多" hint="设置与账号" onClick={() => navigate('/mine')} />
      </div>

      {block('signal') ? (
        <Card
          title="推理状态"
          extra={runningJob ? '进行中' : '空闲'}
          onClick={() => navigate('/inference')}
        >
          <div className="flex items-center justify-between gap-3">
            <div className="min-w-0">
              <div className="truncate text-[15px] font-bold text-slate-900">
                {defaultModel?.name ?? '还没有可用模型'}
              </div>
              <div className="mt-1 text-[11px] text-slate-500">
                最近推理 {defaultModel?.lastPredDate || '从未'}
                {runningJob
                  ? ` · 补推 ${runningJob.doneDays}/${runningJob.totalDays || '—'} 日`
                  : ' · 点进去可一键补推'}
              </div>
            </div>
            {runningJob ? (
              <div className="w-20 shrink-0">
                <MiniBar
                  value={runningJob.doneDays}
                  max={runningJob.totalDays || 1}
                  tone="accent"
                />
              </div>
            ) : (
              <ArrowRight size={16} className="shrink-0 text-slate-400" />
            )}
          </div>

          {topSignals.data?.length ? (
            <div className="mt-3 divide-y divide-slate-100 border-t border-slate-100 pt-1">
              {topSignals.data.map((s, i) => (
                <div key={`${s.symbol}-${i}`} className="flex items-center justify-between py-1">
                  <div className="flex min-w-0 items-baseline gap-2">
                    <span className="m-num w-4 text-[10px] text-slate-400">{i + 1}</span>
                    <span className="truncate text-[13px] font-semibold text-slate-800">
                      {s.name || s.symbol}
                    </span>
                    <span className="m-num text-[10px] text-slate-500">{s.symbol}</span>
                  </div>
                  <span className="m-num text-[11px] font-bold text-indigo-600">
                    {s.score != null ? s.score.toFixed(3) : '—'}
                  </span>
                </div>
              ))}
            </div>
          ) : null}
        </Card>
      ) : null}

      {/* 推理收益：默认模型最近一个完整 T+N 周期的兑现情况（紧凑表格） */}
      {block('signal') && defaultModel ? (
        <SignalReturnsTable modelId={defaultModel.id} topN={20} compact title="推理收益 · T+N" />
      ) : null}

      {block('alert') ? (
        <Card
          title="提醒"
          extra={
            alerts.isLoading
              ? ''
              : (alerts.data?.counts.active ?? 0) > 0
                ? `${alerts.data?.counts.active} 条待处理`
                : '暂无'
          }
          onClick={() => navigate('/alerts')}
        >
          {alerts.isLoading ? (
            <SkeletonBlock h={44} />
          ) : alerts.isError ? (
            <div className="text-[12px] text-slate-500">提醒服务暂不可用</div>
          ) : !alerts.data?.items.length ? (
            <div className="text-[12px] text-slate-500">
              哨兵没有新提醒。持仓异动、打分翻转、风险事件出现时会在这里出现。
            </div>
          ) : (
            <>
              <div className="divide-y divide-slate-100">
                {alerts.data.items.slice(0, 3).map((a) => (
                  <AlertRow key={a.id} alert={a} compact />
                ))}
              </div>
              {(alerts.data.counts.active ?? 0) > 3 ? (
                <div className="mt-1 text-[10px] text-slate-400">
                  查看全部 {alerts.data.counts.active} 条 →
                </div>
              ) : null}
            </>
          )}
        </Card>
      ) : null}

      <SectionHeader title="服务器" extra={load.data ? '3 秒刷新' : ''} />
      <Card>
        <div className="space-y-3">
          <LoadMeter
            label="CPU"
            pct={load.data?.cpu}
            right={load.data?.cpu != null ? `${Math.round(load.data.cpu)}%` : '—'}
          />
          <LoadMeter
            label="内存"
            pct={
              load.data?.memUsed != null && load.data?.memTotal
                ? (load.data.memUsed / load.data.memTotal) * 100
                : null
            }
            right={
              load.data?.memUsed != null
                ? `${load.data.memUsed.toFixed(1)}G${load.data.memTotal ? ` / ${Math.round(load.data.memTotal)}G` : ''}`
                : '—'
            }
          />
          <LoadMeter
            label="磁盘"
            pct={load.data?.disk}
            right={load.data?.disk != null ? `${Math.round(load.data.disk)}%` : '—'}
          />
          <LoadMeter
            label="GPU"
            pct={load.data?.gpuUtil}
            right={
              load.data?.gpuUtil != null
                ? `${Math.round(load.data.gpuUtil)}%${load.data.gpuTemp != null ? ` · ${Math.round(load.data.gpuTemp)}°C` : ''}`
                : '—'
            }
            sub={load.data?.gpuName || undefined}
          />
        </div>
      </Card>
    </div>
  );
};

export default HomePage;
