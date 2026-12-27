import React from 'react';
import { DatePicker } from 'antd';
import dayjs from 'dayjs';
import { Download, Loader2 } from 'lucide-react';
import type { JournalEntry } from '../types';
import { fmtMoney } from '../policy';
import { BTN_GHOST, BTN_SECONDARY_SM, DECISION_META, PILL_SM, REGIME_BADGE } from './ui';
import { REGIME_LABEL } from '../regime';

export type JournalFilter = 'all' | 'auto' | 'manual' | 'hold';

interface JournalPanelProps {
    entries: JournalEntry[];
    filter?: JournalFilter;
    loading?: boolean;
    total?: number;
    hasMore?: boolean;
    loadingMore?: boolean;
    start?: string;
    end?: string;
    exporting?: boolean;
    onStartChange?: (value: string) => void;
    onEndChange?: (value: string) => void;
    onLoadMore?: () => void;
    onExport?: () => void;
}

const KIND_LABEL: Record<JournalEntry['kind'], string> = {
    decision: '决策判定',
    auto_execute: '自动执行',
    manual_execute: '手动提交',
};

const KIND_STYLE: Record<JournalEntry['kind'], string> = {
    decision: 'border-slate-200 bg-slate-100 text-slate-600',
    auto_execute: 'border-indigo-200 bg-indigo-50 text-indigo-700',
    manual_execute: 'border-slate-200 bg-slate-100 text-slate-700',
};

