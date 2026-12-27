import React, { useMemo } from 'react';
import { Loader2, ShieldCheck } from 'lucide-react';
import type { GuardCheck } from '../types';
import { CheckTag } from './ui';

type GateStatus = 'block' | 'warn' | 'pass';
export type GateFilter = 'all' | GateStatus;

interface GatesPanelProps {
    checks: GuardCheck[];
    loading: boolean;
    filter?: GateFilter;
}

const STATUS_ORDER: Record<GateStatus, number> = { block: 0, warn: 1, pass: 2 };

/** 计划级闸门：按 拦截 → 提醒 → 通过 排序 */
export const GatesPanel: React.FC<GatesPanelProps> = ({ checks, loading, filter = 'all' }) => {
    const sorted = useMemo(() => {
        const ordered = [...checks].sort((a, b) => (STATUS_ORDER[a.status as GateStatus] ?? 9) - (STATUS_ORDER[b.status as GateStatus] ?? 9));
        return filter === 'all' ? ordered : ordered.filter((c) => c.status === filter);
    }, [checks, filter]);

    return (
        <section className="flex min-h-0 flex-1 flex-col overflow-hidden">
            <div className="flex min-h-0 flex-1 flex-col p-4">
                {sorted.length === 0 ? (
                    <div className="flex min-h-[160px] flex-1 items-center justify-center gap-2 rounded-xl border border-dashed border-slate-100 text-xs text-slate-400">
                        {loading && <Loader2 size={14} className="animate-spin text-indigo-500" />}
                        {loading ? '正在检查闸门…' : filter === 'all' ? '暂无闸门结果' : '当前筛选下暂无闸门项'}
                    </div>
                ) : (
                    <>
                        <div className="min-h-0 flex-1 divide-y divide-slate-100 overflow-y-auto rounded-xl border border-slate-100 sd-scroll">
                            {sorted.map((check) => (
                                <div key={check.id} className="flex items-center gap-3 px-4 py-3">
                                    <CheckTag status={check.status} className="h-5 py-0" />
                                    <span className="w-20 shrink-0 text-xs font-bold leading-5 text-slate-700">{check.label}</span>
                                    <span className="min-w-0 flex-1 break-words text-xs leading-5 text-slate-500">{check.detail}</span>
                                </div>
                            ))}
                        </div>
                        <div className="mt-3 flex shrink-0 items-start gap-1.5 text-xs leading-5 text-slate-400">
                            <ShieldCheck size={14} className="mt-0.5 shrink-0 text-slate-300" />
                            闸门由当前决策配置与预案自动计算；存在拦截项时决策为暂缓，不可提交模拟执行。
                        </div>
                    </>
                )}
            </div>
        </section>
    );
};
