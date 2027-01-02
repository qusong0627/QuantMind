import React from 'react';
import { DEFAULT_REBALANCE_DAYS } from '../../../shared/qlib/rebalance';
import type { ExecutionConfig, LiveTradeConfig, TradeWeekday, TradingSession } from '../../../types/liveTrading';
import type { ValidationIssue } from '../utils/liveTradeConfigValidation';
import {
  SESSION_RANGES,
  syncSessionsToTimes,
} from '../utils/liveTradeConfigValidation';
import {
  StockPoolSelectField,
  type StockPoolSelection,
} from '../../../components/backtest/StockPoolSelectField';

type Props = {
  executionConfig: ExecutionConfig;
  liveTradeConfig: LiveTradeConfig;
  onExecutionConfigChange: (val: ExecutionConfig) => void;
  onLiveTradeConfigChange: (val: LiveTradeConfig) => void;
  validationIssues?: ValidationIssue[];
};

const WEEKDAYS: TradeWeekday[] = ['MON', 'TUE', 'WED', 'THU', 'FRI'];
const SESSIONS: TradingSession[] = ['AM', 'PM'];

const SESSION_DEFAULTS: Record<string, { sell_time: string; buy_time: string }> = {
  AM: { sell_time: '09:30', buy_time: '09:35' },
  PM: { sell_time: '14:30', buy_time: '14:45' },
  'AM,PM': { sell_time: '09:30', buy_time: '09:35' },
};

function isTimeInSessions(time: string, sessions: TradingSession[]): boolean {
  const hhmm = time.length >= 5 ? time.slice(0, 5) : time;
  return sessions.some((s) => {
    const [start, end] = SESSION_RANGES[s];
    return hhmm >= start && hhmm <= end;
  });
}

const fieldError = (issues: ValidationIssue[] | undefined, field: string) =>
  issues?.find((item) => item.field === field)?.message;

const controlClassName =
  'h-9 w-full rounded-lg border border-slate-200 bg-white px-3 text-sm text-slate-800 outline-none transition-colors hover:border-slate-300 focus:border-[#007aff]/50 focus:ring-2 focus:ring-[#007aff]/25/10 disabled:bg-slate-50 disabled:text-slate-400';

const FieldLabel: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div className="mb-1 text-[11px] font-medium text-slate-500">{children}</div>
);

const SectionHeader: React.FC<{ title: string; subtitle?: string }> = ({ title, subtitle }) => (
  <div className="mb-3 flex items-baseline justify-between gap-2">
    <div className="flex items-center gap-1.5">
      <span className="h-3 w-0.5 rounded-full bg-[#007aff]" />
      <span className="text-xs font-semibold text-slate-800">{title}</span>
    </div>
    {subtitle && <span className="text-[11px] text-slate-400">{subtitle}</span>}
  </div>
);

