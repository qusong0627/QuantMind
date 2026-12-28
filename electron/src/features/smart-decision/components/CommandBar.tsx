import React from 'react';
import { Bell, BrainCircuit, Loader2, Send, Settings2 } from 'lucide-react';
import { REGIME_LABEL } from '../regime';
import type { PlanEvaluation, RegimeState } from '../types';
import { ActionButton, CARD, DECISION_META, REGIME_BADGE, REGIME_DOT } from './ui';

interface CommandBarProps {
    regime: RegimeState | null;
    evaluation: PlanEvaluation | null;
    loading: boolean;
    onOpenConfig: () => void;
    onOpenAlerts: () => void;
    unreadAlerts: number;
    onSubmit: () => void;
    submitting: boolean;
    /** 非空时禁用手动提交并作为悬浮说明 */
    submitBlockedReason?: string | null;
}

/** 页面顶栏（对齐系统 TopologyConsole 头部控制条：圆角卡片 + 标题层次 + 状态胶囊 + 控件） */
export const CommandBar: React.FC<CommandBarProps> = ({
    regime,
    evaluation,
    loading,
    onOpenConfig,
    onOpenAlerts,
    unreadAlerts,
    onSubmit,
    submitting,
    submitBlockedReason = null,
}) => {
    const decision = evaluation?.decision;
    const canSubmit = !!evaluation && decision !== 'HOLD' && !submitting && !submitBlockedReason;
    const decisionText = decision === 'EXECUTE' ? '已执行' : (decision ? DECISION_META[decision].label : '');

    return (
        <header className={`flex h-[65px] shrink-0 items-center justify-between gap-3 px-4 ${CARD}`}>
            <div className="flex min-w-0 items-center gap-2">
                <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600">
                    <BrainCircuit size={18} strokeWidth={2.2} />
                </span>
                <h1 className="shrink-0 text-lg font-black tracking-tight text-slate-900">决策中心</h1>
                <span className="mx-1 h-5 w-px shrink-0 bg-slate-200" />
                {regime && (
                    <span className={`inline-flex h-6 shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-bold leading-4 ${REGIME_BADGE[regime.regime]}`}>
                        <span className={`h-1.5 w-1.5 rounded-full ${REGIME_DOT[regime.regime]}`} />
                        环境 · {REGIME_LABEL[regime.regime]}
                    </span>
                )}
                {evaluation && (
                    <span className={`inline-flex h-6 shrink-0 items-center rounded-full border px-2 text-[11px] font-bold leading-4 ${DECISION_META[evaluation.decision].className}`}>
                        决策·{decisionText}
                    </span>
                )}
                {loading && <Loader2 size={15} className="shrink-0 animate-spin text-indigo-500" />}
            </div>

            <div className="flex shrink-0 items-center gap-2">
                <ActionButton
                    size="sm"
                    variant="primary"
                    className="shadow-sm shadow-indigo-200"
                    onClick={onOpenAlerts}
                    title={unreadAlerts > 0 ? `${unreadAlerts} 条未读告警` : '告警中心（任务失败 / 风控拦截 / 闸门阻断 / 数据滞后）'}
                >
                    <Bell size={13} />
                    告警
                    {unreadAlerts > 0 && (
                        <span className="inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-red-500 px-1 text-[10px] font-black leading-none text-white">
                            {unreadAlerts > 99 ? '99+' : unreadAlerts}
                        </span>
                    )}
                </ActionButton>
                <ActionButton size="sm" onClick={onOpenConfig}>
                    <Settings2 size={13} />决策配置
                </ActionButton>
                <ActionButton
                    size="sm"
                    variant="primary"
                    onClick={onSubmit}
                    disabled={!canSubmit}
                    title={submitBlockedReason || (decision === 'HOLD' ? '当前决策为暂缓，不允许提交' : undefined)}
                >
                    {submitting ? <Loader2 size={13} className="animate-spin" /> : <Send size={13} />}
                    手动提交模拟执行
                </ActionButton>
            </div>
        </header>
    );
};
