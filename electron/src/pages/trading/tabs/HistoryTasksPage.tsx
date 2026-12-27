import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Spin } from 'antd';
import {
    CartesianGrid,
    Line,
    LineChart,
    ResponsiveContainer,
    Tooltip,
    XAxis,
    YAxis,
} from 'recharts';
import { History, RefreshCw } from 'lucide-react';
import { realTradingService } from '../../../services/realTradingService';
import type { LiveTaskPerformance } from '../../../services/realTradingService';

type RemovedTaskSummary = {
    task_id: string;
    strategy_id?: string;
    strategy_name?: string;
    task_name?: string;
    model_id?: string | null;
    status?: string;
    initial_capital?: number;
    started_at?: string;
    stopped_at?: string;
};

interface HistoryTasksPageProps {
    isActive: boolean;
}

const formatMoney = (value?: number) => {
    if (value === undefined || !Number.isFinite(value)) return '—';
    return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
};

const formatSigned = (value?: number) => {
    if (value === undefined || !Number.isFinite(value)) return '—';
    return `${value > 0 ? '+' : ''}${formatMoney(value)}`;
};

const pnlClass = (value?: number) => {
    if (!value) return 'text-slate-800';
    return value > 0 ? 'text-red-600' : 'text-emerald-600';
};

const formatTs = (value?: string) => {
    if (!value) return '—';
    const d = new Date(value);
    if (Number.isNaN(d.getTime())) return String(value).slice(0, 19);
    return d.toLocaleString('zh-CN', { hour12: false });
};

