import React, { useCallback, useEffect, useState } from 'react';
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
import { realTradingService } from '../../../services/realTradingService';
import type { LiveTaskPerformance } from '../../../services/realTradingService';

interface PerformanceAnalysisPageProps {
    taskId: string;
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

const PerformanceAnalysisPage: React.FC<PerformanceAnalysisPageProps> = ({ taskId, isActive }) => {
    const [data, setData] = useState<LiveTaskPerformance | null>(null);
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState<string | null>(null);

    const load = useCallback(async () => {
        if (!taskId) return;
        setLoading(true);
        setError(null);
        try {
            const resp = await realTradingService.getLiveTaskPerformance(taskId, 365);
            setData(resp);
        } catch (err: unknown) {
            setData(null);
            const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
            setError(typeof detail === 'string' ? detail : '加载收益分析失败');
        } finally {
            setLoading(false);
        }
    }, [taskId]);

    useEffect(() => {
        if (!isActive) return;
        void load();
        const timer = window.setInterval(() => void load(), 15000);
        return () => window.clearInterval(timer);
    }, [isActive, load]);

    const status = String(data?.status || '').toLowerCase();
    const inactive = status === 'removed' || status === 'stopped';

    const kpis = [
        { label: '累计盈亏', value: formatSigned(data?.total_pnl), tone: pnlClass(data?.total_pnl) },
        { label: '收益率', value: data ? `${(data.return_ratio * 100).toFixed(2)}%` : '—', tone: pnlClass(data?.total_pnl) },
        { label: '今日盈亏', value: formatSigned(data?.today_pnl), tone: pnlClass(data?.today_pnl) },
        { label: '最大回撤', value: data ? `${(data.max_drawdown * 100).toFixed(2)}%` : '—', tone: 'text-slate-800' },
        { label: '日胜率', value: data ? `${(data.daily_win_rate * 100).toFixed(1)}%` : '—', tone: 'text-slate-800' },
        { label: '成交笔数', value: data ? String(data.trade_count) : '—', tone: 'text-slate-800' },
        { label: '手续费合计', value: formatMoney(data?.total_fee), tone: 'text-slate-800' },
        { label: '当前权益', value: formatMoney(data?.current_asset), tone: 'text-slate-800' },
    ];

    return (
        <div className="h-full overflow-y-auto custom-scrollbar">
            <div className="mx-auto flex max-w-6xl flex-col gap-4 p-4 pb-12">
                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                    <div className="mb-1 text-[12px] font-extrabold uppercase tracking-[0.18em] text-slate-400">
                        Performance
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                        <h2 className="text-lg font-bold text-slate-800">收益分析</h2>
                        {inactive && (
                            <span className="rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 text-[11px] font-semibold text-slate-500">
                                {status === 'removed' ? '已移除 · 请到历史任务' : '已停止'}
                            </span>
                        )}
                    </div>
                    <p className="mt-1 text-xs text-slate-500">
                        按顶栏当前选中任务统计运行以来收益。已移除任务请到左侧「历史任务」查看。
                    </p>
                    {data && (
                        <div className="mt-3 grid grid-cols-1 gap-1 text-xs text-slate-500 md:grid-cols-2">
                            <div>策略：<span className="font-semibold text-slate-700">{data.strategy_name || data.strategy_id || '—'}</span></div>
                            <div>任务名：<span className="font-semibold text-slate-700">{(data.task_name || '').trim() || '未命名'}</span></div>
                            <div>模型：<span className="font-mono text-slate-700">{data.model_id || '默认模型'}</span></div>
                            <div>任务 ID：<span className="font-mono text-slate-700">{data.task_id}</span></div>
                        </div>
                    )}
                </div>

                {loading && !data ? (
                    <div className="flex items-center justify-center rounded-[22px] border border-slate-200/80 bg-white py-16 shadow-sm">
                        <Spin />
                    </div>
                ) : error ? (
                    <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 text-sm text-slate-500 shadow-sm">
                        {error}
                    </div>
                ) : (
                    <>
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
                            {(data?.equity_curve || []).length === 0 ? (
                                <div className="py-10 text-center text-xs text-slate-400">暂无日快照，启动后会逐步生成。</div>
                            ) : (
                                <div className="h-[320px] w-full">
                                    <ResponsiveContainer width="100%" height="100%">
                                        <LineChart data={data?.equity_curve || []}>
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
    );
};

export default PerformanceAnalysisPage;