const TASK_STATUS_STYLE: Record<string, { label: string; className: string }> = {
    queued: { label: '排队中', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    validating: { label: '校验中', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    dispatching: { label: '派发中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    running: { label: '执行中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    completed: { label: '已完成', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    failed: { label: '失败', className: 'border-red-200 bg-red-50 text-red-700' },
    cancelled: { label: '已取消', className: 'border-slate-200 bg-slate-100 text-slate-600' },
};

/** 决策与执行日志工作区（服务端筛选 / 分页 / 导出） */
export const JournalPanel: React.FC<JournalPanelProps> = ({
    entries,
    filter = 'all',
    loading = false,
    total,
    hasMore = false,
    loadingMore = false,
    start = '',
    end = '',
    exporting = false,
    onStartChange,
    onEndChange,
    onLoadMore,
    onExport,
}) => {
    const visible = filter === 'all'
        ? entries
        : entries.filter((e) => {
            if (filter === 'auto') return e.kind === 'auto_execute' && !!e.taskId;
            if (filter === 'manual') return e.kind === 'manual_execute' && !!e.taskId;
            return e.kind === 'decision' && e.decision === 'HOLD';
        });
    const totalCount = typeof total === 'number' ? total : visible.length;

    return (
        <section className="flex min-h-0 flex-1 flex-col overflow-hidden">
            <div className="flex min-h-0 flex-1 flex-col p-4">
                <div className="mb-3 flex shrink-0 flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                        <span className="text-xs font-bold text-slate-500">日期</span>
                        <DatePicker.RangePicker
                            value={[start ? dayjs(start) : null, end ? dayjs(end) : null] as any}
                            onChange={(dates) => {
                                onStartChange?.(dates?.[0]?.format('YYYY-MM-DD') || '');
                                onEndChange?.(dates?.[1]?.format('YYYY-MM-DD') || '');
                            }}
                            allowEmpty={[true, true]}
                            format="YYYY-MM-DD"
                            size="small"
                            separator={<span className="px-1 text-xs font-medium text-slate-400">至</span>}
                            placeholder={['开始日期', '结束日期']}
                            className="sd-journal-range"
                            classNames={{ popup: { root: 'sd-journal-date-popup' } }}
                            aria-label="日志日期范围"
                        />
                        {(start || end) && (
                            <button
                                type="button"
                                onClick={() => { onStartChange?.(''); onEndChange?.(''); }}
                                className={BTN_GHOST}
                            >
                                清空
                            </button>
                        )}
                    </div>
                    <div className="flex items-center gap-2">
                        <span className="text-[11px] font-medium text-slate-400">共 {totalCount} 条{hasMore ? `，已加载 ${entries.length} 条` : ''}</span>
                        {onExport && (
                            <button type="button" onClick={onExport} disabled={exporting} className={BTN_SECONDARY_SM}>
                                {exporting ? <Loader2 size={13} className="animate-spin" /> : <Download size={13} />}
                                {exporting ? '导出中…' : '导出 CSV'}
                            </button>
                        )}
                    </div>
                </div>

                <div className="min-h-0 flex-1 overflow-auto rounded-xl border border-slate-100 sd-scroll">
                    <table className="w-full min-w-[1000px] text-left text-xs">
                        <thead className="sticky top-0 z-10 bg-slate-50 text-xs font-bold text-slate-500">
                            <tr>
                                {['时间', '类型', '决策', '环境', '预测日', '买入', '卖出', '未生成', '金额', '结果'].map((label) => (
                                    <th key={label} className="whitespace-nowrap border-b border-slate-100 px-3 py-2.5 font-bold first:pl-4 last:pr-4">{label}</th>
                                ))}
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100">
                            {loading && visible.length === 0 && (
                                <tr><td colSpan={10} className="px-4 py-16 text-center text-xs text-slate-400"><Loader2 size={16} className="mx-auto animate-spin text-indigo-500" /></td></tr>
                            )}
                            {!loading && visible.length === 0 && (
                                <tr><td colSpan={10} className="px-4 py-16 text-center text-xs text-slate-400">{filter === 'all' && !start && !end ? '暂无记录' : '当前筛选下暂无记录'}</td></tr>
                            )}
                            {visible.map((entry) => (
                                <tr key={entry.id} className="transition-colors hover:bg-slate-50/70">
                                    <td className="whitespace-nowrap px-3 py-2.5 pl-4 font-mono sd-mono text-xs text-slate-500">{new Date(entry.at).toLocaleString('zh-CN', { hour12: false })}</td>
                                    <td className="whitespace-nowrap px-3 py-2.5">
                                        <span className={`${PILL_SM} px-2.5 ${KIND_STYLE[entry.kind]}`}>{KIND_LABEL[entry.kind]}</span>
                                    </td>
                                    <td className="whitespace-nowrap px-3 py-2.5">
                                        <span className={`${PILL_SM} ${DECISION_META[entry.decision].className}`}>{DECISION_META[entry.decision].label}</span>
                                    </td>
                                    <td className="whitespace-nowrap px-3 py-2.5">
                                        <span className={`${PILL_SM} ${REGIME_BADGE[entry.regime]}`}>{REGIME_LABEL[entry.regime]}</span>
                                    </td>
                                    <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs text-slate-500">{entry.predictionDate || '--'}</td>
                                    <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs text-slate-600">{entry.buyCount}</td>
                                    <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs text-slate-600">{entry.sellCount}</td>
                                    <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs">
                                        <span className={entry.skippedCount > 0 ? 'font-bold text-amber-600' : 'text-slate-400'}>{entry.skippedCount}</span>
                                    </td>
                                    <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs text-slate-500">{fmtMoney(entry.buyAmount)} / {fmtMoney(entry.sellAmount)}</td>
                                    <td className="max-w-[300px] py-2.5 pl-3 pr-4 text-xs">
                                        {entry.error ? (
                                            <span className="block truncate font-bold text-red-600" title={entry.error}>失败：{entry.error}</span>
                                        ) : entry.taskId ? (
                                            <div className="flex min-w-0 items-center gap-1.5">
                                                <span
                                                    className={`truncate font-mono sd-mono font-bold ${entry.taskStatus === 'failed' || entry.taskStatus === 'cancelled' ? 'text-red-600' : 'text-emerald-700'}`}
                                                    title={entry.taskError || entry.taskId}
                                                >
                                                    {entry.taskId}
                                                </span>
                                                {entry.taskStatus && TASK_STATUS_STYLE[entry.taskStatus] && (
                                                    <span
                                                        className={`${PILL_SM} shrink-0 px-1.5 ${TASK_STATUS_STYLE[entry.taskStatus].className}`}
                                                        title={entry.taskError || entry.taskStage || undefined}
                                                    >
                                                        {TASK_STATUS_STYLE[entry.taskStatus].label}
                                                    </span>
                                                )}
                                            </div>
                                        ) : (
                                            <span className="block truncate text-slate-500" title={entry.note}>{entry.note || '--'}</span>
                                        )}
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>

                {hasMore && onLoadMore && (
                    <div className="mt-2.5 flex shrink-0 items-center justify-center">
                        <button type="button" onClick={onLoadMore} disabled={loadingMore} className={BTN_SECONDARY_SM}>
                            {loadingMore && <Loader2 size={13} className="animate-spin" />}
                            {loadingMore ? '加载中…' : `加载更多（已显示 ${entries.length} / ${totalCount}）`}
                        </button>
                    </div>
                )}
            </div>
        </section>
    );
};
