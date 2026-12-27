import React from 'react';
import { Modal } from 'antd';
import { AlertTriangle, Bell, CheckCheck, Info, Loader2, RefreshCw, ShieldAlert } from 'lucide-react';
import type { SmartDecisionAlert } from '../../../services/realTradingService';
import { BTN_SECONDARY, BTN_SECONDARY_SM, PILL_SM } from './ui';

const MODAL_ICON = 'flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600';

const CATEGORY_LABEL: Record<string, string> = {
    task_failed: '任务失败',
    risk_blocked: '风控拦截',
    gate_blocked: '闸门阻断',
    data_stale: '数据滞后',
    auto_failed: '自动提交失败',
    system: '系统异常',
};

const LEVEL_META: Record<string, { label: string; className: string }> = {
    error: { label: '严重', className: 'border-red-200 bg-red-50 text-red-700' },
    warn: { label: '提醒', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    info: { label: '信息', className: 'border-slate-200 bg-slate-100 text-slate-600' },
};

interface AlertsModalProps {
    open: boolean;
    alerts: SmartDecisionAlert[];
    unread: number;
    loading: boolean;
    marking: boolean;
    onClose: () => void;
    onRefresh: () => void;
    onMarkRead: (ids?: string[]) => void;
}

/** 告警中心：展示后台自动执行/任务失败/风控拦截/数据滞后等告警（SSE 实时刷新） */
export const AlertsModal: React.FC<AlertsModalProps> = ({
    open,
    alerts,
    unread,
    loading,
    marking,
    onClose,
    onRefresh,
    onMarkRead,
}) => {
    return (
        <Modal open={open} onCancel={onClose} footer={null} width={720} title={null} destroyOnHidden>
            <div className="pt-1">
                <div className="flex items-center justify-between gap-3 pr-9">
                    <div className="flex items-center gap-3">
                        <div className={MODAL_ICON}><Bell size={18} /></div>
                        <div>
                            <h3 className="text-base font-bold leading-6 text-slate-900">告警中心</h3>
                            <p className="mt-0.5 text-xs text-slate-500">
                                任务失败 / 风控拦截 / 闸门阻断 / 数据滞后 · 未读 {unread} 条
                            </p>
                        </div>
                    </div>
                    <div className="flex items-center gap-2">
                        <button type="button" onClick={onRefresh} disabled={loading} className={BTN_SECONDARY_SM}>
                            {loading ? <Loader2 size={13} className="animate-spin" /> : <RefreshCw size={13} />}
                            刷新
                        </button>
                        <button
                            type="button"
                            onClick={() => onMarkRead()}
                            disabled={marking || unread === 0}
                            className={BTN_SECONDARY_SM}
                        >
                            {marking ? <Loader2 size={13} className="animate-spin" /> : <CheckCheck size={13} />}
                            全部已读
                        </button>
                    </div>
                </div>

                <div className="mt-4 max-h-[540px] overflow-auto rounded-xl border border-slate-100 sd-scroll">
                    {loading && alerts.length === 0 && (
                        <div className="flex items-center justify-center gap-2 px-4 py-16 text-xs text-slate-400">
                            <Loader2 size={14} className="animate-spin text-indigo-500" />告警加载中…
                        </div>
                    )}
                    {!loading && alerts.length === 0 && (
                        <div className="px-4 py-16 text-center text-xs text-slate-400">暂无告警，一切正常</div>
                    )}
                    {alerts.length > 0 && (
                        <ul className="divide-y divide-slate-100">
                            {alerts.map((alert) => {
                                const level = LEVEL_META[alert.level] || LEVEL_META.info;
                                const isUnread = !alert.read_at;
                                const LevelIcon = alert.level === 'error' ? ShieldAlert : (alert.level === 'warn' ? AlertTriangle : Info);
                                return (
                                    <li key={alert.id} className={`flex items-start gap-2.5 px-3.5 py-3 transition-colors ${isUnread ? 'bg-red-50/30' : 'hover:bg-slate-50/60'}`}>
                                        <span className={`mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full ${isUnread ? 'bg-red-500' : 'bg-slate-200'}`} />
                                        <div className="min-w-0 flex-1">
                                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                                                <span className={`${PILL_SM} gap-1 px-1.5 ${level.className}`}>
                                                    <LevelIcon size={11} />{level.label}
                                                </span>
                                                <span className={`${PILL_SM} px-1.5 border-slate-200 bg-slate-50 text-slate-500`}>
                                                    {CATEGORY_LABEL[alert.category] || alert.category}
                                                </span>
                                                <span className={`truncate text-xs ${isUnread ? 'font-bold text-slate-800' : 'font-medium text-slate-600'}`} title={alert.title}>{alert.title}</span>
                                            </div>
                                            {alert.message && (
                                                <p className="mt-1 break-words text-xs leading-5 text-slate-500">{alert.message}</p>
                                            )}
                                            <div className="mt-1 flex items-center gap-2 text-[11px] text-slate-400">
                                                <span className="font-mono sd-mono">{alert.created_at ? new Date(alert.created_at).toLocaleString('zh-CN', { hour12: false }) : '--'}</span>
                                                {alert.task_id && <span className="truncate font-mono sd-mono" title={alert.task_id}>任务 {alert.task_id}</span>}
                                            </div>
                                        </div>
                                        {isUnread && (
                                            <button
                                                type="button"
                                                onClick={() => onMarkRead([alert.id])}
                                                disabled={marking}
                                                className="shrink-0 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-bold text-slate-500 transition-colors hover:border-indigo-200 hover:bg-indigo-50/50 hover:text-indigo-700 disabled:opacity-50"
                                            >
                                                标为已读
                                            </button>
                                        )}
                                    </li>
                                );
                            })}
                        </ul>
                    )}
                </div>

                <div className="mt-4 flex items-center justify-end">
                    <button type="button" onClick={onClose} className={BTN_SECONDARY}>关闭</button>
                </div>
            </div>
        </Modal>
    );
};