const HistoryTasksPage: React.FC<HistoryTasksPageProps> = ({ isActive }) => {
    const [tasks, setTasks] = useState<RemovedTaskSummary[]>([]);
    const [selectedTaskId, setSelectedTaskId] = useState('');
    const [listLoading, setListLoading] = useState(false);
    const [perfLoading, setPerfLoading] = useState(false);
    const [perf, setPerf] = useState<LiveTaskPerformance | null>(null);
    const [error, setError] = useState<string | null>(null);

    const refreshTasks = useCallback(async () => {
        setListLoading(true);
        try {
            const resp = await realTradingService.listLiveTasks();
            const removed = (Array.isArray(resp.tasks) ? resp.tasks : [])
                .map((t) => ({
                    task_id: String(t.task_id || ''),
                    strategy_id: t.strategy_id != null ? String(t.strategy_id) : undefined,
                    strategy_name: t.strategy_name != null ? String(t.strategy_name) : undefined,
                    task_name: t.task_name != null ? String(t.task_name) : undefined,
                    model_id: t.model_id != null ? String(t.model_id) : null,
                    status: t.status != null ? String(t.status) : undefined,
                    initial_capital: typeof t.initial_capital === 'number' ? t.initial_capital : undefined,
                    started_at: t.started_at != null ? String(t.started_at) : undefined,
                    stopped_at: t.stopped_at != null ? String(t.stopped_at) : undefined,
                }))
                .filter((t) => t.task_id && String(t.status || '').toLowerCase() === 'removed')
                .sort((a, b) => String(b.stopped_at || b.started_at || '').localeCompare(String(a.stopped_at || a.started_at || '')));
            setTasks(removed);
            setSelectedTaskId((prev) => {
                if (prev && removed.some((t) => t.task_id === prev)) return prev;
                return removed[0]?.task_id || '';
            });
        } catch {
            setTasks([]);
            setSelectedTaskId('');
        } finally {
            setListLoading(false);
        }
    }, []);

    const loadPerf = useCallback(async (taskId: string) => {
        if (!taskId) {
            setPerf(null);
            return;
        }
        setPerfLoading(true);
        setError(null);
        try {
            const resp = await realTradingService.getLiveTaskPerformance(taskId, 365);
            setPerf(resp);
        } catch (err: unknown) {
            setPerf(null);
            const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
            setError(typeof detail === 'string' ? detail : '加载历史收益失败');
        } finally {
            setPerfLoading(false);
        }
    }, []);

    useEffect(() => {
        if (!isActive) return;
        void refreshTasks();
        const timer = window.setInterval(() => void refreshTasks(), 15000);
        return () => window.clearInterval(timer);
    }, [isActive, refreshTasks]);

    useEffect(() => {
        if (!isActive || !selectedTaskId) return;
        void loadPerf(selectedTaskId);
    }, [isActive, selectedTaskId, loadPerf]);

    const selected = useMemo(
        () => tasks.find((t) => t.task_id === selectedTaskId) || null,
        [tasks, selectedTaskId],
    );

    const kpis = [
        { label: '累计盈亏', value: formatSigned(perf?.total_pnl), tone: pnlClass(perf?.total_pnl) },
        { label: '收益率', value: perf ? `${(perf.return_ratio * 100).toFixed(2)}%` : '—', tone: pnlClass(perf?.total_pnl) },
        { label: '最大回撤', value: perf ? `${(perf.max_drawdown * 100).toFixed(2)}%` : '—', tone: 'text-slate-800' },
        { label: '日胜率', value: perf ? `${(perf.daily_win_rate * 100).toFixed(1)}%` : '—', tone: 'text-slate-800' },
        { label: '成交笔数', value: perf ? String(perf.trade_count) : '—', tone: 'text-slate-800' },
        { label: '手续费合计', value: formatMoney(perf?.total_fee), tone: 'text-slate-800' },
        { label: '结束权益', value: formatMoney(perf?.current_asset), tone: 'text-slate-800' },
        { label: '初始资金', value: formatMoney(selected?.initial_capital ?? perf?.initial_capital), tone: 'text-slate-800' },
    ];

    return (
        <div className="h-full overflow-y-auto custom-scrollbar">
            <div className="mx-auto flex max-w-6xl flex-col gap-4 p-4 pb-12">
                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                    <div className="mb-1 text-[12px] font-extrabold uppercase tracking-[0.18em] text-slate-400">
                        Removed tasks
                    </div>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                            <h2 className="text-lg font-bold text-slate-800">历史任务</h2>
                            <p className="mt-1 text-xs text-slate-500">
                                仅展示已移除任务。顶栏任务选择不再包含这些记录，可在此查看历史收益与曲线。
                            </p>
                        </div>
                        <button
                            type="button"
                            onClick={() => void refreshTasks()}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-semibold text-slate-600 hover:bg-slate-50"
                        >
                            <RefreshCw size={12} className={listLoading ? 'animate-spin' : ''} />
                            刷新
                        </button>
                    </div>
                </div>

                <div className="grid grid-cols-1 gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
                    <div className="rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm">
                        <div className="mb-3 flex items-center gap-2 text-sm font-bold text-slate-800">
                            <History size={15} className="text-indigo-600" />
                            已移除列表
                            <span className="ml-auto text-[11px] font-medium text-slate-400">{tasks.length}</span>
                        </div>
                        {listLoading && tasks.length === 0 ? (
                            <div className="flex justify-center py-10"><Spin /></div>
                        ) : tasks.length === 0 ? (
                            <div className="py-10 text-center text-xs text-slate-400">暂无已移除任务</div>
                        ) : (
                            <div className="max-h-[640px] space-y-2 overflow-y-auto custom-scrollbar pr-1">
                                {tasks.map((task) => {
                                    const selectedRow = selectedTaskId === task.task_id;
                                    return (
                                        <button
                                            key={task.task_id}
                                            type="button"
                                            onClick={() => setSelectedTaskId(task.task_id)}
                                            className={`w-full rounded-xl border px-3 py-2.5 text-left transition ${
                                                selectedRow
                                                    ? 'border-indigo-200 bg-indigo-50'
                                                    : 'border-slate-200 bg-slate-50 hover:border-slate-300'
                                            }`}
                                        >
                                            <div className="truncate text-xs font-semibold text-slate-800">
                                                {task.strategy_name || task.strategy_id || task.task_id}
                                            </div>
                                            <div className="mt-0.5 truncate text-[11px] text-slate-500">
                                                {(task.task_name || '').trim() || '未命名'} · {task.model_id || '默认模型'}
                                            </div>
                                            <div className="mt-0.5 truncate font-mono text-[10px] text-slate-400">
                                                {task.task_id}
                                            </div>
                                            <div className="mt-1 text-[10px] text-slate-400">
                                                移除于 {formatTs(task.stopped_at)}
                                            </div>
                                        </button>
                                    );
                                })}
                            </div>
                        )}
                    </div>

                    <div className="space-y-4">
                        {!selectedTaskId ? (
                            <div className="rounded-[22px] border border-slate-200/80 bg-white p-8 text-center text-sm text-slate-400 shadow-sm">
                                选择左侧任务查看历史收益
                            </div>
                        ) : perfLoading && !perf ? (
                            <div className="flex items-center justify-center rounded-[22px] border border-slate-200/80 bg-white py-16 shadow-sm">
                                <Spin />
                            </div>
                        ) : error ? (
                            <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 text-sm text-slate-500 shadow-sm">
                                {error}
                            </div>
                        ) : (
                            <>
                                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <div className="text-sm font-bold text-slate-800">
                                            {selected?.strategy_name || selected?.strategy_id || selectedTaskId}
                                        </div>
                                        <span className="rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 text-[11px] font-semibold text-slate-500">
                                            已移除
                                        </span>
                                    </div>
                                    <div className="mt-3 grid grid-cols-1 gap-1 text-xs text-slate-500 md:grid-cols-2">
                                        <div>任务名：<span className="font-semibold text-slate-700">{(selected?.task_name || '').trim() || '未命名'}</span></div>
                                        <div>模型：<span className="font-mono text-slate-700">{selected?.model_id || '默认模型'}</span></div>
                                        <div>启动：<span className="font-mono text-slate-700">{formatTs(selected?.started_at)}</span></div>
                                        <div>移除：<span className="font-mono text-slate-700">{formatTs(selected?.stopped_at)}</span></div>
                                    </div>
                                </div>

                                <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                                    {kpis.map((item) => (
                                        <div key={item.label} className="rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm">
                                            <div className="text-[12px] font-semibold text-slate-500">{item.label}</div>
                                            <div className={`mt-1 font-mono text-lg font-bold ${item.tone}`}>{item.value}</div>
                                        </div>
                                    ))}
                                </div>

                                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                                    <div className="mb-3 text-sm font-bold text-slate-800">权益曲线</div>
                                    {(perf?.equity_curve || []).length === 0 ? (
                                        <div className="py-10 text-center text-xs text-slate-400">暂无日快照记录</div>
                                    ) : (
                                        <div className="h-[320px] w-full">
                                            <ResponsiveContainer width="100%" height="100%">
                                                <LineChart data={perf?.equity_curve || []}>
                                                    <CartesianGrid stroke="#e2e8f0" strokeDasharray="3 3" />
                                                    <XAxis dataKey="date" tick={{ fontSize: 11, fill: '#64748b' }} />
                                                    <YAxis
                                                        tick={{ fontSize: 11, fill: '#64748b' }}
                                                        domain={['auto', 'auto']}
                                                        tickFormatter={(v) => Number(v).toLocaleString('zh-CN')}
                                                    />
                                                    <Tooltip
                                                        formatter={(value: number) => formatMoney(Number(value))}
                                                        labelFormatter={(label) => `日期 ${label}`}
                                                    />
                                                    <Line
                                                        type="monotone"
                                                        dataKey="total_asset"
                                                        name="总资产"
                                                        stroke="#4f46e5"
                                                        strokeWidth={2}
                                                        dot={false}
                                                    />
                                                </LineChart>
                                            </ResponsiveContainer>
                                        </div>
                                    )}
                                </div>
                            </>
                        )}
                    </div>
                </div>
            </div>
        </div>
    );
};

export default HistoryTasksPage;
