/**
 * 手机端因子挖掘：任务卡片与台账行。
 *
 * 从 `AlphaMiningPage.tsx` 拆出（页面主文件曾超过 800 行）：这里是运行/排队
 * 任务在「挖掘」置顶区和「任务」台账里的两种密度，共用同一套状态文案、
 * 进度钳制与方向回退。停止按钮只负责上抛，调用/错误处理留在页面。
 */

import React from 'react';
import { Loader2, PauseCircle, Square } from 'lucide-react';
import type { Task } from '../features/alpha-research/types-v2';

export const STATUS_LABEL: Record<string, string> = {
  running: '运行中',
  queued: '排队中',
  completed: '已完成',
  failed: '失败',
  idle: '空闲',
};

export const STATUS_CLASS: Record<string, string> = {
  running: 'bg-blue-50 text-blue-700 border-blue-100',
  queued: 'bg-amber-50 text-amber-700 border-amber-100',
  completed: 'bg-emerald-50 text-emerald-700 border-emerald-100',
  failed: 'bg-rose-50 text-rose-600 border-rose-100',
  idle: 'bg-slate-50 text-slate-500 border-slate-200',
};

export const fmtTime = (iso: string): string => {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
};

/** 方向文本为空（非 LLM 算法）时退回进度消息，避免任务卡没有标题 */
export const taskDirection = (task: Task): string =>
  task.config?.userInput?.trim() || task.progress?.message || '挖掘任务';

export const taskProgress = (task: Task): number =>
  Math.min(100, Math.max(0, task.progress?.progress ?? 0));

/** 运行/排队卡片（挖掘页置顶） */
export const TaskCard: React.FC<{
  task: Task;
  stopping: boolean;
  onStop: () => void;
  onOpenFactors: () => void;
}> = ({ task, stopping, onStop, onOpenFactors }) => {
  const progress = taskProgress(task);
  const isRunning = task.status === 'running';
  const isQueued = task.status === 'queued';
  return (
    <div className="m-card px-4 py-3">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="line-clamp-2 text-[12px] font-bold leading-snug text-slate-800">
            {taskDirection(task)}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
            <span
              className={`rounded border px-1.5 py-0.5 font-bold ${STATUS_CLASS[task.status] || STATUS_CLASS.idle}`}
            >
              {STATUS_LABEL[task.status] || task.status}
              {isQueued && task.queuePosition ? ` · 第 ${task.queuePosition} 位` : ''}
            </span>
            <span>{task.config?.universe || '—'}</span>
            <span className="text-slate-300">·</span>
            <span>{fmtTime(task.createdAt)}</span>
          </div>
        </div>
        {isRunning || isQueued ? (
          <button
            type="button"
            onClick={onStop}
            disabled={stopping}
            className="m-hit shrink-0 gap-1 rounded-full border border-rose-100 bg-rose-50 px-2.5 text-[10px] font-bold text-rose-600 disabled:opacity-50"
          >
            {stopping ? <Loader2 size={12} className="animate-spin" /> : <Square size={11} />}
            停止
          </button>
        ) : (
          <button
            type="button"
            onClick={onOpenFactors}
            className="m-hit shrink-0 gap-1 rounded-full border border-indigo-100 bg-indigo-50 px-2.5 text-[10px] font-bold text-indigo-600"
          >
            因子
          </button>
        )}
      </div>
      {(isRunning || isQueued) && (
        <div className="mt-2">
          <div className="h-1.5 overflow-hidden rounded-full bg-slate-100">
            <div
              className={`h-full rounded-full transition-all duration-500 ${
                isRunning ? 'bg-blue-500' : 'bg-amber-400'
              }`}
              style={{ width: `${Math.max(2, progress)}%` }}
            />
          </div>
          <div className="mt-1 flex items-center justify-between text-[10px] text-slate-400">
            <span className="truncate">{task.progress?.message || '等待进度…'}</span>
            <span className="m-num shrink-0">{progress}%</span>
          </div>
        </div>
      )}
    </div>
  );
};

/** 任务台账一行（任务页） */
export const TaskRow: React.FC<{
  task: Task;
  stopping: boolean;
  onStop: () => void;
  onOpenFactors: () => void;
}> = ({ task, stopping, onStop, onOpenFactors }) => {
  const running = task.status === 'running' || task.status === 'queued';
  const factorCount = task.factors?.length ?? 0;
  return (
    <div className="px-4 py-3">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 flex-1">
          <div className="line-clamp-2 text-[12px] font-bold leading-snug text-slate-800">
            {taskDirection(task)}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[10px] text-slate-500">
            <span
              className={`rounded border px-1.5 py-0.5 font-bold ${STATUS_CLASS[task.status] || STATUS_CLASS.idle}`}
            >
              {STATUS_LABEL[task.status] || task.status}
            </span>
            <span>{fmtTime(task.createdAt)}</span>
            {factorCount > 0 && <span className="font-bold text-emerald-600">{factorCount} 个因子</span>}
            {task.status === 'running' && <span className="m-num">{taskProgress(task)}%</span>}
          </div>
          {task.status === 'failed' && task.progress?.message ? (
            <div className="mt-1 line-clamp-2 text-[10px] text-rose-500">{task.progress.message}</div>
          ) : null}
        </div>
        <div className="flex shrink-0 flex-col items-end gap-1">
          {running && (
            <button
              type="button"
              onClick={onStop}
              disabled={stopping}
              className="inline-flex items-center gap-1 rounded-full border border-rose-100 bg-rose-50 px-2 py-1 text-[10px] font-bold text-rose-600 disabled:opacity-50"
            >
              {stopping ? <Loader2 size={10} className="animate-spin" /> : <PauseCircle size={11} />}
              停止
            </button>
          )}
          {!running && factorCount > 0 && (
            <button
              type="button"
              onClick={onOpenFactors}
              className="inline-flex items-center gap-1 rounded-full border border-indigo-100 bg-indigo-50 px-2 py-1 text-[10px] font-bold text-indigo-600"
            >
              因子
            </button>
          )}
        </div>
      </div>
    </div>
  );
};
