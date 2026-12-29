import React, { useMemo, useState } from 'react';
import { Activity, AlertTriangle, CheckCircle, Clock, History, RefreshCw, X } from 'lucide-react';
import { motion } from 'framer-motion';
import { useLiveTaskMonitor } from '../../hooks/useLiveTaskMonitor';
import type { LiveTaskMonitorItem } from '../../hooks/useLiveTaskMonitor';
import { StrategyMonitorSkeleton } from '../common/CardSkeletons';

interface StrategyMonitorCardProps {
  expanded?: boolean;
  onExpand?: () => void;
  onCloseExpand?: () => void;
}

const STATUS_CONFIG = {
  running: { color: 'text-emerald-700', bg: 'bg-emerald-50', Icon: CheckCircle, text: '运行中' },
  stopped: { color: 'text-slate-500', bg: 'bg-slate-100', Icon: Clock, text: '已停止' },
  removed: { color: 'text-slate-400', bg: 'bg-slate-50', Icon: History, text: '已移除' },
  error: { color: 'text-red-600', bg: 'bg-red-50', Icon: AlertTriangle, text: '异常' },
} as const;

export const StrategyMonitorCard: React.FC<StrategyMonitorCardProps> = ({
  expanded = false,
  onExpand,
  onCloseExpand,
}) => {
  const [isHovered, setIsHovered] = useState(false);
  const { tasks, stats, loading, refresh } = useLiveTaskMonitor({
    autoRefresh: true,
    refreshInterval: 10000,
  });

  const formatAmount = (value: number) => {
    const formatter = new Intl.NumberFormat('zh-CN', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const sign = value > 0 ? '+' : '';
    return `${sign}${formatter.format(value)}`;
  };

  const formatPct = (value: number) => {
    const v = Number.isFinite(value) ? value : 0;
    return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
  };

  const visibleTasks = useMemo(() => {
    if (expanded) {
      return tasks.slice(0, 20);
    }
    // 卡片默认优先展示运行中任务；没有运行中则展示未移除任务
    const running = tasks.filter((t) => t.status === 'running');
    const activePool = running.length > 0 ? running : tasks.filter((t) => t.status !== 'removed');
    return activePool.slice(0, 3);
  }, [expanded, tasks]);

  const titleOf = (task: LiveTaskMonitorItem) => {
    const named = (task.task_name || '').trim();
    if (named) return named;
    return task.strategy_name || task.task_id;
  };

  if (loading && tasks.length === 0) {
    return <StrategyMonitorSkeleton />;
  }

  return (
    <motion.div
      className={`panel-card bg-white border border-slate-200 shadow-sm relative ${expanded ? 'panel-card-expanded bg-white' : ''}`}
      onHoverStart={() => setIsHovered(true)}
      onHoverEnd={() => setIsHovered(false)}
      whileHover={expanded ? undefined : { scale: 1.02 }}
      transition={{ duration: 0.2 }}
      style={expanded ? { height: '100%', overflow: 'hidden' } : undefined}
    >
      <style>{`.strategy-modal-surface { border-radius: 12px; }`}</style>

      <div className="relative mb-3.5 z-10">
        <div className="text-center px-8">
          <h3 className="text-base font-black text-slate-800 inline-flex items-center gap-2">
            任务监控
          </h3>
          <p className="text-[10px] font-bold text-slate-400 uppercase tracking-widest mt-0.5">
            MODEL + STRATEGY TASKS
          </p>
        </div>

        <div className="absolute top-[-4px] right-[-4px] flex gap-1">
          {expanded && (
            <motion.button
              onClick={onCloseExpand}
              className="p-2 hover:bg-white/60 rounded-xl transition-colors shadow-sm bg-white/30 border border-white/60"
              whileHover={{ scale: 1.06 }}
              whileTap={{ scale: 0.95 }}
              title="关闭"
            >
              <X className="w-4 h-4 text-slate-500" />
            </motion.button>
          )}
          <motion.button
            onClick={() => void refresh()}
            className="p-2 hover:bg-white/60 rounded-xl transition-colors shadow-sm bg-white/30 border border-white/60"
            whileHover={{ scale: 1.1, rotate: 180 }}
            whileTap={{ scale: 0.95 }}
            title="刷新任务数据"
          >
            <RefreshCw className="w-4 h-4 text-slate-500" />
          </motion.button>
        </div>
      </div>

      <div className="grid grid-cols-4 gap-1.5 mb-2.5 relative z-10 strategy-modal-surface">
        <div className="bg-slate-50 rounded-xl p-1 border border-slate-100/80 text-center">
          <div className="w-5.5 h-5.5 bg-indigo-50 rounded-lg flex items-center justify-center mx-auto mb-1">
            <Activity className="w-3 h-3 text-indigo-500" />
          </div>
          <p className="text-[9px] text-slate-400 font-bold uppercase leading-tight">总任务</p>
          <p className="text-xs font-black text-slate-800">{stats.totalTasks}</p>
        </div>
        <div className="bg-slate-50 rounded-xl p-1 border border-slate-100/80 text-center">
          <div className="w-5.5 h-5.5 bg-emerald-50 rounded-lg flex items-center justify-center mx-auto mb-1">
            <CheckCircle className="w-3 h-3 text-emerald-500" />
          </div>
          <p className="text-[9px] text-slate-400 font-bold uppercase leading-tight">运行中</p>
          <p className="text-xs font-black text-emerald-600">{stats.activeTasks}</p>
        </div>
        <div className="bg-slate-50 rounded-xl p-1 border border-slate-100/80 text-center">
          <div className="w-5.5 h-5.5 bg-slate-200/50 rounded-lg flex items-center justify-center mx-auto mb-1">
            <Clock className="w-3 h-3 text-slate-400" />
          </div>
          <p className="text-[9px] text-slate-400 font-bold uppercase leading-tight">已停止</p>
          <p className="text-xs font-black text-slate-500">{stats.stoppedTasks}</p>
        </div>
        <div className="bg-slate-50 rounded-xl p-1 border border-slate-100/80 text-center">
          <div className="w-5.5 h-5.5 bg-slate-100 rounded-lg flex items-center justify-center mx-auto mb-1">
            <History className="w-3 h-3 text-slate-400" />
          </div>
          <p className="text-[9px] text-slate-400 font-bold uppercase leading-tight">已移除</p>
          <p className="text-xs font-black text-slate-500">{stats.removedTasks}</p>
        </div>
      </div>

      <div className="bg-slate-50 border border-slate-100 rounded-xl p-2.5 mb-2.5 relative z-10 strategy-modal-surface shadow-sm text-center">
        <div className="grid grid-cols-3 gap-2 items-center">
          <div>
            <p className="text-[10px] font-bold text-slate-400 uppercase tracking-wider leading-tight">总收益率</p>
            <p className={`text-xl font-black leading-tight ${stats.totalReturn >= 0 ? 'text-[var(--profit-primary)]' : 'text-[var(--loss-primary)]'}`}>
              {stats.totalReturn >= 0 ? '+' : ''}{stats.totalReturn}%
            </p>
          </div>
          <div>
            <p className="text-[10px] font-bold text-slate-400 uppercase tracking-wider leading-tight">今日收益</p>
            <p className={`text-xl font-black leading-tight ${stats.todayReturn >= 0 ? 'text-[var(--profit-primary)]' : 'text-[var(--loss-primary)]'}`}>
              {stats.todayReturn >= 0 ? '+' : ''}{stats.todayReturn}%
            </p>
          </div>
          <div>
            <p className="text-[10px] font-bold text-slate-400 uppercase tracking-wider leading-tight">今日盈亏</p>
            <p className={`text-xl font-black leading-tight ${stats.todayPnL >= 0 ? 'text-[var(--profit-primary)]' : 'text-[var(--loss-primary)]'}`}>
              ¥{formatAmount(stats.todayPnL).replace(/^\+/, '')}
            </p>
          </div>
        </div>
        <p className="mt-1.5 text-[10px] text-slate-400">汇总仅统计运行中任务（资金加权）</p>
      </div>

      <div className="flex-1 min-h-0 relative z-10 flex flex-col bg-slate-50/50 border border-slate-100 rounded-xl p-2 strategy-modal-surface">
        <h4 className="text-[10px] font-black text-slate-400 uppercase tracking-widest mb-2 px-2 text-center">
          {expanded ? 'ALL TASKS' : 'RUNNING TASKS'}
        </h4>
        <div className={`flex-1 overflow-y-auto space-y-2 custom-scrollbar pr-1 ${expanded ? 'max-h-[50vh]' : ''}`}>
          {visibleTasks.length > 0 ? (
            visibleTasks.map((task) => {
              const cfg = STATUS_CONFIG[task.status] || STATUS_CONFIG.stopped;
              const { color, bg, Icon, text } = cfg;
              return (
                <motion.div
                  key={task.task_id}
                  className="flex items-center justify-between py-1.5 px-2 rounded-xl transition-colors bg-white border border-slate-100 shadow-sm"
                  whileHover={{ backgroundColor: '#f1f5f9', borderColor: '#e2e8f0' }}
                  initial={{ opacity: 0, y: 10 }}
                  animate={{ opacity: 1, y: 0 }}
                >
                  <div className="flex items-center space-x-2 flex-1 min-w-0">
                    <div className={`w-6 h-6 rounded-lg flex items-center justify-center flex-shrink-0 ${bg}`}>
                      <Icon className={`w-3.5 h-3.5 ${color}`} />
                    </div>
                    <div className="flex-1 min-w-0">
                      <p className="text-sm font-bold text-slate-800 truncate leading-snug">{titleOf(task)}</p>
                      <div className="mt-0.5 truncate text-[10px] text-slate-500">
                        {task.strategy_name}
                        {task.model_id ? ` · ${task.model_id}` : ''}
                      </div>
                      <div className="flex items-center space-x-1.5 mt-1">
                        <span className={`text-[9px] px-1.5 py-0.5 rounded-md font-bold uppercase leading-none ${bg} ${color}`}>
                          {text}
                        </span>
                        {task.trading_permission ? (
                          <span className="text-[9px] font-bold uppercase leading-none text-slate-400">
                            {task.trading_permission}
                          </span>
                        ) : null}
                      </div>
                    </div>
                  </div>
                  <div className="text-right flex-shrink-0 ml-2">
                    <p className={`text-sm font-black leading-tight ${task.total_return >= 0 ? 'text-[var(--profit-primary)]' : 'text-[var(--loss-primary)]'}`}>
                      {formatPct(task.total_return)}
                    </p>
                    <p className="text-[10px] font-bold text-slate-400 leading-tight mt-0.5">
                      {formatPct(task.today_return)}
                    </p>
                  </div>
                </motion.div>
              );
            })
          ) : (
            <div className="flex flex-col items-center justify-center py-8 text-center">
              <Activity className="w-8 h-8 text-slate-200 mb-2" />
              <p className="text-[10px] font-bold text-slate-400 uppercase tracking-wider">
                {expanded ? '暂无任务' : '暂无运行中任务'}
              </p>
            </div>
          )}
        </div>
      </div>

      {!expanded && (
        <motion.button
          onClick={onExpand}
          className="w-full mt-2.5 py-2 px-4 bg-slate-800 text-white rounded-xl font-bold text-sm hover:bg-slate-900 transition-colors relative z-10 shadow-lg shadow-slate-200"
          whileHover={{ scale: 1.02 }}
          whileTap={{ scale: 0.98 }}
        >
          查看所有任务
        </motion.button>
      )}
    </motion.div>
  );
};
