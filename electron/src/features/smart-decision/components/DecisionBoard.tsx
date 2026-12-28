import React, { useEffect, useMemo, useState } from 'react';
import { Drawer } from 'antd';
import { ChevronRight, Info, Loader2, ShieldCheck } from 'lucide-react';
import type { JudgedOrder, PlanEvaluation } from '../types';
import { fmtMoney } from '../policy';
import { CheckTag, TAG, TAG_MUTED, fmtPct } from './ui';

export type StatusFilter = 'all' | 'block' | 'warn' | 'pass';

interface DecisionBoardProps {
    evaluation: PlanEvaluation | null;
    loading: boolean;
    planNotice?: string | null;
    planNoticeAt?: string | null;
    contextLabel?: string;
    selectedKey: string | null;
    onSelect: (key: string) => void;
    filter: StatusFilter;
}

const SIDE_CLASS: Record<'BUY' | 'SELL', string> = {
    BUY: 'bg-emerald-50 text-emerald-700',
    SELL: 'bg-red-50 text-red-700',
};

const SKIP_SOURCE_LABEL: Record<string, string> = {
    buy_signal: '买入信号',
    sell_signal: '卖出信号',
    target_exposure_scale: '环境目标调仓',
};

const DetailTile: React.FC<{ label: string; value: React.ReactNode; className?: string }> = ({ label, value, className = 'text-slate-800' }) => (
    <div className="min-w-0 rounded-xl border border-slate-200/80 bg-slate-50/70 p-2.5">
        <div className="truncate text-xs font-bold leading-4 text-slate-500">{label}</div>
        <div className={`mt-1 truncate font-mono sd-mono text-xs font-bold leading-4 ${className}`} title={typeof value === 'string' ? value : undefined}>{value}</div>
    </div>
);