const LiveTradeConfigForm: React.FC<Props> = ({
  liveTradeConfig,
  onLiveTradeConfigChange,
  validationIssues,
}) => {
  const updateLive = (patch: Partial<LiveTradeConfig>) => {
    onLiveTradeConfigChange({ ...liveTradeConfig, ...patch });
  };

  /** 改买卖时点时自动勾选对应执行时段，避免「下午时间 + 上午时段」被后端拒绝。 */
  const updateTradeTimes = (patch: Partial<Pick<LiveTradeConfig, 'sell_time' | 'buy_time'>>) => {
    const sell_time = patch.sell_time ?? liveTradeConfig.sell_time;
    const buy_time = patch.buy_time ?? liveTradeConfig.buy_time;
    const enabled_sessions = syncSessionsToTimes(
      liveTradeConfig.enabled_sessions || [],
      sell_time,
      buy_time,
    );
    updateLive({ ...patch, sell_time, buy_time, enabled_sessions });
  };

  const handleScheduleTypeChange = (value: LiveTradeConfig['schedule_type']) => {
    if (value === 'weekly') {
      const currentDays = liveTradeConfig.trade_weekdays || [];
      updateLive({
        schedule_type: value,
        trade_weekdays: currentDays.length > 0 ? currentDays : ['MON'],
      });
      return;
    }
    updateLive({ schedule_type: value });
  };

  const poolRef = liveTradeConfig.pool_id?.trim() || null;
  const poolSelection: StockPoolSelection | null = poolRef
    ? {
        poolId: null,
        code: poolRef.replace(/^pool:/, ''),
        name: liveTradeConfig.pool_name?.trim() || poolRef.replace(/^pool:/, ''),
        ref: poolRef,
      }
    : null;

  const sessionRangeText = liveTradeConfig.enabled_sessions
    .slice()
    .sort()
    .map((s) => `${SESSION_RANGES[s][0]}–${SESSION_RANGES[s][1]}`)
    .join(' / ');

  return (
    <div className="space-y-3">
      {/* 第一行：调仓节奏 | 买卖时点（等高等宽） */}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <section className="flex flex-col rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm">
          <SectionHeader title="调仓节奏" subtitle={sessionRangeText || undefined} />
          <div className="grid grid-cols-2 gap-2.5">
            <label>
              <FieldLabel>调度方式</FieldLabel>
              <select
                className={controlClassName}
                value={liveTradeConfig.schedule_type}
                onChange={(e) => handleScheduleTypeChange(e.target.value as LiveTradeConfig['schedule_type'])}
              >
                <option value="interval">按交易日间隔</option>
                <option value="weekly">按周执行</option>
              </select>
            </label>

            {liveTradeConfig.schedule_type === 'interval' ? (
              <label>
                <FieldLabel>调仓周期</FieldLabel>
                <select
                  className={controlClassName}
                  value={liveTradeConfig.rebalance_days ?? DEFAULT_REBALANCE_DAYS}
                  onChange={(e) => updateLive({ rebalance_days: Number(e.target.value) as 1 | 3 | 5 | 10 | 20 })}
                >
                  {[1, 3, 5, 10, 20].map((v) => (
                    <option key={v} value={v}>
                      每 {v} 个交易日
                    </option>
                  ))}
                </select>
                {fieldError(validationIssues, 'rebalance_days') && (
                  <div className="mt-1 text-[10px] text-red-500">{fieldError(validationIssues, 'rebalance_days')}</div>
                )}
              </label>
            ) : (
              <div>
                <FieldLabel>每周调仓日</FieldLabel>
                <div className="grid h-9 grid-cols-5 gap-1">
                  {WEEKDAYS.map((day) => {
                    const selected = !!liveTradeConfig.trade_weekdays?.includes(day);
                    return (
                      <button
                        type="button"
                        key={day}
                        className={`rounded-full border text-[10px] font-medium transition-colors ${
                          selected
                            ? 'border-[#007aff]/20 bg-[#f2f2f7] text-[#007aff]'
                            : 'border-slate-200 bg-white text-slate-500 hover:border-slate-300'
                        }`}
                        onClick={() => {
                          const current = liveTradeConfig.trade_weekdays || [];
                          updateLive({
                            trade_weekdays: selected ? current.filter((item) => item !== day) : [...current, day],
                          });
                        }}
                      >
                        {day}
                      </button>
                    );
                  })}
                </div>
                {fieldError(validationIssues, 'trade_weekdays') && (
                  <div className="mt-1 text-[10px] text-red-500">{fieldError(validationIssues, 'trade_weekdays')}</div>
                )}
              </div>
            )}
          </div>

          <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2.5">
            <span className="text-[11px] font-medium text-slate-500">执行时段</span>
            <div className="flex items-center gap-1.5">
              {SESSIONS.map((session) => {
                const selected = liveTradeConfig.enabled_sessions[0] === session && liveTradeConfig.enabled_sessions.length === 1;
                const isActive = selected || (liveTradeConfig.enabled_sessions.length !== 1 && liveTradeConfig.enabled_sessions.includes(session) && session === 'AM');
                return (
                  <button
                    type="button"
                    key={session}
                    className={`rounded-full border px-3.5 py-1 text-[11px] font-medium transition-colors ${
                      isActive
                        ? 'border-[#007aff]/20 bg-[#f2f2f7] text-[#007aff]'
                        : 'border-slate-200 bg-white text-slate-500 hover:border-slate-300'
                    }`}
                    onClick={() => {
                      const next: TradingSession[] = [session];
                      const defaults = SESSION_DEFAULTS[session];
                      const patch: Partial<LiveTradeConfig> = { enabled_sessions: next };
                      if (!isTimeInSessions(liveTradeConfig.sell_time, next)) {
                        patch.sell_time = defaults.sell_time;
                      }
                      if (!isTimeInSessions(liveTradeConfig.buy_time, next)) {
                        patch.buy_time = defaults.buy_time;
                      }
                      const newSell = patch.sell_time ?? liveTradeConfig.sell_time;
                      const newBuy = patch.buy_time ?? liveTradeConfig.buy_time;
                      if (newSell >= newBuy) {
                        patch.sell_time = defaults.sell_time;
                        patch.buy_time = defaults.buy_time;
                      }
                      updateLive(patch);
                    }}
                  >
                    {session === 'AM' ? '上午' : '下午'}
                  </button>
                );
              })}
            </div>
          </div>
          {fieldError(validationIssues, 'enabled_sessions') && (
            <div className="mt-1 text-[10px] text-red-500">{fieldError(validationIssues, 'enabled_sessions')}</div>
          )}
        </section>

        <section className="flex flex-col rounded-xl border border-slate-200 bg-white p-3.5 shadow-sm">
          <SectionHeader title="买卖时点" subtitle="自动同步对应执行时段" />
          <div className="grid grid-cols-2 gap-2.5">
            <label>
              <FieldLabel>卖出时间</FieldLabel>
              <input
                type="time"
                className={`${controlClassName} tabular-nums ${
                  !isTimeInSessions(liveTradeConfig.sell_time, liveTradeConfig.enabled_sessions)
                    ? 'border-red-400 bg-red-50'
                    : ''
                }`}
                value={liveTradeConfig.sell_time}
                min={liveTradeConfig.enabled_sessions.includes('AM') ? '09:30' : '13:00'}
                max={liveTradeConfig.enabled_sessions.includes('PM') ? '15:00' : '11:30'}
                onChange={(e) => updateTradeTimes({ sell_time: e.target.value })}
              />
              {fieldError(validationIssues, 'sell_time') && (
                <div className="mt-1 text-[10px] text-red-500">{fieldError(validationIssues, 'sell_time')}</div>
              )}
            </label>

            <label>
              <FieldLabel>买入时间</FieldLabel>
              <input
                type="time"
                className={`${controlClassName} tabular-nums ${
                  !isTimeInSessions(liveTradeConfig.buy_time, liveTradeConfig.enabled_sessions)
                    ? 'border-red-400 bg-red-50'
                    : ''
                }`}
                value={liveTradeConfig.buy_time}
                min={liveTradeConfig.enabled_sessions.includes('AM') ? '09:30' : '13:00'}
                max={liveTradeConfig.enabled_sessions.includes('PM') ? '15:00' : '11:30'}
                onChange={(e) => updateTradeTimes({ buy_time: e.target.value })}
              />
              {fieldError(validationIssues, 'buy_time') && (
                <div className="mt-1 text-[10px] text-red-500">{fieldError(validationIssues, 'buy_time')}</div>
              )}
            </label>
          </div>

          <div className="mt-3 flex items-center justify-between border-t border-slate-100 pt-2.5">
            <span className="text-[11px] font-medium text-slate-500">执行顺序</span>
            <label className="inline-flex cursor-pointer items-center gap-2 rounded-full border border-slate-200 bg-slate-50/70 px-3.5 py-1 transition-colors hover:border-[#007aff]/25">
              <input
                type="checkbox"
                className="h-3.5 w-3.5 accent-[#007aff]"
                checked={liveTradeConfig.sell_first}
                onChange={(e) => updateLive({ sell_first: e.target.checked })}
              />
              <span className="text-[11px] font-medium text-slate-700">先卖后买</span>
            </label>
          </div>
        </section>
      </div>

      {/* 股票池（通栏紧凑条） */}
      <section className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-slate-50/70 px-3.5 py-2.5">
        <div className="flex items-center gap-2">
          <span className="h-3 w-0.5 rounded-full bg-[#007aff]" />
          <span className="text-xs font-semibold text-slate-800">股票池过滤</span>
          <span className="text-[11px] text-slate-400">可选，留空则默认全市场（不过滤模型信号）</span>
        </div>
        <StockPoolSelectField
          value={poolSelection}
          onChange={(next) =>
            updateLive({ pool_id: next?.ref || null, pool_name: next?.name || null })
          }
          title="模拟交易股票池"
        />
      </section>
    </div>
  );
};

export default LiveTradeConfigForm;
