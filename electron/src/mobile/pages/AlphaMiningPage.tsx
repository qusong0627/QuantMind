/**
 * 因子挖掘（手机端原生页面，2026-11-29）。
 *
 * 此前是「桌面页 iframe」：桌面 /alpha-research 是宽屏多栏，手机上既点不准也
 * 滚不动。本页按手机的使用节奏重排为三个 Tab：
 *
 * - 挖掘：数据就绪度 + 一句话假设 + 算法/市场/池/轮次 + 启动；运行/排队任务置顶
 * - 任务：运行中/排队/完成/失败全量台账，可停止、可跳到该任务的因子
 * - 因子：最近因子（按质量筛选），点开看表达式/IC/ICIR，不在列表里塞长公式
 *
 * 所有数据仍走桌面同一套 `/api/v1/alpha-agent/*`（`services-v2/api`），不另造接口；
 * 选项（算法/市场/池）复用桌面唯一一份 `useMiningOptions`，能力面联动不在这里
 * 二次实现，避免两套规则漂移。
 */

import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  ArrowUpRight,
  ChevronLeft,
  Database,
  FlaskConical,
  Globe2,
  Layers,
  Play,
  RefreshCw,
  Repeat,
  Sparkles,
  Timer,
  TrendingUp,
} from 'lucide-react';
import {
  BottomSheet,
  Card,
  Chip,
  EmptyState,
  ErrorState,
  PrimaryButton,
  SectionHeader,
  SegmentedTabs,
  SkeletonBlock,
  StatTile,
} from '../ui';
import { errText } from '../errors';
import { TaskCard, TaskRow, fmtTime, taskDirection } from '../alphaMiningTasks';
import { AlphaDocsTab } from '../AlphaDocsTab';
import {
  cancelMining,
  getDataSummary,
  getFactors,
  listTasks,
  startMining,
} from '../../features/alpha-research/services-v2/api';
import { useMiningOptions } from '../../features/alpha-research/components-v2/useMiningOptions';
import type {
  DataSummary,
  Factor,
  FactorQuality,
  Task,
} from '../../features/alpha-research/types-v2';

type TabKey = 'mine' | 'docs' | 'tasks' | 'factors';
type TaskFilter = 'all' | 'running' | 'queued' | 'completed' | 'failed';
type QualityFilter = 'all' | FactorQuality;

const TABS: Array<{ id: TabKey; label: string }> = [
  { id: 'mine', label: '挖掘' },
  { id: 'docs', label: '文档' },
  { id: 'tasks', label: '任务' },
  { id: 'factors', label: '因子' },
];

const TASK_FILTERS: Array<{ id: TaskFilter; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'running', label: '运行中' },
  { id: 'queued', label: '排队' },
  { id: 'completed', label: '完成' },
  { id: 'failed', label: '失败' },
];

const QUALITY_FILTERS: Array<{ id: QualityFilter; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'high', label: '高' },
  { id: 'medium', label: '中' },
  { id: 'low', label: '低' },
  { id: 'unknown', label: '未评级' },
];

const QUALITY_LABEL: Record<FactorQuality, string> = {
  high: '高质量',
  medium: '中质量',
  low: '低质量',
  unknown: '未评级',
};

const QUALITY_CLASS: Record<FactorQuality, string> = {
  high: 'bg-emerald-50 text-emerald-700 border-emerald-100',
  medium: 'bg-amber-50 text-amber-700 border-amber-100',
  low: 'bg-rose-50 text-rose-600 border-rose-100',
  unknown: 'bg-slate-50 text-slate-500 border-slate-200',
};

const PRESETS: Array<{ label: string; text: string }> = [
  { label: '动量反转 × 量偏度', text: '5 日动量反转与成交量偏度组合的超额收益因子' },
  { label: '日内波动 × 跳跃', text: '日内高频波动率非对称性与价格跳跃的量价特征' },
  { label: '主力资金 × 换手背离', text: '尾盘主力资金净流入与换手率背离的 Alpha 因子' },
  { label: '均线发散 × 流动性', text: '多周期均线发散度与流动性溢价的稳健因子' },
];

const fmtNum = (value: number | null | undefined, digits = 3): string =>
  value === null || value === undefined || !Number.isFinite(value)
    ? '—'
    : value.toFixed(digits);

