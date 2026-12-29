/**
 * 首页「任务监控」：按模拟实盘任务（模型 + 策略）聚合状态与收益。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { realTradingService } from '../services/realTradingService';
import type { LiveTaskPerformance } from '../services/realTradingService';

export type LiveTaskMonitorStatus = 'running' | 'stopped' | 'removed' | 'error';

export interface LiveTaskMonitorItem {
  task_id: string;
  strategy_id?: string;
  strategy_name: string;
  task_name: string;
  model_id: string;
  status: LiveTaskMonitorStatus;
  trading_permission?: string;
  initial_capital: number;
  current_asset: number;
  total_pnl: number;
  /** 百分数，如 -3.04 */
  total_return: number;
  today_pnl: number;
  /** 百分数 */
  today_return: number;
  started_at?: string;
}

export interface LiveTaskMonitorStats {
  totalTasks: number;
  activeTasks: number;
  stoppedTasks: number;
  removedTasks: number;
  totalReturn: number;
  todayReturn: number;
  todayPnL: number;
}

export interface UseLiveTaskMonitorReturn {
  tasks: LiveTaskMonitorItem[];
  stats: LiveTaskMonitorStats;
  loading: boolean;
  error: string | null;
  lastUpdatedAt: string | null;
  refresh: () => Promise<void>;
}

const EMPTY_STATS: LiveTaskMonitorStats = {
  totalTasks: 0,
  activeTasks: 0,
  stoppedTasks: 0,
  removedTasks: 0,
  totalReturn: 0,
  todayReturn: 0,
  todayPnL: 0,
};

const normalizeStatus = (raw: unknown): LiveTaskMonitorStatus => {
  const text = String(raw || '').toLowerCase();
  if (text === 'running' || text === 'starting') return 'running';
  if (text === 'removed') return 'removed';
  if (text === 'error' || text === 'failed') return 'error';
  return 'stopped';
};

const toFinite = (value: unknown, fallback = 0): number => {
  const n = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(n) ? n : fallback;
};

const buildStats = (list: LiveTaskMonitorItem[]): LiveTaskMonitorStats => {
  const totalTasks = list.filter((t) => t.status !== 'removed').length;
  const activeTasks = list.filter((t) => t.status === 'running').length;
  const stoppedTasks = list.filter((t) => t.status === 'stopped').length;
  const removedTasks = list.filter((t) => t.status === 'removed').length;

  // 汇总卡只统计运行中任务；收益按资金加权，避免多任务直接加百分比
  const active = list.filter((t) => t.status === 'running');
  const initialSum = active.reduce((s, t) => s + Math.max(t.initial_capital, 0), 0);
  const totalPnlSum = active.reduce((s, t) => s + t.total_pnl, 0);
  const todayPnlSum = active.reduce((s, t) => s + t.today_pnl, 0);
  const dayOpenSum = active.reduce((s, t) => {
    const dayOpen = t.current_asset - t.today_pnl;
    return s + (dayOpen > 0 ? dayOpen : Math.max(t.initial_capital, 0));
  }, 0);

  return {
    totalTasks,
    activeTasks,
    stoppedTasks,
    removedTasks,
    totalReturn: initialSum > 0 ? Number(((totalPnlSum / initialSum) * 100).toFixed(2)) : 0,
    todayReturn: dayOpenSum > 0 ? Number(((todayPnlSum / dayOpenSum) * 100).toFixed(2)) : 0,
    todayPnL: Number(todayPnlSum.toFixed(2)),
  };
};

