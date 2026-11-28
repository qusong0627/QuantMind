/** 一条哨兵提醒（首页卡片与提醒页共用）。
 *  severity: critical / warn / info → 红 / 黄 / 靛；文案只说「提醒」不写买卖。
 */

import React from 'react';
import type { HoldingAlert } from './api';
import { timeAgo } from './time';

const SEV: Record<string, { dot: string; chip: string; label: string }> = {
  critical: { dot: 'bg-rose-500', chip: 'bg-rose-50 text-rose-600', label: '严重' },
  warning: { dot: 'bg-amber-500', chip: 'bg-amber-50 text-amber-700', label: '警告' },
  info: { dot: 'bg-indigo-400', chip: 'bg-indigo-50 text-indigo-700', label: '提示' },
};

/** 后端落库用 warning，服务内部等级表用 warn——两种都要认 */
const sevOf = (severity: string) => (severity === 'warn' ? SEV.warning : SEV[severity] ?? SEV.info);

export const AlertRow: React.FC<{
  alert: HoldingAlert;
  onDismiss?: () => void;
  dismissing?: boolean;
  /** 首页卡片用紧凑版：不显示正文，只留标题+标的+时间 */
  compact?: boolean;
}> = ({ alert, onDismiss, dismissing = false, compact = false }) => {
  const sev = sevOf(alert.severity);
  return (
    <div className="flex items-start gap-2 py-1.5">
      <span className={`mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full ${sev.dot}`} aria-hidden />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span className="min-w-0 flex-1 truncate text-[12.5px] font-semibold text-slate-800">
            {alert.title}
          </span>
          <span className={`shrink-0 rounded px-1 py-0.5 text-[9px] font-bold ${sev.chip}`}>
            {sev.label}
          </span>
        </div>
        <div className="mt-0.5 flex items-center gap-1.5 text-[10px] text-slate-500">
          {alert.stockName || alert.symbol ? (
            <span className="min-w-0 truncate">
              {alert.stockName || alert.symbol}
              <span className="m-num ml-1 text-slate-400">{alert.symbol}</span>
            </span>
          ) : null}
          <span className="shrink-0 text-slate-400">{timeAgo(alert.createdAt)}</span>
        </div>
        {alert.content && !compact ? (
          <div className="mt-0.5 line-clamp-2 text-[11px] leading-relaxed text-slate-500">
            {alert.content}
          </div>
        ) : null}
      </div>
      {onDismiss ? (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onDismiss();
          }}
          disabled={dismissing}
          className="m-hit h-9 w-auto shrink-0 self-start rounded-lg border border-slate-200 px-2 text-[11px] font-semibold text-slate-500 disabled:opacity-40"
        >
          {dismissing ? '…' : '忽略'}
        </button>
      ) : null}
    </div>
  );
};
