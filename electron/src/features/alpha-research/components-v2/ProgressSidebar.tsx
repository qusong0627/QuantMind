import React from 'react';
import { Card, CardContent } from './ui/Card';
import { Badge } from './ui/Badge';
import { ExecutionProgress, TaskStatus } from '../types-v2';
import { AlertCircle, Zap } from 'lucide-react';
import { formatNumber } from '../utils-v2';

interface ProgressSidebarProps {
  progress: ExecutionProgress;
  status?: TaskStatus;
  /** 已落库因子数（来自后端结构化因子，真实数据） */
  factorCount?: number;
  /** 最佳因子 RankIC；挖掘只产出 IC/RankIC/ICIR，其余收益类指标要等回补任务 */
  bestRankIc?: number | null;
  bestFactorName?: string | null;
}

export const ProgressSidebar: React.FC<ProgressSidebarProps> = ({
  progress,
  status,
  factorCount = 0,
  bestRankIc = null,
  bestFactorName = null,
}) => {
  const isFailed = status === 'failed';
  return (
    <div className="space-y-3">
      <Card className="glass card-hover animate-fade-in-left">
        <CardContent className="p-3">
          <div className="flex items-center justify-between mb-2 gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <div className={`p-2 rounded-lg shrink-0 ${isFailed ? 'bg-red-50' : 'bg-indigo-50'}`}>
                {isFailed ? (
                  <AlertCircle className="h-4 w-4 text-red-600" />
                ) : (
                  <Zap className="h-4 w-4 text-indigo-600 animate-pulse" />
                )}
              </div>
              <div className="min-w-0">
                <div className={`text-sm font-bold break-words ${isFailed ? 'text-red-700' : 'text-slate-800'}`}>
                  {progress.message || '准备中...'}
                </div>
                <div className="text-[10px] text-slate-500">
                  Round {progress.currentRound + 1}/{progress.totalRounds}
                </div>
              </div>
            </div>
            <Badge variant="default" className={`text-xs font-mono shrink-0 ${isFailed ? 'bg-red-50 text-red-700 border-red-200' : ''}`}>
              {progress.progress.toFixed(0)}%
            </Badge>
          </div>
          <div className="relative h-1.5 rounded-full overflow-hidden bg-slate-100">
            <div
              className={`absolute left-0 top-0 h-full transition-all duration-500 ${isFailed ? 'bg-red-500' : 'bg-indigo-600'}`}
              style={{ width: `${progress.progress}%` }}
            />
          </div>

          <div className="mt-3 space-y-1.5 border-t border-border/40 pt-2 text-[11px]">
            <div className="flex items-center justify-between gap-2">
              <span className="text-muted-foreground">已产出因子</span>
              <span className="font-mono font-semibold">{factorCount}</span>
            </div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-muted-foreground">
                最佳 RankIC{bestFactorName ? ` · ${bestFactorName}` : ''}
              </span>
              <span className="font-mono font-semibold">
                {formatNumber(bestRankIc, 4)}
              </span>
            </div>
          </div>
        </CardContent>
      </Card>
    </div>
  );
};