const mergePerf = (
  base: Omit<LiveTaskMonitorItem, 'initial_capital' | 'current_asset' | 'total_pnl' | 'total_return' | 'today_pnl' | 'today_return'>,
  perf: LiveTaskPerformance | null,
): LiveTaskMonitorItem => {
  if (!perf) {
    return {
      ...base,
      initial_capital: 0,
      current_asset: 0,
      total_pnl: 0,
      total_return: 0,
      today_pnl: 0,
      today_return: 0,
    };
  }
  const initial = toFinite(perf.initial_capital, 0);
  const current = toFinite(perf.current_asset, 0);
  const totalPnl = toFinite(perf.total_pnl, 0);
  const todayPnl = toFinite(perf.today_pnl, 0);
  const dayOpen = current - todayPnl;
  const totalReturn = Number.isFinite(perf.return_ratio)
    ? Number((toFinite(perf.return_ratio) * 100).toFixed(2))
    : initial > 0
      ? Number(((totalPnl / initial) * 100).toFixed(2))
      : 0;
  const todayReturn = dayOpen > 0 ? Number(((todayPnl / dayOpen) * 100).toFixed(2)) : 0;
  return {
    ...base,
    strategy_name: String(perf.strategy_name || base.strategy_name || base.task_id),
    task_name: String(perf.task_name || base.task_name || ''),
    model_id: String(perf.model_id || base.model_id || ''),
    status: normalizeStatus(perf.status || base.status),
    initial_capital: initial,
    current_asset: current,
    total_pnl: totalPnl,
    total_return: totalReturn,
    today_pnl: todayPnl,
    today_return: todayReturn,
  };
};

export const useLiveTaskMonitor = (options?: {
  autoRefresh?: boolean;
  refreshInterval?: number;
}): UseLiveTaskMonitorReturn => {
  const autoRefresh = options?.autoRefresh ?? true;
  const refreshInterval = options?.refreshInterval ?? 10000;

  const [tasks, setTasks] = useState<LiveTaskMonitorItem[]>([]);
  const [stats, setStats] = useState<LiveTaskMonitorStats>(EMPTY_STATS);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<string | null>(null);
  const inflightRef = useRef(false);

  const refresh = useCallback(async () => {
    if (inflightRef.current) return;
    inflightRef.current = true;
    try {
      const resp = await realTradingService.listLiveTasks();
      const rawList = Array.isArray(resp.tasks) ? resp.tasks : [];
      const bases = rawList
        .map((t) => {
          const taskId = String(t.task_id || '').trim();
          if (!taskId) return null;
          return {
            task_id: taskId,
            strategy_id: t.strategy_id != null ? String(t.strategy_id) : undefined,
            strategy_name: String(t.strategy_name || t.strategy_id || taskId),
            task_name: t.task_name != null ? String(t.task_name) : '',
            model_id: t.model_id != null ? String(t.model_id) : '',
            status: normalizeStatus(t.status || 'running'),
            trading_permission:
              t.trading_permission != null ? String(t.trading_permission) : undefined,
            started_at: t.started_at != null ? String(t.started_at) : undefined,
          };
        })
        .filter((t): t is NonNullable<typeof t> => t != null);

      // 收益按任务并行拉取；已移除也拉，便于展开页看历史
      const perfResults = await Promise.all(
        bases.map(async (base) => {
          try {
            const perf = await realTradingService.getLiveTaskPerformance(base.task_id, 30);
            return mergePerf(base, perf);
          } catch {
            return mergePerf(base, null);
          }
        }),
      );

      const sorted = [...perfResults].sort((a, b) => {
        const rank = (s: LiveTaskMonitorStatus) =>
          s === 'running' ? 0 : s === 'error' ? 1 : s === 'stopped' ? 2 : 3;
        const ra = rank(a.status);
        const rb = rank(b.status);
        if (ra !== rb) return ra - rb;
        return String(b.started_at || '').localeCompare(String(a.started_at || ''));
      });

      setTasks(sorted);
      setStats(buildStats(sorted));
      setError(null);
      setLastUpdatedAt(new Date().toISOString());
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载任务失败');
    } finally {
      setLoading(false);
      inflightRef.current = false;
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = window.setInterval(() => void refresh(), Math.max(5000, refreshInterval));
    return () => window.clearInterval(timer);
  }, [autoRefresh, refreshInterval, refresh]);

  return {
    tasks,
    stats,
    loading,
    error,
    lastUpdatedAt,
    refresh,
  };
};