const OrderDetail: React.FC<{ order: JudgedOrder | null }> = ({ order }) => {
    if (!order) {
        return (
            <div className="flex min-h-[220px] flex-1 flex-col items-center justify-center rounded-xl border border-dashed border-slate-100 text-xs text-slate-400">
                点击左侧委托查看风控明细
            </div>
        );
    }
    if (order.status === 'skipped') {
        const sourceLabel = SKIP_SOURCE_LABEL[order.skipSource || ''] || '';
        return (
            <div className="flex flex-col">
                <div className="flex items-start gap-2">
                    <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                            <span className="truncate text-lg font-black leading-6 tracking-tight text-slate-900" title={order.name}>{order.name}</span>
                            <span className={`inline-flex h-6 shrink-0 items-center rounded-full px-2 text-[11px] font-black ${SIDE_CLASS[order.side]}`}>{order.actionLabel}</span>
                        </div>
                        <div className="mt-1 truncate font-mono sd-mono text-xs text-slate-400">{order.symbol}{order.industry ? ` · ${order.industry}` : ''}</div>
                    </div>
                    <span className="mt-0.5 shrink-0"><CheckTag status="skipped" /></span>
                </div>

                <div className="mt-3 rounded-xl border border-slate-200/80 bg-slate-50/70 p-3">
                    <div className="flex items-center gap-2">
                        <span className={TAG_MUTED}>SKIPPED</span>
                        <span className="text-xs font-bold text-slate-600">未生成委托原因</span>
                    </div>
                    <p className="mt-2 text-xs leading-5 text-slate-700">{order.skipReason || '该标的在生成委托阶段被跳过'}</p>
                    {sourceLabel && (
                        <div className="mt-2 text-[11px] leading-4 text-slate-400">来源：{sourceLabel}</div>
                    )}
                </div>

                <div className="mt-3 grid grid-cols-2 gap-2">
                    <DetailTile label="综合分 / 排名" value={`${order.fusionScore !== null ? order.fusionScore.toFixed(4) : '--'} · #${order.displayRank ?? '--'}`} />
                    <DetailTile
                        label="最新收盘 / 涨跌"
                        value={`${order.close !== null ? order.close.toFixed(2) : '--'} · ${fmtPct(order.changePct)}`}
                        className={order.changePct === null || order.changePct === 0 ? 'text-slate-800' : order.changePct > 0 ? 'text-red-600' : 'text-emerald-600'}
                    />
                </div>

                <div className="mt-3 rounded-xl border border-dashed border-slate-200 px-3 py-2.5 text-[11px] leading-5 text-slate-500">
                    该标的已进入策略候选，但在生成委托阶段被跳过，未包含在本次执行清单中。
                </div>
            </div>
        );
    }
    return (
        <div className="flex flex-col">
            <div className="flex items-start gap-2">
                <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                        <span className="truncate text-lg font-black leading-6 tracking-tight text-slate-900" title={order.name}>{order.name}</span>
                        <span className={`inline-flex h-6 shrink-0 items-center rounded-full px-2 text-[11px] font-black ${SIDE_CLASS[order.side]}`}>{order.actionLabel}</span>
                    </div>
                    <div className="mt-1 truncate font-mono sd-mono text-xs text-slate-400">{order.symbol}{order.industry ? ` · ${order.industry}` : ''}</div>
                </div>
                <span className="mt-0.5 shrink-0"><CheckTag status={order.status} /></span>
            </div>

            <div className="mt-3 grid grid-cols-2 gap-2">
                <DetailTile label="数量 / 参考价" value={`${order.quantity} · ${order.price.toFixed(2)}`} />
                <DetailTile label="委托金额" value={fmtMoney(order.notional)} />
                <DetailTile label="成交后权重" value={`${order.postWeightPct.toFixed(2)}%`} />
                <DetailTile label="流动性占比" value={order.liquidityRatio !== null ? `${(order.liquidityRatio * 100).toFixed(2)}%` : '--'} />
                <DetailTile label="综合分 / 排名" value={`${order.fusionScore !== null ? order.fusionScore.toFixed(4) : '--'} · #${order.displayRank ?? '--'}`} />
                <DetailTile
                    label="最新收盘 / 涨跌"
                    value={`${order.close !== null ? order.close.toFixed(2) : '--'} · ${fmtPct(order.changePct)}`}
                    className={order.changePct === null || order.changePct === 0 ? 'text-slate-800' : order.changePct > 0 ? 'text-red-600' : 'text-emerald-600'}
                />
            </div>

            <div className="mt-3">
                <div className="mb-2 flex items-center gap-2">
                    <span className={TAG_MUTED}>CHECKS</span>
                    <span className="text-xs font-bold text-slate-500">风控检查</span>
                </div>
                <div className="divide-y divide-slate-100 overflow-hidden rounded-xl border border-slate-100">
                    {order.checks.map((check) => (
                        <div key={check.id} className="flex items-start gap-2.5 px-3 py-2.5">
                            <span className="shrink-0"><CheckTag status={check.status} /></span>
                            <div className="min-w-0 flex-1">
                                <div className="text-xs font-bold leading-4 text-slate-700">{check.label}</div>
                                <div className="mt-1 text-xs leading-5 text-slate-500">{check.detail}</div>
                            </div>
                        </div>
                    ))}
                </div>
            </div>
        </div>
    );
};