const fmtPct = (value: number | null | undefined, digits = 2): string =>
  value === null || value === undefined || !Number.isFinite(value)
    ? '—'
    : `${(value * 100).toFixed(digits)}%`;

const sortTasks = (tasks: Task[]): Task[] => {
  const rank: Record<string, number> = { running: 0, queued: 1, idle: 2, failed: 3, completed: 4 };
  return [...tasks].sort((a, b) => {
    const byStatus = (rank[a.status] ?? 9) - (rank[b.status] ?? 9);
    if (byStatus !== 0) return byStatus;
    return (Date.parse(b.createdAt) || 0) - (Date.parse(a.createdAt) || 0);
  });
};

const AlphaMiningPage: React.FC = () => {
  const navigate = useNavigate();
  const options = useMiningOptions();

  const [tab, setTab] = useState<TabKey>('mine');
  const [direction, setDirection] = useState('');
  const [maxRounds, setMaxRounds] = useState(3);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [stoppingId, setStoppingId] = useState<string | null>(null);

  const [summary, setSummary] = useState<DataSummary | null>(null);
  const [summaryError, setSummaryError] = useState<string | null>(null);

  const [tasks, setTasks] = useState<Task[]>([]);
  const [tasksLoading, setTasksLoading] = useState(true);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const [taskFilter, setTaskFilter] = useState<TaskFilter>('all');
  const [taskFactorFilter, setTaskFactorFilter] = useState<Task | null>(null);

  const [factors, setFactors] = useState<Factor[]>([]);
  const [factorsLoading, setFactorsLoading] = useState(false);
  const [factorsError, setFactorsError] = useState<string | null>(null);
  const [qualityFilter, setQualityFilter] = useState<QualityFilter>('all');
  const [selectedFactor, setSelectedFactor] = useState<Factor | null>(null);

  const refreshSummary = useCallback(async () => {
    setSummaryError(null);
    try {
      const res = await getDataSummary();
      if (!res.success) throw new Error(res.error || '数据摘要读取失败');
      setSummary(res.data ?? null);
    } catch (err) {
      setSummaryError(errText(err));
    }
  }, []);

  const refreshTasks = useCallback(async () => {
    setTasksError(null);
    try {
      const res = await listTasks();
      setTasks(res.data?.tasks ?? []);
    } catch (err) {
      setTasksError(errText(err));
    } finally {
      setTasksLoading(false);
    }
  }, []);

  const refreshFactors = useCallback(async () => {
    setFactorsLoading(true);
    setFactorsError(null);
    try {
      const res = await getFactors({
        // 质量筛选在 api 层是客户端过滤：窗口太小会让「高」看起来永远为空
        limit: 100,
        quality: qualityFilter === 'all' ? undefined : qualityFilter,
        taskId: taskFactorFilter?.taskId,
        market: options.miningMarket,
      });
      setFactors(res.data?.factors ?? []);
    } catch (err) {
      setFactorsError(errText(err));
    } finally {
      setFactorsLoading(false);
    }
  }, [options.miningMarket, qualityFilter, taskFactorFilter?.taskId]);

  useEffect(() => {
    void refreshSummary();
    void refreshTasks();
  }, [refreshSummary, refreshTasks]);

  // 任务轮询：页面可见才拉，5s 与桌面监视器同节拍；切走/锁屏不烧请求
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refreshTasks();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [refreshTasks]);

  useEffect(() => {
    if (tab === 'factors') void refreshFactors();
  }, [refreshFactors, tab]);

  const running = useMemo(() => tasks.filter((t) => t.status === 'running'), [tasks]);
  const queued = useMemo(() => tasks.filter((t) => t.status === 'queued'), [tasks]);
  const visibleTasks = useMemo(() => {
    const sorted = sortTasks(tasks);
    if (taskFilter === 'all') return sorted;
    return sorted.filter((t) => t.status === taskFilter);
  }, [taskFilter, tasks]);
  // 挖掘 Tab 底部的「最近任务」预览：填充底部空白，也给一个回看入口
  const recentTasks = useMemo(
    () => sortTasks(tasks).filter((t) => !['running', 'queued'].includes(t.status)).slice(0, 4),
    [tasks],
  );

  const marketLabel = useMemo(
    () => options.markets.find((m) => m.id === options.miningMarket)?.name ?? options.miningMarket,
    [options.markets, options.miningMarket],
  );

  const canStart =
    (direction.trim().length > 0 || !options.carriesDirection) &&
    !starting &&
    !options.selectedNotReady;

  const handleStart = async () => {
    if (!canStart) return;
    setStarting(true);
    setStartError(null);
    try {
      const res = await startMining({
        // 不消费方向文本的算法：从源头不产生方向（后端收到即 400）
        direction: options.carriesDirection ? direction.trim() : '',
        market: options.miningMarket,
        universe: String(options.universe),
        dataSource: options.dataSource || undefined,
        maxRounds,
        algorithm: options.algorithm || undefined,
        algorithmName: options.algorithmLabel || undefined,
        miningConfig: options.miningConfigPayload.miningConfig,
      });
      const started = (res.data?.tasks?.length ?? 0) + (res.data?.taskId ? 1 : 0);
      if (!started) {
        throw new Error(res.message || res.error || '任务没有启动');
      }
      setDirection('');
      setTab('tasks');
      await refreshTasks();
    } catch (err) {
      setStartError(errText(err));
    } finally {
      setStarting(false);
    }
  };

  const handleStop = async (task: Task) => {
    setStoppingId(task.taskId);
    setActionError(null);
    try {
      const res = await cancelMining(task.taskId);
      if (!res.success) throw new Error(res.error || '停止失败');
      await refreshTasks();
    } catch (err) {
      setActionError(errText(err));
    } finally {
      setStoppingId(null);
    }
  };

  const openTaskFactors = (task: Task) => {
    setTaskFactorFilter(task);
    setQualityFilter('all');
    setTab('factors');
  };

  const summaryRange =
    summary?.dateRange?.start && summary?.dateRange?.end
      ? `${summary.dateRange.start} ~ ${summary.dateRange.end}`
      : '未知';

  return (
    <div className="m-page">
      <div
        className="sticky top-0 z-20 -mx-[var(--m-pad)] bg-[var(--m-bg)] px-[var(--m-pad)] pb-1.5"
        style={{ paddingBlockStart: 'calc(4px + var(--m-safe-t))' }}
      >
        <header className="flex items-start gap-2">
          <button
            type="button"
            onClick={() => navigate('/mine')}
            className="m-hit mt-0.5 shrink-0 gap-1 rounded-full border border-slate-200 bg-white px-2.5 text-[11px] font-semibold text-slate-600"
            aria-label="返回我的"
          >
            <ChevronLeft size={14} /> 返回
          </button>
          <div className="min-w-0 flex-1">
            <div className="text-[9px] font-black uppercase tracking-[0.22em] text-indigo-500">
              Factor Mining
            </div>
            <div className="flex items-center justify-between gap-2">
              <div className="min-w-0 truncate text-[20px] font-black tracking-tight text-slate-900">
                因子挖掘
              </div>
              <a
                href="/index.html#/alpha-research"
                target="_blank"
                rel="noreferrer"
                aria-label="打开桌面版因子挖掘"
                className="m-hit shrink-0 gap-1 rounded-full border border-slate-200 bg-white px-2.5 text-[10px] font-semibold text-slate-600"
              >
                <ArrowUpRight size={12} /> 桌面版
              </a>
            </div>
            <div className="mt-0.5 text-[10.5px] leading-snug text-slate-500">
              AI 因子演化 · 文档挖掘 · 任务台账 · 因子库
            </div>
          </div>
        </header>
        <div className="mt-2">
          <SegmentedTabs items={TABS} value={tab} onChange={(v) => setTab(v as TabKey)} />
        </div>
      </div>

      {tab === 'mine' && (
        <div className="flex flex-col gap-[var(--m-gap)]">
          <Card
            title={
              <span className="inline-flex items-center gap-1.5">
                <FlaskConical size={13} className="text-indigo-500" /> 数据就绪
              </span>
            }
            extra={summary?.available ? '可用' : '待检查'}
          >
            {summaryError ? (
              <ErrorState message={summaryError} onRetry={() => void refreshSummary()} />
            ) : !summary ? (
              <SkeletonBlock h={42} />
            ) : (
              <>
                <div className="grid grid-cols-2 gap-3">
                  <StatTile
                    label="股票数"
                    value={summary.stockCount?.toLocaleString() ?? '—'}
                    size="md"
                  />
                  <StatTile
                    label="交易日"
                    value={summary.dateRange?.tradingDays ? summary.dateRange.tradingDays : '—'}
                    size="md"
                  />
                </div>
                <div className="mt-2 break-all rounded-lg bg-slate-50 px-2.5 py-1.5 text-[11px] text-slate-600">
                  <span className="text-slate-400">覆盖区间 </span>
                  <b className="m-num font-bold text-slate-700">{summaryRange}</b>
                </div>
                <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono">{options.dataSource}</span>
                  <span className="rounded bg-slate-100 px-1.5 py-0.5">{marketLabel}</span>
                  {!summary.available ? (
                    <span className="rounded bg-amber-50 px-1.5 py-0.5 font-bold text-amber-700">数据未就绪</span>
                  ) : null}
                </div>
              </>
            )}
          </Card>

          <Card
            title={
              <span className="inline-flex items-center gap-1.5">
                <Sparkles size={13} className="text-indigo-500" /> 新建挖掘
              </span>
            }
            extra={`${marketLabel} · ${options.dataSource}`}
          >
            <textarea
              value={direction}
              onChange={(e) => setDirection(e.target.value)}
              rows={3}
              maxLength={600}
              disabled={!options.carriesDirection}
              placeholder={
                options.carriesDirection
                  ? '用一句话描述因子假设，例如：5 日动量反转与成交量偏度组合的超额收益因子'
                  : `「${options.algorithmLabel || '当前算法'}」不消费方向文本：直接开始即可`
              }
              className="w-full resize-none rounded-xl border border-slate-200 bg-slate-50/60 px-3 py-2.5 text-[13px] leading-relaxed text-slate-800 outline-none transition-colors focus:border-indigo-300 focus:bg-white disabled:text-slate-400"
            />
            <div className="mt-1 flex justify-end text-[10px] text-slate-400">
              {options.carriesDirection ? `${direction.length}/600` : '方向文本不适用'}
            </div>

            {options.carriesDirection && (
              <div className="m-scroll-x mt-1 flex items-center gap-1.5 pb-0.5">
                <span className="shrink-0 text-[9.5px] text-slate-400">示例</span>
                {PRESETS.map((preset) => (
                  <Chip key={preset.label} onClick={() => setDirection(preset.text)}>
                    {preset.label}
                  </Chip>
                ))}
              </div>
            )}

            <div className="mt-3 grid grid-cols-1 gap-2">
              {options.algorithmOptions.length > 0 && (
                <label className="flex items-center justify-between gap-3 rounded-xl bg-slate-50 px-3 py-2">
                  <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-500">
                    <Sparkles size={12} className="text-slate-400" /> 挖掘算法
                  </span>
                  <select
                    value={options.algorithm}
                    onChange={(e) => options.selectAlgorithm(e.target.value)}
                    className="max-w-[62%] truncate rounded-lg border-0 bg-transparent text-right text-[12px] font-bold text-slate-800 outline-none"
                  >
                    <option value="">默认算法</option>
                    {options.algorithmOptions.map((algo) => (
                      <option key={algo.key} value={algo.key}>{algo.name}</option>
                    ))}
                  </select>
                </label>
              )}

              <label className="flex items-center justify-between gap-3 rounded-xl bg-slate-50 px-3 py-2">
                <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-500">
                  <Globe2 size={12} className="text-slate-400" /> 市场
                </span>
                <select
                  value={options.miningMarket}
                  onChange={(e) => options.setMiningMarket(e.target.value)}
                  className="max-w-[62%] rounded-lg border-0 bg-transparent text-right text-[12px] font-bold text-slate-800 outline-none"
                >
                  {options.markets.map((market) => (
                    <option key={market.id} value={market.id} disabled={!market.ready}>
                      {market.name}{market.ready ? '' : '（数据未就绪）'}
                    </option>
                  ))}
                </select>
              </label>

              {options.miningMarket === 'a_share' && (
                <label className="flex items-center justify-between gap-3 rounded-xl bg-slate-50 px-3 py-2">
                  <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-500">
                    <Layers size={12} className="text-slate-400" /> 股票池
                  </span>
                  <select
                    value={String(options.universe)}
                    onChange={(e) => options.setUniverse(e.target.value)}
                    className="max-w-[62%] rounded-lg border-0 bg-transparent text-right text-[12px] font-bold text-slate-800 outline-none"
                  >
                    {options.universes.length > 0 ? (
                      options.universes.map((universe) => (
                        <option key={universe.id} value={universe.id}>
                          {universe.name}{universe.stockCount > 0 ? `（${universe.stockCount}）` : ''}
                        </option>
                      ))
                    ) : (
                      <option value="csi300">沪深300</option>
                    )}
                  </select>
                </label>
              )}

              <div className="flex items-center justify-between gap-3 rounded-xl bg-slate-50 px-3 py-2">
                <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-500">
                  <Database size={12} className="text-slate-400" /> 数据源
                </span>
                <div className="flex gap-1">
                  {[{ id: 'qlib_bin', name: 'Qlib' }, { id: 'parquet', name: 'Parquet' }].map((source) => (
                    <Chip
                      key={source.id}
                      active={options.dataSource === source.id}
                      onClick={() => options.setDataSource(source.id)}
                    >
                      {source.name}
                    </Chip>
                  ))}
                </div>
              </div>

              <label className="flex items-center justify-between gap-3 rounded-xl bg-slate-50 px-3 py-2">
                <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-500">
                  <Repeat size={12} className="text-slate-400" /> 演化轮次
                </span>
                <select
                  value={maxRounds}
                  onChange={(e) => setMaxRounds(Number(e.target.value))}
                  className="rounded-lg border-0 bg-transparent text-right text-[12px] font-bold text-slate-800 outline-none"
                >
                  {[1, 3, 5, 10].map((n) => (
                    <option key={n} value={n}>{n} 轮</option>
                  ))}
                </select>
              </label>
            </div>

            {options.selectedNotReady ? (
              <div className="mt-2 rounded-lg bg-amber-50 px-3 py-2 text-[11px] font-semibold text-amber-700">
                当前市场数据未就绪，请先在「我的 → 数据同步」完成同步。
              </div>
            ) : null}
            {startError ? (
              <div className="mt-2 rounded-lg bg-rose-50 px-3 py-2 text-[11px] font-semibold text-rose-600">
                {startError}
              </div>
            ) : null}

            <div className="mt-3">
              <PrimaryButton onClick={() => void handleStart()} disabled={!canStart} loading={starting}>
                <span className="inline-flex items-center gap-1.5">
                  <Play size={15} /> {starting ? '提交中…' : '开始挖掘'}
                </span>
              </PrimaryButton>
            </div>
          </Card>

          {(running.length > 0 || queued.length > 0) && (
            <>
              <SectionHeader
                title="正在跑"
                extra={`${running.length} 运行 · ${queued.length} 排队`}
              />
              <div className="space-y-2">
                {[...running, ...queued].map((task) => (
                  <TaskCard
                    key={task.taskId}
                    task={task}
                    stopping={stoppingId === task.taskId}
                    onStop={() => void handleStop(task)}
                    onOpenFactors={() => openTaskFactors(task)}
                  />
                ))}
              </div>
            </>
          )}

          {actionError ? (
            <div className="rounded-lg bg-rose-50 px-3 py-2 text-[11px] font-semibold text-rose-600">
              {actionError}
            </div>
          ) : null}

          {recentTasks.length ? (
            <>
              <SectionHeader title="最近任务" extra={`${tasks.length} 条 · 点开看台账`} />
              <Card padded={false}>
                {recentTasks.map((t) => {
                  const ok = t.status === 'completed';
                  return (
                    <button
                      key={t.taskId}
                      type="button"
                      onClick={() => setTab('tasks')}
                      className="flex w-full items-center gap-2 border-b border-slate-50 px-3.5 py-2.5 text-left last:border-0 active:bg-slate-50"
                    >
                      <span
                        className={`h-1.5 w-1.5 shrink-0 rounded-full ${ok ? 'bg-emerald-500' : 'bg-rose-500'}`}
                      />
                      <span className="min-w-0 flex-1 truncate text-[11.5px] text-slate-700">
                        {taskDirection(t)}
                      </span>
                      <span className="shrink-0 text-[9.5px] text-slate-400">
                        {fmtTime(t.createdAt)}
                      </span>
                    </button>
                  );
                })}
              </Card>
            </>
          ) : !tasksLoading ? (
            <Card>
              <div className="text-[11px] leading-relaxed text-slate-400">
                还没有任务：在上方写一句因子假设点「开始挖掘」，或去「文档」上传研报让 AI 整理方向。
              </div>
            </Card>
          ) : null}
        </div>
      )}

      {tab === 'docs' && (
        <AlphaDocsTab
          options={options}
          onStarted={() => {
            setTab('tasks');
            void refreshTasks();
          }}
        />
      )}

      {tab === 'tasks' && (
        <div className="flex flex-col gap-[var(--m-gap)]">
          <div className="m-scroll-x flex gap-1.5">
            {TASK_FILTERS.map((filter) => (
              <Chip
                key={filter.id}
                active={taskFilter === filter.id}
                onClick={() => setTaskFilter(filter.id)}
              >
                {filter.label}
              </Chip>
            ))}
          </div>

          <Card
            title="任务台账"
            extra={
              <button
                type="button"
                onClick={() => void refreshTasks()}
                className="inline-flex items-center gap-1 text-[11px] font-semibold text-slate-500"
              >
                <RefreshCw size={12} /> 刷新
              </button>
            }
            padded={false}
          >
            {tasksLoading ? (
              <div className="space-y-2 px-4 py-3">
                <SkeletonBlock h={56} />
                <SkeletonBlock h={56} />
              </div>
            ) : tasksError ? (
              <ErrorState message={tasksError} onRetry={() => void refreshTasks()} />
            ) : visibleTasks.length === 0 ? (
              <EmptyState
                title="没有任务"
                hint={taskFilter === 'all' ? '在「挖掘」Tab 描述一个因子假设开始。' : '当前筛选下没有任务。'}
              />
            ) : (
              <div className="divide-y divide-slate-100">
                {visibleTasks.map((task) => (
                  <TaskRow
                    key={task.taskId}
                    task={task}
                    stopping={stoppingId === task.taskId}
                    onStop={() => void handleStop(task)}
                    onOpenFactors={() => openTaskFactors(task)}
                  />
                ))}
              </div>
            )}
          </Card>
        </div>
      )}

      {tab === 'factors' && (
        <div className="flex flex-col gap-[var(--m-gap)]">
          <div className="m-scroll-x flex gap-1.5">
            {QUALITY_FILTERS.map((filter) => (
              <Chip
                key={filter.id}
                active={qualityFilter === filter.id}
                onClick={() => setQualityFilter(filter.id)}
              >
                {filter.label}
              </Chip>
            ))}
          </div>
          {taskFactorFilter ? (
            <div className="flex items-center justify-between gap-2 rounded-xl border border-indigo-100 bg-indigo-50/60 px-3 py-2">
              <span className="min-w-0 truncate text-[11px] font-semibold text-indigo-700">
                只看任务：{taskDirection(taskFactorFilter)}
              </span>
              <button
                type="button"
                onClick={() => setTaskFactorFilter(null)}
                className="shrink-0 text-[11px] font-bold text-indigo-600"
              >
                清除
              </button>
            </div>
          ) : null}

          <Card
            title="最近因子"
            extra={
              <button
                type="button"
                onClick={() => void refreshFactors()}
                className="inline-flex items-center gap-1 text-[11px] font-semibold text-slate-500"
              >
                <RefreshCw size={12} /> 刷新
              </button>
            }
            padded={false}
          >
            {factorsLoading ? (
              <div className="space-y-2 px-4 py-3">
                <SkeletonBlock h={58} />
                <SkeletonBlock h={58} />
              </div>
            ) : factorsError ? (
              <ErrorState message={factorsError} onRetry={() => void refreshFactors()} />
            ) : factors.length === 0 ? (
              <EmptyState
                title="还没有因子"
                hint="完成一次挖掘任务后，入库因子会出现在这里。"
              />
            ) : (
              <div className="divide-y divide-slate-100">
                {factors.map((factor) => (
                  <button
                    key={factor.factorId}
                    type="button"
                    onClick={() => setSelectedFactor(factor)}
                    className="flex w-full items-start gap-3 px-4 py-3 text-left active:bg-slate-50"
                  >
                    <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
                      <TrendingUp size={15} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex min-w-0 items-center gap-1.5">
                        <span className="min-w-0 flex-1 truncate text-[13px] font-bold text-slate-800">
                          {factor.factorName || factor.factorId}
                        </span>
                        <span className={`shrink-0 rounded border px-1 py-0.5 text-[9px] font-bold ${QUALITY_CLASS[factor.quality]}`}>
                          {QUALITY_LABEL[factor.quality]}
                        </span>
                      </span>
                      <span className="mt-0.5 block truncate font-mono text-[10px] text-slate-400">
                        {factor.factorExpression || '—'}
                      </span>
                      <span className="mt-1 flex items-center gap-3 text-[10px] text-slate-500">
                        <span>IC <b className="m-num text-slate-700">{fmtNum(factor.ic)}</b></span>
                        <span>ICIR <b className="m-num text-slate-700">{fmtNum(factor.icir, 2)}</b></span>
                        <span className="text-slate-400">{fmtTime(factor.createdAt)}</span>
                      </span>
                    </span>
                  </button>
                ))}
              </div>
            )}
          </Card>
        </div>
      )}

      <BottomSheet
        open={!!selectedFactor}
        title={selectedFactor?.factorName || '因子详情'}
        onClose={() => setSelectedFactor(null)}
      >
        {selectedFactor && (
          <div className="space-y-3 pb-2">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className={`rounded border px-1.5 py-0.5 text-[10px] font-bold ${QUALITY_CLASS[selectedFactor.quality]}`}>
                {QUALITY_LABEL[selectedFactor.quality]}
              </span>
              {selectedFactor.market && (
                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-bold text-slate-500">
                  {selectedFactor.market}
                </span>
              )}
              {selectedFactor.universe && (
                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-bold text-slate-500">
                  {selectedFactor.universe}
                </span>
              )}
              {selectedFactor.lifecycle && (
                <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-bold text-slate-500">
                  {selectedFactor.lifecycle.maturity || selectedFactor.lifecycle.state}
                </span>
              )}
            </div>

            <div className="rounded-xl bg-slate-950 p-3">
              <div className="mb-1 text-[9px] font-bold uppercase tracking-widest text-slate-500">表达式</div>
              <pre className="m-0 whitespace-pre-wrap break-all font-mono text-[11px] leading-relaxed text-slate-200">
                {selectedFactor.factorExpression || '—'}
              </pre>
            </div>

            {selectedFactor.factorDescription ? (
              <div className="text-[12px] leading-relaxed text-slate-600">
                {selectedFactor.factorDescription}
              </div>
            ) : null}

            <div className="grid grid-cols-2 gap-2">
              {[
                ['IC', fmtNum(selectedFactor.ic)],
                ['Rank IC', fmtNum(selectedFactor.rankIc)],
                ['ICIR', fmtNum(selectedFactor.icir, 2)],
                ['Rank ICIR', fmtNum(selectedFactor.rankIcir, 2)],
                ['夏普', fmtNum(selectedFactor.sharpeRatio, 2)],
                ['最大回撤', fmtPct(selectedFactor.maxDrawdown)],
              ].map(([label, value]) => (
                <div key={label} className="rounded-xl bg-slate-50 px-3 py-2">
                  <div className="text-[10px] font-semibold text-slate-500">{label}</div>
                  <div className="m-num text-[14px] font-black text-slate-800">{value}</div>
                </div>
              ))}
            </div>

            <div className="flex items-center gap-2 text-[10px] text-slate-400">
              <Timer size={12} />
              创建于 {fmtTime(selectedFactor.createdAt)}
              {selectedFactor.round != null ? ` · 第 ${selectedFactor.round} 轮` : ''}
            </div>
          </div>
        )}
      </BottomSheet>
    </div>
  );
};

export default AlphaMiningPage;
