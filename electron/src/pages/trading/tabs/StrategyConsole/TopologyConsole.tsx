import React, { useMemo, useState } from 'react';
import { Activity, Square, Trash2 } from 'lucide-react';
import { useAppSelector } from '../../../../store';
import { selectCurrentMarket } from '../../../../store/slices/uiSlice';
import { useRuntimeOverview } from './hooks/useRuntimeOverview';
import type { ConsoleTradingMode } from './hooks/useRuntimeOverview';
import InputLayer from './layers/InputLayer';
import RuntimeLayer from './layers/RuntimeLayer';
import OutputLayer from './layers/OutputLayer';
import LogPanel from './layers/LogPanel';
import { RUN_STATE_META } from './topologyTypes';

interface TopologyConsoleProps {
    tenantId: string;
    userId: string;
    tradingMode?: 'real' | 'simulation';
    onStop: () => Promise<void>;
    onStopTask?: (taskId: string) => Promise<void>;
    onRemoveTask?: (taskId: string) => Promise<void>;
    onOpenManualTask?: () => void;
    onOpenHistory?: () => void;
    onOpenCreateTask?: () => void;
    selectedTaskId?: string;
    selectedTaskLabel?: string;
}

const MARKET_BROKER_LABEL: Record<string, string> = {
    CN: '通达信实盘交易',
    HK: '券商实盘交易（富途/老虎）',
    US: '券商实盘交易（老虎/富途）',
    FUTURES: '暂无券商通道',
    CRYPTO: '暂无券商通道',
};

/**
 * 拓扑控制台：输入层 → 运行层（状态+计划） → 交易记录 → 日志折叠。
 * 模拟盘：任务创建在「创建任务」页，任务切换在顶部「模拟账户」旁下拉。
 */
const TopologyConsole: React.FC<TopologyConsoleProps> = ({
    tenantId,
    userId,
    tradingMode,
    onStop,
    onStopTask,
    onRemoveTask,
    onOpenManualTask,
    onOpenHistory,
    onOpenCreateTask,
    selectedTaskId = 'legacy',
    selectedTaskLabel,
}) => {
    const currentMarket = useAppSelector(selectCurrentMarket);
    const mode: ConsoleTradingMode = tradingMode === 'simulation' ? 'simulation' : 'real';
    const isSim = mode === 'simulation';
    const overview = useRuntimeOverview(tenantId, userId, mode, currentMarket, true, selectedTaskId);
    const { status, latestRun, defaultModel, runState, nodes, ready } = overview;

    const [logsOpen, setLogsOpen] = useState(false);
    const [stopping, setStopping] = useState(false);

    const isRunning =
        runState === 'running' || runState === 'starting' || runState === 'observing';
    const runMeta = RUN_STATE_META[runState];

    const defaultModelName = useMemo(() => {
        const metadata = (defaultModel?.metadata_json || {}) as Record<string, unknown>;
        const displayName = typeof metadata.display_name === 'string' ? metadata.display_name.trim() : '';
        return displayName || defaultModel?.model_id || '未配置默认模型';
    }, [defaultModel]);

    const handleStop = async () => {
        setStopping(true);
        try {
            if (isSim && onStopTask && selectedTaskId) {
                await onStopTask(selectedTaskId);
            } else {
                await onStop();
            }
        } finally {
            setStopping(false);
        }
    };

    const handleRemove = async () => {
        if (!onRemoveTask || !selectedTaskId) return;
        setStopping(true);
        try {
            await onRemoveTask(selectedTaskId);
        } finally {
            setStopping(false);
        }
    };

    return (
        <div className="h-full overflow-y-auto custom-scrollbar">
            <div className="p-4 flex flex-col gap-3 pb-12">
                <div className="bg-white rounded-2xl shadow-xs border border-slate-200/80 p-4 px-6 flex flex-col md:flex-row items-center justify-between gap-4">
                    <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-3 mb-1.5">
                            <div className={`w-2.5 h-2.5 rounded-full ${runMeta.dot}`} />
                            <h2 className="text-lg font-bold text-slate-800">
                                {isSim ? '全自动实盘模拟控制台' : '全自动实盘交易控制台'}
                            </h2>
                            <span className={`px-2 py-0.5 rounded-full text-[10px] font-black border ${runMeta.banner}`}>
                                {runMeta.label}
                            </span>
                        </div>
                        <div className="flex flex-wrap items-center gap-4 text-slate-500 text-xs">
                            <span className="flex items-center gap-1.5">
                                <Activity size={13} className={isSim ? 'text-indigo-500' : 'text-red-500'} />
                                模式: <span className={`font-bold ${isSim ? 'text-indigo-600' : 'text-red-600'}`}>
                                    {isSim ? '实盘模拟运行' : (MARKET_BROKER_LABEL[currentMarket] || '通达信实盘交易')}
                                </span>
                            </span>
                            <span className="text-slate-200">|</span>
                            <span className="font-mono">USER: {userId}</span>
                            {isSim && (
                                <>
                                    <span className="text-slate-200">|</span>
                                    <span className="truncate text-slate-500" title={selectedTaskId}>
                                        任务: <span className="font-semibold text-slate-700">{selectedTaskLabel || selectedTaskId}</span>
                                    </span>
                                </>
                            )}
                            {overview.lastUpdatedAt && (
                                <>
                                    <span className="text-slate-200">|</span>
                                    <span className="text-slate-400">
                                        更新于 {new Date(overview.lastUpdatedAt).toLocaleTimeString()}
                                    </span>
                                </>
                            )}
                        </div>
                    </div>
                    <div className="flex items-center gap-2.5">
                        {isSim && onOpenCreateTask && (
                            <button
                                type="button"
                                onClick={onOpenCreateTask}
                                className="px-4 py-2 rounded-xl text-xs font-bold border border-indigo-200 text-indigo-600 bg-indigo-50 hover:bg-indigo-100"
                            >
                                创建任务
                            </button>
                        )}
                        {isRunning && (
                            <button
                                type="button"
                                disabled={stopping}
                                onClick={() => void handleStop()}
                                className="px-8 py-2.5 bg-red-500 hover:bg-red-600 text-white rounded-xl font-bold shadow-sm flex items-center gap-2 text-xs disabled:opacity-60"
                            >
                                <Square size={16} fill="currentColor" /> 停止当前任务
                            </button>
                        )}
                        {isSim && onRemoveTask && selectedTaskId && selectedTaskId !== 'legacy' && (
                            <button
                                type="button"
                                disabled={stopping}
                                onClick={() => void handleRemove()}
                                className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 px-4 py-2 text-xs font-bold text-slate-600 hover:bg-slate-50 disabled:opacity-60"
                            >
                                <Trash2 size={14} /> 移除任务
                            </button>
                        )}
                    </div>
                </div>

                <InputLayer nodes={nodes} loading={!ready.precheck} />

                <RuntimeLayer
                    runState={runState}
                    status={status}
                    loading={!ready.status}
                    latestRun={latestRun}
                    defaultModelName={defaultModelName}
                />

                <OutputLayer
                    recentOrders={overview.recentOrders}
                    ordersLoading={!overview.ordersReady}
                    onOpenHistory={onOpenHistory}
                    onOpenManualTask={onOpenManualTask}
                    logsOpen={logsOpen}
                    onToggleLogs={() => setLogsOpen(!logsOpen)}
                />

                <LogPanel
                    taskId={status?.latest_hosted_task?.task_id || null}
                    open={logsOpen}
                    onToggle={() => setLogsOpen(!logsOpen)}
                />
            </div>
        </div>
    );
};

export default TopologyConsole;
