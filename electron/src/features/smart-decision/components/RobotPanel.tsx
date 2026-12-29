import React from 'react';
import { AlertTriangle, Bot, RefreshCw, ShieldAlert, Target, Timer, Wallet } from 'lucide-react';
import type {
    SmartDecisionRobotIntent,
    SmartDecisionRobotOverview,
    SmartDecisionRobotTask,
} from '../../../services/realTradingService';
import { fmtPct, PILL_SM, TAG, TAG_MUTED } from './ui';

interface RobotPanelProps {
    data: SmartDecisionRobotOverview | null;
    loading: boolean;
    error: string | null;
    onRefresh: () => void;
}

const TASK_STATUS_META: Record<string, { label: string; className: string }> = {
    pending: { label: '排队中', className: 'border-slate-200 bg-slate-50 text-slate-600' },
    queued: { label: '排队中', className: 'border-slate-200 bg-slate-50 text-slate-600' },
    validating: { label: '校验中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    signal_loading: { label: '取信号', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    dispatching: { label: '派发中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    running: { label: '执行中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    completed: { label: '已完成', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    success: { label: '已完成', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    succeeded: { label: '已完成', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    partial: { label: '部分完成', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    failed: { label: '失败', className: 'border-red-200 bg-red-50 text-red-700' },
    cancelled: { label: '已取消', className: 'border-slate-200 bg-slate-100 text-slate-500' },
};

const PURPOSE_LABEL: Record<string, string> = {
    daily_rebalance: '每日调仓',
    intraday: '盘中控仓',
};

const SIDE_CLASS: Record<string, string> = {
    BUY: 'bg-emerald-50 text-emerald-700',
    SELL: 'bg-red-50 text-red-700',
};

const money = (value: number | null | undefined): string => {
    if (value === null || value === undefined || !Number.isFinite(Number(value))) return '--';
    return `¥${Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`;
};

const timeOf = (value?: string | null): string => {
    if (!value) return '--';
    const text = String(value);
    const idx = text.indexOf('T');
    if (idx >= 0) return text.slice(11, 19) || text.slice(idx + 1, idx + 9);
    const sp = text.indexOf(' ');
    return sp >= 0 ? text.slice(sp + 1, sp + 9) : text;
};

const StatusPill: React.FC<{ status?: string | null }> = ({ status }) => {
    const meta = TASK_STATUS_META[String(status || '').toLowerCase()] || {
        label: status || '--',
        className: 'border-slate-200 bg-slate-50 text-slate-600',
    };
    return <span className={`${PILL_SM} ${meta.className}`}>{meta.label}</span>;
};

const StatTile: React.FC<{
    icon: React.ReactNode;
    label: string;
    value: React.ReactNode;
    hint?: React.ReactNode;
    tone?: string;
}> = ({ icon, label, value, hint, tone = 'text-slate-900' }) => (
    <div className="min-w-0 rounded-xl border border-slate-200/80 bg-slate-50/70 px-3 py-2.5">
        <div className="flex items-center gap-1.5 text-[11px] font-bold text-slate-500">
            <span className="text-slate-400">{icon}</span>
            {label}
        </div>
        <div className={`mt-1 truncate font-mono sd-mono text-lg font-black leading-6 ${tone}`}>{value}</div>
        {hint && <div className="mt-0.5 truncate text-[11px] leading-4 text-slate-500">{hint}</div>}
    </div>
);

const Chip: React.FC<{ children: React.ReactNode }> = ({ children }) => (
    <span className="inline-flex h-6 items-center rounded-full border border-slate-200 bg-white px-2 text-[11px] font-semibold text-slate-600">
        {children}
    </span>
);

const RobotPanel: React.FC<RobotPanelProps> = ({ data, loading, error, onRefresh }) => {
    if (!data) {
        return (
            <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 text-xs text-slate-400">
                {error ? (
                    <div className="flex items-center gap-2 text-red-600">
                        <AlertTriangle size={14} />机器人状态读取失败：{error}
                    </div>
                ) : (
                    '正在读取机器人状态…'
                )}
                <button
                    type="button"
                    onClick={onRefresh}
                    className="inline-flex h-7 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-bold text-slate-600 hover:bg-slate-100"
                >
                    <RefreshCw size={12} className={loading ? 'animate-spin' : ''} />重试
                </button>
            </div>
        );
    }

    const policy = data.policy;
    const account = data.account;
    const drawdown = data.drawdown;
    const target = data.target;
    const holdings = target?.holdings || [];
    const exposurePct = (account.exposure * 100).toFixed(2);
    const targetExposurePct = (drawdown.target_exposure * 100).toFixed(0);
    const bandPct = (policy.intraday_band * 100).toFixed(0);
    const ddTierClass =
        drawdown.tier === 'stop'
            ? 'border-red-200 bg-red-50 text-red-700'
            : drawdown.tier === 'cut'
                ? 'border-amber-200 bg-amber-50 text-amber-700'
                : 'border-emerald-200 bg-emerald-50 text-emerald-700';

    return (
        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4">
            {error && (
                <div className="flex shrink-0 items-center gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-bold text-amber-700">
                    <AlertTriangle size={14} className="shrink-0" />刷新失败：{error}
                </div>
            )}
            {!data.enabled && (
                <div className="flex shrink-0 items-center gap-2 rounded-xl border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-bold text-amber-700">
                    <AlertTriangle size={14} className="shrink-0" />机器人已关闭（robot_enabled=false），自动巡检退回旧模式
                </div>
            )}

            <div className="flex shrink-0 items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2">
                    <span className={TAG}>ROBOT</span>
                    <span className="truncate text-sm font-black text-slate-800">自动交易机器人</span>
                    <span className={`${PILL_SM} ${data.auto_enabled ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-slate-200 bg-slate-100 text-slate-500'}`}>
                        {data.auto_enabled ? '自动巡检已开启' : '自动巡检未开启'}
                    </span>
                    <span className={`${PILL_SM} ${data.window_open ? 'border-indigo-200 bg-indigo-50 text-indigo-700' : 'border-slate-200 bg-slate-100 text-slate-500'}`}>
                        {data.window_open ? '交易窗口内' : '非交易时段'}
                    </span>
                </div>
                <button
                    type="button"
                    onClick={onRefresh}
                    className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-bold text-slate-600 hover:bg-slate-100"
                >
                    <RefreshCw size={12} className={loading ? 'animate-spin' : ''} />刷新
                </button>
            </div>

            <div className="grid shrink-0 grid-cols-2 gap-2 min-[1300px]:grid-cols-4">
                <StatTile
                    icon={<Wallet size={13} />}
                    label="当前仓位"
                    value={`${exposurePct}%`}
                    hint={`市值 ${money(account.market_value)} / 总资产 ${money(account.total_asset)}`}
                />
                <StatTile
                    icon={<ShieldAlert size={13} />}
                    label="目标敞口 · 回撤档位"
                    value={`${targetExposurePct}%`}
                    tone={drawdown.tier === 'stop' ? 'text-red-700' : drawdown.tier === 'cut' ? 'text-amber-700' : 'text-slate-900'}
                    hint={
                        <span className="inline-flex items-center gap-1.5">
                            <span className={`${PILL_SM} ${ddTierClass}`}>{drawdown.label}</span>
                            <span className="font-mono sd-mono">回撤 {(drawdown.ratio * 100).toFixed(2)}%</span>
                        </span>
                    }
                />
                <StatTile
                    icon={<Target size={13} />}
                    label="目标持仓"
                    value={`${target ? target.count : 0} / ${policy.target_positions}`}
                    hint={`每日新进 ${policy.daily_new_entries} 只 · 持有 ${policy.hold_days} 日到期`}
                />
                <StatTile
                    icon={<Timer size={13} />}
                    label="可用现金"
                    value={money(account.cash)}
                    hint={
                        target
                            ? `每仓目标 ${money(target.target_amount_per_slot)} · 持仓 ${account.position_count} 只`
                            : `持仓 ${account.position_count} 只`
                    }
                />
            </div>

            <div className="flex shrink-0 flex-wrap items-center gap-1.5">
                <Chip>口径 {policy.mode === 'regime' ? '行情四档' : '策略满仓'}</Chip>
                <Chip>风险度 {Math.round(policy.risk_degree * 100)}%</Chip>
                <Chip>{policy.weight_by_score ? '组内分数加权' : '等权'}</Chip>
                <Chip>趋势加分 +{policy.trend_bonus.toFixed(1)}σ</Chip>
                <Chip>单票上限 {(policy.max_single_weight * 100).toFixed(0)}%</Chip>
                <Chip>盘中偏离 ±{bandPct}%</Chip>
                <Chip>盘中门槛 {money(policy.intraday_min_notional)}</Chip>
                <Chip>冷却 {Math.round(policy.intraday_cooldown_seconds / 60)} 分钟</Chip>
                <Chip>每票每日 ≤{policy.intraday_max_per_symbol} 次</Chip>
                <Chip>回撤阶梯 {(policy.dd_trigger * 100).toFixed(0)}%→{(policy.dd_cut * 100).toFixed(0)}% / {(policy.dd_stop * 100).toFixed(0)}%→{(policy.dd_stop_cut * 100).toFixed(0)}%</Chip>
                <Chip>{policy.exclude_st ? '排除 ST' : '包含 ST'}</Chip>
                <Chip>规则 v{policy.policy_version}</Chip>
            </div>

            <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 min-[1400px]:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
                <div className="flex min-h-0 flex-col overflow-hidden rounded-xl border border-slate-200/80">
                    <div className="flex shrink-0 items-center justify-between gap-2 border-b border-slate-100 px-3 py-2.5">
                        <div className="flex min-w-0 items-center gap-2">
                            <span className={TAG}>TARGET</span>
                            <span className="text-xs font-black text-slate-800">目标组合</span>
                            {target && (
                                <span className={`${PILL_SM} ${target.is_today ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : 'border-amber-200 bg-amber-50 text-amber-700'}`}>
                                    {target.trade_date}{target.is_today ? ' · 当日' : ' · 非当日'}
                                </span>
                            )}
                        </div>
                        {target && (
                            <div className="truncate font-mono sd-mono text-[11px] text-slate-400">
                                目标敞口 {(target.target_exposure * 100).toFixed(0)}% · 更新 {timeOf(target.updated_at)}
                            </div>
                        )}
                    </div>
                    {!target || holdings.length === 0 ? (
                        <div className="flex min-h-[160px] flex-1 items-center justify-center px-4 text-center text-xs text-slate-400">
                            {target ? '目标组合为空（可能无可用信号或全部被过滤）' : '尚未生成目标组合：交易窗口内自动巡检首轮后生成'}
                        </div>
                    ) : (
                        <div className="min-h-0 flex-1 overflow-auto">
                            <table className="w-full border-collapse text-left text-xs">
                                <thead className="sticky top-0 z-10 bg-slate-50 text-[11px] font-bold text-slate-500">
                                    <tr>
                                        <th className="px-3 py-2 font-bold">#</th>
                                        <th className="px-3 py-2 font-bold">标的</th>
                                        <th className="px-3 py-2 text-right font-bold">目标额</th>
                                        <th className="px-3 py-2 text-right font-bold">现市值</th>
                                        <th className="px-3 py-2 text-right font-bold">权重</th>
                                        <th className="px-3 py-2 text-right font-bold">偏离</th>
                                        <th className="px-3 py-2 text-right font-bold">持有</th>
                                        <th className="px-3 py-2 text-right font-bold">状态</th>
                                    </tr>
                                </thead>
                                <tbody className="divide-y divide-slate-50">
                                    {holdings.map((h) => {
                                        const held = h.current_volume > 0;
                                        const overBand = held && h.drift_pct !== null && h.drift_pct !== undefined && Math.abs(h.drift_pct) >= policy.intraday_band * 100;
                                        const statusLabel = h.expired
                                            ? '到期换仓'
                                            : h.current_volume <= 0
                                                ? '待买入'
                                                : h.is_new
                                                    ? '今日新进'
                                                    : '持有';
                                        const statusClass = h.expired
                                            ? 'border-red-200 bg-red-50 text-red-700'
                                            : h.current_volume <= 0
                                                ? 'border-amber-200 bg-amber-50 text-amber-700'
                                                : h.is_new
                                                    ? 'border-indigo-200 bg-indigo-50 text-indigo-700'
                                                    : 'border-slate-200 bg-slate-50 text-slate-600';
                                        return (
                                            <tr key={h.symbol} className="hover:bg-slate-50/60">
                                                <td className="whitespace-nowrap px-3 py-1.5 font-mono sd-mono text-slate-400">{h.rank ?? '--'}</td>
                                                <td className="max-w-[160px] px-3 py-1.5">
                                                    <div className="truncate font-bold text-slate-800" title={h.name}>{h.name || '--'}</div>
                                                    <div className="truncate font-mono sd-mono text-[11px] text-slate-400">{h.symbol}</div>
                                                </td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right font-mono sd-mono text-slate-700">{money(h.target_amount)}</td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right font-mono sd-mono text-slate-700">{h.current_value > 0 ? money(h.current_value) : '--'}</td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right font-mono sd-mono text-slate-600">{h.weight_pct.toFixed(2)}%</td>
                                                <td className={`whitespace-nowrap px-3 py-1.5 text-right font-mono sd-mono ${overBand ? 'font-bold text-amber-600' : 'text-slate-500'}`}>
                                                    {!held || h.drift_pct === null || h.drift_pct === undefined ? '--' : fmtPct(h.drift_pct / 100, 1)}
                                                </td>
                                                <td className={`whitespace-nowrap px-3 py-1.5 text-right font-mono sd-mono ${h.expired ? 'font-bold text-red-600' : 'text-slate-500'}`}>
                                                    {h.opened ? `T+${h.held_days}` : '--'}
                                                </td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right">
                                                    <span className={`${PILL_SM} ${statusClass}`}>{statusLabel}</span>
                                                </td>
                                            </tr>
                                        );
                                    })}
                                </tbody>
                            </table>
                        </div>
                    )}
                </div>

                <div className="flex min-h-0 flex-col gap-3">
                    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-slate-200/80">
                        <div className="flex shrink-0 items-center gap-2 border-b border-slate-100 px-3 py-2.5">
                            <span className={TAG}>INTENTS</span>
                            <span className="text-xs font-black text-slate-800">今日自动委托</span>
                            <span className={`${PILL_SM} border-slate-200 bg-slate-50 text-slate-600`}>{data.intents.length} 笔</span>
                        </div>
                        {data.intents.length === 0 ? (
                            <div className="flex min-h-[88px] flex-1 items-center justify-center px-4 text-center text-xs text-slate-400">
                                今日暂无机器人委托
                            </div>
                        ) : (
                            <div className="min-h-0 flex-1 overflow-auto">
                                <table className="w-full border-collapse text-left text-xs">
                                    <thead className="sticky top-0 z-10 bg-slate-50 text-[11px] font-bold text-slate-500">
                                        <tr>
                                            <th className="px-3 py-1.5 font-bold">时间 / 用途</th>
                                            <th className="px-2 py-1.5 font-bold">方向</th>
                                            <th className="px-2 py-1.5 font-bold">标的</th>
                                            <th className="px-2 py-1.5 text-right font-bold">金额</th>
                                            <th className="px-3 py-1.5 text-right font-bold">状态</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-slate-50">
                                        {data.intents.map((it: SmartDecisionRobotIntent) => (
                                            <tr key={it.id} className="hover:bg-slate-50/60">
                                                <td className="whitespace-nowrap px-3 py-1.5">
                                                    <div className="font-mono sd-mono text-slate-500">{timeOf(it.created_at)}</div>
                                                    <div className="text-[11px] text-slate-400">{PURPOSE_LABEL[it.purpose] || it.purpose}</div>
                                                </td>
                                                <td className="whitespace-nowrap px-2 py-1.5">
                                                    <span className={`inline-flex h-5 items-center rounded-full px-1.5 text-[10px] font-black ${SIDE_CLASS[it.side] || 'bg-slate-100 text-slate-600'}`}>{it.side === 'BUY' ? '买' : '卖'}</span>
                                                </td>
                                                <td className="whitespace-nowrap px-2 py-1.5">
                                                    <div className="font-mono sd-mono font-semibold text-slate-700">{it.symbol}</div>
                                                    <div className="font-mono sd-mono text-[11px] text-slate-400">{it.quantity} 股</div>
                                                </td>
                                                <td className="whitespace-nowrap px-2 py-1.5 text-right font-mono sd-mono text-slate-700">{money(it.notional)}</td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right">
                                                    <StatusPill status={it.task_status || it.status} />
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>

                    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-xl border border-slate-200/80">
                        <div className="flex shrink-0 items-center gap-2 border-b border-slate-100 px-3 py-2.5">
                            <span className={TAG}>TASKS</span>
                            <span className="text-xs font-black text-slate-800">最近自动任务</span>
                            <span className={`${PILL_SM} border-slate-200 bg-slate-50 text-slate-600`}>{data.tasks.length} 条</span>
                        </div>
                        {data.tasks.length === 0 ? (
                            <div className="flex min-h-[88px] flex-1 items-center justify-center px-4 text-center text-xs text-slate-400">
                                暂无机器人自动任务记录
                            </div>
                        ) : (
                            <div className="min-h-0 flex-1 overflow-auto">
                                <table className="w-full border-collapse text-left text-xs">
                                    <thead className="sticky top-0 z-10 bg-slate-50 text-[11px] font-bold text-slate-500">
                                        <tr>
                                            <th className="px-3 py-1.5 font-bold">时间</th>
                                            <th className="px-2 py-1.5 font-bold">用途</th>
                                            <th className="px-3 py-1.5 text-right font-bold">委托 / 成交</th>
                                            <th className="px-3 py-1.5 text-right font-bold">状态</th>
                                        </tr>
                                    </thead>
                                    <tbody className="divide-y divide-slate-50">
                                        {data.tasks.map((t: SmartDecisionRobotTask) => (
                                            <tr key={t.task_id} title={t.task_id} className="hover:bg-slate-50/60">
                                                <td className="whitespace-nowrap px-3 py-1.5 font-mono sd-mono text-slate-400">{timeOf(t.created_at)}</td>
                                                <td className="whitespace-nowrap px-2 py-1.5 text-slate-600">{PURPOSE_LABEL[String(t.purpose || '')] || t.purpose || '--'}</td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right font-mono sd-mono text-slate-600">
                                                    {t.order_count ?? 0} / {t.success_count ?? 0}
                                                </td>
                                                <td className="whitespace-nowrap px-3 py-1.5 text-right">
                                                    <StatusPill status={t.status} />
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                    </div>
                </div>
            </div>
        </div>
    );
};

export default RobotPanel;
