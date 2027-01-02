import React, { useCallback, useEffect, useRef, useState } from 'react';
import { History, RefreshCw } from 'lucide-react';
import { message } from 'antd';
import { clsx } from 'clsx';
import { modelTrainingService } from '../../../services/modelTrainingService';

interface CoverageResp {
  gap_dates?: string[];
  is_up_to_date?: boolean;
  factor_stale?: boolean;
  reason?: string;
}

interface BackfillStatusResp {
  status?: string;
  progress?: number;
  appended?: number;
  failed?: number;
  error?: string;
}

export interface InferenceBackfillBarProps {
  modelId: string;
  isSystemModel?: boolean;
  onCompleted?: () => void;
  /** 由外部主按钮「立即执行截面推理」驱动时的运行态与进度 */
  externalBackfilling?: boolean;
  externalProgress?: number;
  /** 外部补全完成后递增，自动刷新覆盖天数 */
  refreshKey?: number;
}

const getStorageKey = (modelId: string) => `qm:backfill:${modelId}`;

export const InferenceBackfillBar: React.FC<InferenceBackfillBarProps> = ({
  modelId,
  onCompleted,
  externalBackfilling = false,
  externalProgress = 0,
  refreshKey = 0,
}) => {
  const activeModelRef = useRef<string>(modelId);
  const pollTimerRef = useRef<number | null>(null);
  const onCompletedRef = useRef(onCompleted);
  onCompletedRef.current = onCompleted;

  const [loading, setLoading] = useState(false);
  const [gapCount, setGapCount] = useState<number | null>(null);
  const [backfilling, setBackfilling] = useState(false);
  const [progress, setProgress] = useState(0);

  const clearPoll = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const loadCoverage = useCallback(async (targetModelId: string) => {
    if (!targetModelId) return;
    setLoading(true);
    try {
      const data = (await modelTrainingService.getInferenceCoverage(
        targetModelId
      )) as CoverageResp;
      if (activeModelRef.current !== targetModelId) return;
      const gaps = Array.isArray(data?.gap_dates) ? data.gap_dates.length : 0;
      setGapCount(gaps);
    } catch {
      if (activeModelRef.current === targetModelId) {
        setGapCount(null);
      }
    } finally {
      if (activeModelRef.current === targetModelId) {
        setLoading(false);
      }
    }
  }, []);

  const pollStatus = useCallback(
    (targetModelId: string, taskId: string) => {
      clearPoll();
      const tick = async () => {
        if (activeModelRef.current !== targetModelId) return;
        try {
          const st = (await modelTrainingService.getBackfillStatus(
            targetModelId,
            taskId
          )) as BackfillStatusResp;
          if (activeModelRef.current !== targetModelId) return;
          const pct = Math.max(0, Math.min(100, Math.round(Number(st?.progress ?? 0))));
          setProgress(pct);
          if (st?.status === 'running') {
            pollTimerRef.current = window.setTimeout(() => {
              void tick();
            }, 2000);
            return;
          }
          localStorage.removeItem(getStorageKey(targetModelId));
          setBackfilling(false);
          if (st?.status === 'completed') {
            setProgress(100);
            message.success('历史推理补全完成');
          } else if (st?.status === 'partial') {
            message.warning(st?.error || '历史推理部分补全完成');
          } else if (st?.status === 'failed') {
            message.error(st?.error || '历史推理补全失败');
          }
          void loadCoverage(targetModelId);
          onCompletedRef.current?.();
        } catch {
          localStorage.removeItem(getStorageKey(targetModelId));
          if (activeModelRef.current === targetModelId) {
            setBackfilling(false);
            void loadCoverage(targetModelId);
          }
        }
      };
      void tick();
    },
    [clearPoll, loadCoverage]
  );

  // 外部正在驱动补全时，停止本地恢复轮询，避免双倍请求
  useEffect(() => {
    if (externalBackfilling) {
      clearPoll();
      setBackfilling(false);
    }
  }, [externalBackfilling, clearPoll]);

  useEffect(() => {
    activeModelRef.current = modelId;
    clearPoll();
    setBackfilling(false);
    setProgress(0);
    setGapCount(null);

    if (!modelId) return;
    void loadCoverage(modelId);

    if (!externalBackfilling) {
      const storedTaskId = localStorage.getItem(getStorageKey(modelId))?.trim() || '';
      if (storedTaskId) {
        setBackfilling(true);
        pollStatus(modelId, storedTaskId);
      }
    }

    return () => {
      clearPoll();
    };
  }, [modelId, refreshKey, clearPoll, loadCoverage, pollStatus]);

  if (!modelId) return null;

  const isRunning = backfilling || externalBackfilling;
  const displayProgress = externalBackfilling ? externalProgress : progress;

  return (
    <div className="rounded-xl border border-slate-200/80 bg-[#f6f8fa] px-3 py-2.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          {isRunning ? (
            <RefreshCw size={13} className="shrink-0 animate-spin text-[#007aff]" />
          ) : (
            <History
              size={13}
              className={clsx(
                'shrink-0',
                gapCount != null && gapCount > 0 ? 'text-amber-500' : 'text-slate-400'
              )}
            />
          )}
          <div className="min-w-0">
            <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
              历史覆盖
            </div>
            <div className="truncate text-xs font-bold text-slate-800">
              {isRunning ? (
                <span className="font-mono text-[#007aff]">补全中 {displayProgress}%</span>
              ) : loading && gapCount === null ? (
                <span className="text-slate-400">检测中…</span>
              ) : gapCount === null ? (
                <span className="text-slate-400">暂无覆盖信息</span>
              ) : gapCount > 0 ? (
                <span className="flex items-center gap-1.5">
                  <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" />
                  <span>
                    落后 <span className="font-mono text-amber-700">{gapCount}</span> 天
                  </span>
                </span>
              ) : (
                <span className="flex items-center gap-1.5">
                  <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" />
                  <span>已同步最新</span>
                </span>
              )}
            </div>
          </div>
        </div>
      </div>

      {isRunning && (
        <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-slate-200">
          <div
            className="h-full rounded-full bg-gradient-to-r from-orange-300 via-sky-400 to-[#007aff] transition-all duration-300"
            style={{ width: `${Math.max(4, displayProgress)}%` }}
          />
        </div>
      )}
    </div>
  );
};

export default InferenceBackfillBar;