/** 策略候选工作区：委托明细卡 + 常驻风控明细卡（窄屏改为抽屉） */
export const DecisionBoard: React.FC<DecisionBoardProps> = ({ evaluation, loading, planNotice = null, planNoticeAt = null, contextLabel = '', selectedKey, onSelect, filter }) => {
    const previewHash = evaluation?.previewHash;
    const [wide, setWide] = useState<boolean>(() => typeof window !== 'undefined' && window.matchMedia('(min-width: 1536px)').matches);
    const [drawerKey, setDrawerKey] = useState<string | null>(null);

    useEffect(() => {
        const mq = window.matchMedia('(min-width: 1536px)');
        const onChange = () => setWide(mq.matches);
        mq.addEventListener('change', onChange);
        return () => mq.removeEventListener('change', onChange);
    }, []);

    useEffect(() => {
        setDrawerKey(null);
    }, [previewHash]);

    useEffect(() => {
        if (wide) setDrawerKey(null);
    }, [wide]);

    const orders = useMemo(() => evaluation?.orders || [], [evaluation]);
    const visibleOrders = useMemo(
        () => (filter === 'all' ? orders : orders.filter((o) => o.status === filter)),
        [orders, filter],
    );
    const detailOrder = visibleOrders.find((o) => o.key === selectedKey)
        || orders.find((o) => o.key === selectedKey)
        || visibleOrders[0]
        || orders[0]
        || null;
    const drawerOrder = drawerKey ? orders.find((o) => o.key === drawerKey) || null : null;

    useEffect(() => {
        if (!evaluation || filter === 'all') return;
        if (selectedKey && orders.some((o) => o.key === selectedKey && o.status === filter)) return;
        const first = orders.find((o) => o.status === filter);
        if (first && first.key !== selectedKey) onSelect(first.key);
    }, [evaluation, filter, orders, selectedKey, onSelect]);

    const handleRowClick = (key: string) => {
        onSelect(key);
        if (!wide) setDrawerKey(key);
    };

    return (
        <div className="flex min-h-0 flex-1 gap-3 overflow-hidden">
            <section className="flex min-w-0 flex-1 flex-col overflow-hidden">
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden p-4">
                    {!evaluation && (
                        <div className="flex flex-1 items-center justify-center gap-2 text-xs text-slate-400">
                            {loading ? (<><Loader2 size={14} className="animate-spin text-indigo-500" />正在生成预案…</>) : (planNotice || '暂无预案结果')}
                        </div>
                    )}
                    {planNotice && evaluation && (
                        <div className="mb-2.5 flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
                            <span className="inline-flex items-center gap-1 font-bold">
                                <Info size={13} className="shrink-0 text-amber-600" />
                                历史快照
                            </span>
                            <span className="text-amber-700">
                                当前评估无可执行调仓（{planNotice}）；以下为 {planNoticeAt ? new Date(planNoticeAt).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }) : '上次'} 决策委托，非本次推理结果
                            </span>
                            {contextLabel && (
                                <span className="ml-auto truncate font-mono text-[10px] text-amber-600/80" title={contextLabel}>{contextLabel}</span>
                            )}
                        </div>
                    )}
                    {evaluation && orders.length === 0 && (
                        <div className="flex flex-1 items-center justify-center rounded-xl border border-dashed border-slate-100 py-10 text-xs text-slate-400">本期无调仓委托</div>
                    )}
                    {evaluation && orders.length > 0 && (
                        <>
                            <div className="min-h-0 flex-1 overflow-hidden rounded-xl border border-slate-200/80 bg-white">
                                <div className="h-full overflow-auto sd-scroll">
                                    <table className="w-full min-w-[620px] table-fixed text-left text-xs">
                                        <colgroup>
                                            {Array.from({ length: 7 }, (_, index) => (
                                                <col key={index} style={{ width: `${100 / 7}%` }} />
                                            ))}
                                        </colgroup>
                                        <thead className="sticky top-0 z-10 bg-slate-50 text-center text-xs font-bold text-slate-500">
                                            <tr>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">动作</th>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">标的</th>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">数量</th>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">金额</th>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">成交后权重</th>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">最近涨跌</th>
                                                <th className="whitespace-nowrap border-b border-slate-100 px-2 py-2.5 font-bold">风控</th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            {visibleOrders.length === 0 && (
                                                <tr><td colSpan={7} className="px-4 py-14 text-center text-xs text-slate-400">无符合条件的委托</td></tr>
                                            )}
                                            {visibleOrders.map((order) => {
                                                const active = detailOrder?.key === order.key;
                                                const skipped = order.status === 'skipped';
                                                return (
                                                    <tr
                                                        key={order.key}
                                                        onClick={() => handleRowClick(order.key)}
                                                        title={skipped ? '点击查看未生成委托原因' : '点击查看风控明细'}
                                                        className={`cursor-pointer border-b border-slate-100 transition-colors last:border-b-0 ${active ? 'bg-indigo-50/50' : 'hover:bg-slate-50/70'}`}
                                                    >
                                                        <td className="relative px-2 py-2 text-center">
                                                            {active && <span className="absolute bottom-1.5 left-0 top-1.5 w-[3px] rounded-r-full bg-indigo-500" />}
                                                            <span className={`inline-flex h-6 min-w-[36px] items-center justify-center rounded-full px-2 text-[11px] font-black ${SIDE_CLASS[order.side]}`}>{order.actionLabel}</span>
                                                        </td>
                                                        <td className="px-2 py-2 text-center">
                                                            <div className={`truncate text-xs font-bold leading-4 ${skipped ? 'text-slate-600' : 'text-slate-800'}`} title={order.name}>{order.name}</div>
                                                            <div className="mt-0.5 truncate font-mono sd-mono text-[11px] leading-4 text-slate-400" title={order.symbol}>{order.symbol}</div>
                                                        </td>
                                                        <td className="whitespace-nowrap px-2 py-2 text-center font-mono sd-mono text-xs text-slate-500">{skipped ? '--' : order.quantity}</td>
                                                        <td className="whitespace-nowrap px-2 py-2 text-center font-mono sd-mono text-xs font-bold text-slate-700">{skipped ? '--' : fmtMoney(order.notional)}</td>
                                                        <td className="whitespace-nowrap px-2 py-2 text-center font-mono sd-mono text-xs text-slate-500">{skipped ? '--' : `${order.postWeightPct.toFixed(2)}%`}</td>
                                                        <td className={`whitespace-nowrap px-2 py-2 text-center font-mono sd-mono text-xs font-semibold ${order.changePct === null ? 'text-slate-400' : order.changePct > 0 ? 'text-red-600' : order.changePct < 0 ? 'text-emerald-600' : 'text-slate-500'}`}>
                                                            {fmtPct(order.changePct)}
                                                        </td>
                                                        <td className="whitespace-nowrap px-2 py-2 text-center">
                                                            <div className="flex items-center justify-center gap-1">
                                                                <CheckTag status={order.status} />
                                                                <ChevronRight size={14} className={active ? 'text-indigo-500' : 'text-slate-300'} />
                                                            </div>
                                                        </td>
                                                    </tr>
                                                );
                                            })}
                                        </tbody>
                                    </table>
                                </div>
                            </div>
                            <div className="mt-2.5 flex h-5 shrink-0 items-center justify-between gap-3 text-xs text-slate-500">
                                <div className="flex min-w-0 items-center gap-3 truncate">
                                    <span className="shrink-0 font-bold text-slate-600">共 {evaluation.totals.buyCount + evaluation.totals.sellCount} 笔</span>
                                    <span className="inline-flex shrink-0 items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />买入 {evaluation.totals.buyCount} 笔 · {fmtMoney(evaluation.totals.buyAmount)}</span>
                                    <span className="inline-flex shrink-0 items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-red-400" />卖出 {evaluation.totals.sellCount} 笔</span>
                                    {(evaluation.totals.skippedCount || 0) > 0 && (
                                        <span className="inline-flex shrink-0 items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-slate-400" />另有 {evaluation.totals.skippedCount} 只未生成委托</span>
                                    )}
                                </div>
                                <span className="shrink-0 font-mono sd-mono text-slate-400">预测日 {evaluation.predictionDate || '--'}</span>
                            </div>
                        </>
                    )}
                </div>
            </section>

            <aside className="hidden w-[288px] shrink-0 flex-col overflow-hidden border-l border-slate-100 bg-slate-50/40 2xl:flex 2xl:w-[308px]">
                <div className="flex h-14 shrink-0 items-center gap-2 border-b border-slate-100 px-4">
                    <span className={TAG}>RISK</span>
                    <h3 className="shrink-0 text-sm font-bold text-slate-800">委托风控明细</h3>
                </div>
                <div className="min-h-0 flex-1 overflow-y-auto p-4 sd-scroll">
                    <OrderDetail order={detailOrder} />
                </div>
            </aside>

            <Drawer
                open={!!drawerOrder}
                onClose={() => setDrawerKey(null)}
                width={400}
                title={(
                    <div className="flex items-center gap-2">
                        <span className={TAG}>RISK</span>
                        <span className="text-sm font-bold text-slate-800">委托风控明细</span>
                    </div>
                )}
                styles={{
                    header: { padding: '14px 20px', borderBottom: '1px solid #f1f5f9', marginBottom: 0 },
                    body: { padding: 20, background: '#ffffff' },
                }}
            >
                <OrderDetail order={drawerOrder} />
            </Drawer>
        </div>
    );
};
