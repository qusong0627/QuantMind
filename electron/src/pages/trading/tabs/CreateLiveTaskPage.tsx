import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Alert, Select, message } from 'antd';
import { Play, RefreshCw, Square } from 'lucide-react';
import { realTradingService } from '../../../services/realTradingService';
import { modelTrainingService } from '../../../services/modelTrainingService';
import { strategyManagementService } from '../../../services/strategyManagementService';
import type { StrategyFile } from '../../../types/backtest/strategy';
import type { ExecutionConfig, LiveTradeConfig } from '../../../types/liveTrading';
import { DEFAULT_REBALANCE_DAYS } from '../../../shared/qlib/rebalance';
import LiveTradeConfigForm from '../components/LiveTradeConfigForm';
import { validateLiveTradeConfig, syncSessionsToTimes } from '../utils/liveTradeConfigValidation';
import { sortTradingStrategies } from '../utils/sortTradingStrategies';

const DEFAULT_EXECUTION_CONFIG: ExecutionConfig = {
    max_buy_drop: -0.03,
    stop_loss: -0.08,
};

const DEFAULT_LIVE_TRADE_CONFIG: LiveTradeConfig = {
    rebalance_days: DEFAULT_REBALANCE_DAYS,
    schedule_type: 'interval',
    trade_weekdays: [],
    enabled_sessions: ['AM'],
    sell_time: '09:30',
    buy_time: '09:35',
    sell_first: true,
    order_type: 'MARKET',
    max_price_deviation: 0.02,
    max_orders_per_cycle: 20,
};

export type LiveTaskSummary = {
    task_id: string;
    strategy_id?: string;
    strategy_name?: string;
    task_name?: string;
    model_id?: string | null;
    status?: string;
    trading_permission?: string;
    initial_capital?: number;
};

interface CreateLiveTaskPageProps {
    userId: string;
    tenantId?: string;
    onTaskStarted?: (taskId: string) => void;
    onTaskStopped?: (taskId: string) => void;
    onSelectTask?: (taskId: string) => void;
    selectedTaskId?: string;
}

const CreateLiveTaskPage: React.FC<CreateLiveTaskPageProps> = ({
    userId,
    tenantId,
    onTaskStarted,
    onTaskStopped,
    onSelectTask,
    selectedTaskId,
}) => {
    const [strategies, setStrategies] = useState<StrategyFile[]>([]);
    const [strategiesLoading, setStrategiesLoading] = useState(false);
    const [models, setModels] = useState<Array<{ model_id: string; label: string }>>([]);
    const [strategyId, setStrategyId] = useState('');
    const [modelId, setModelId] = useState('');
    const [taskName, setTaskName] = useState('');
    const [initialCapital, setInitialCapital] = useState(1_000_000);
    const [executionConfig, setExecutionConfig] = useState<ExecutionConfig>(DEFAULT_EXECUTION_CONFIG);
    const [liveTradeConfig, setLiveTradeConfig] = useState<LiveTradeConfig>(DEFAULT_LIVE_TRADE_CONFIG);
    const [submitting, setSubmitting] = useState(false);
    const [liveTasks, setLiveTasks] = useState<LiveTaskSummary[]>([]);
    const [taskActing, setTaskActing] = useState(false);

    const strategyOptions = useMemo(
        () => sortTradingStrategies(strategies).map((s) => ({
            value: s.id,
            label: s.is_system ? `(内置) ${s.name}` : s.name,
            strategy: s,
        })),
        [strategies],
    );

    const selectedStrategy = strategies.find((s) => s.id === strategyId);
    const issues = useMemo(() => validateLiveTradeConfig(liveTradeConfig), [liveTradeConfig]);
    const runningCount = liveTasks.filter((t) => String(t.status || 'running') === 'running').length;

    const loadStrategies = useCallback(async () => {
        setStrategiesLoading(true);
        try {
            const list = await strategyManagementService.loadStrategies(userId);
            setStrategies(sortTradingStrategies(Array.isArray(list) ? list : []));
        } catch {
            setStrategies([]);
            message.error('加载策略列表失败');
        } finally {
            setStrategiesLoading(false);
        }
    }, [userId]);

    const loadModels = useCallback(async () => {
        try {
            const resp = await modelTrainingService.listUserModels(false);
            const items = (resp.items || []).map((m) => ({
                model_id: m.model_id,
                label: String((m.metadata_json as Record<string, unknown> | undefined)?.display_name || m.model_id),
            }));
            setModels(items);
            if (!modelId && items[0]) setModelId(items[0].model_id);
        } catch {
            setModels([]);
        }
    }, [modelId]);

    const refreshTasks = useCallback(async () => {
        try {
            const resp = await realTradingService.listLiveTasks();
            const tasks = (Array.isArray(resp.tasks) ? resp.tasks : [])
                .map((t) => ({
                    task_id: String(t.task_id || 'legacy'),
                    strategy_id: t.strategy_id != null ? String(t.strategy_id) : undefined,
                    strategy_name: t.strategy_name != null ? String(t.strategy_name) : undefined,
                    task_name: t.task_name != null ? String(t.task_name) : undefined,
                    model_id: t.model_id != null ? String(t.model_id) : null,
                    status: t.status != null ? String(t.status) : undefined,
                    trading_permission: t.trading_permission != null ? String(t.trading_permission) : undefined,
                    initial_capital: typeof t.initial_capital === 'number' ? t.initial_capital : undefined,
                }))
                // 已移除任务归「历史任务」页；本页只展示可操作任务
                .filter((t) => String(t.status || 'running').toLowerCase() !== 'removed');
            setLiveTasks(tasks);
        } catch {
            setLiveTasks([]);
        }
    }, []);

    useEffect(() => {
        void loadStrategies();
        void loadModels();
        void refreshTasks();
        const timer = window.setInterval(() => void refreshTasks(), 10000);
        return () => window.clearInterval(timer);
    }, [loadStrategies, loadModels, refreshTasks]);

    useEffect(() => {
        if (!selectedStrategy) return;
        const liveDefaults = (selectedStrategy.live_defaults || selectedStrategy.live_trade_config || {}) as Partial<LiveTradeConfig>;
        const execDefaults = (selectedStrategy.execution_defaults || selectedStrategy.execution_config || {}) as Partial<ExecutionConfig>;
        const nextLive: LiveTradeConfig = {
            ...DEFAULT_LIVE_TRADE_CONFIG,
            ...liveDefaults,
        };
        nextLive.enabled_sessions = syncSessionsToTimes(
            nextLive.enabled_sessions || [],
            nextLive.sell_time,
            nextLive.buy_time,
        );
        setLiveTradeConfig(nextLive);
        setExecutionConfig({
            ...DEFAULT_EXECUTION_CONFIG,
            ...execDefaults,
        });
    }, [selectedStrategy?.id]); // eslint-disable-line react-hooks/exhaustive-deps

    const handleStart = async () => {
        if (!strategyId) {
            message.warning('请选择策略');
            return;
        }
        if (!selectedStrategy?.is_verified) {
            message.warning('请选择已验证策略');
            return;
        }
        if (issues.length > 0) {
            message.error(issues[0].message);
            return;
        }
        if (runningCount >= 10) {
            message.warning('每个用户最多同时运行 10 个模拟任务');
            return;
        }
        setSubmitting(true);
        try {
            const resp = await realTradingService.startLiveTask({
                strategy_id: strategyId,
                model_id: modelId || undefined,
                initial_capital: initialCapital,
                task_name: taskName.trim() || undefined,
                execution_config: executionConfig,
                live_trade_config: liveTradeConfig,
            }) as { task?: { task_id?: string }; trading_permission?: string };
            const newId = resp?.task?.task_id ? String(resp.task.task_id) : '';
            message.success('模拟实盘任务已启动');
            setTaskName('');
            await refreshTasks();
            if (newId) {
                onTaskStarted?.(newId);
                onSelectTask?.(newId);
            }
            window.dispatchEvent(new Event('refresh-strategy-status'));
        } catch (err: unknown) {
            const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
            message.error(typeof detail === 'string' ? detail : realTradingService.getFriendlyError(err));
        } finally {
            setSubmitting(false);
        }
    };

    const handleStopTask = async (taskId: string) => {
        setTaskActing(true);
        try {
            if (taskId === 'legacy') {
                await realTradingService.stop(userId, tenantId);
            } else {
                await realTradingService.stopLiveTask(taskId);
            }
            message.success('任务已停止');
            await refreshTasks();
            onTaskStopped?.(taskId);
            window.dispatchEvent(new Event('refresh-strategy-status'));
        } catch (err: unknown) {
            const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
            message.error(typeof detail === 'string' ? detail : '停止任务失败');
        } finally {
            setTaskActing(false);
        }
    };

    const handleRemoveTask = async (taskId: string) => {
        setTaskActing(true);
        try {
            if (taskId === 'legacy') {
                await realTradingService.stop(userId, tenantId);
            } else {
                await realTradingService.removeLiveTask(taskId);
            }
            message.success('任务已移除，可在「历史任务」查看');
            await refreshTasks();
            onTaskStopped?.(taskId);
            window.dispatchEvent(new Event('refresh-strategy-status'));
        } catch (err: unknown) {
            const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
            message.error(typeof detail === 'string' ? detail : '移除任务失败');
        } finally {
            setTaskActing(false);
        }
    };

    return (
        <div className="h-full overflow-y-auto custom-scrollbar">
            <div className="mx-auto flex max-w-5xl flex-col gap-4 p-4 pb-12">
                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                    <div className="mb-1 text-[12px] font-extrabold uppercase tracking-[0.18em] text-slate-400">
                        New live task
                    </div>
                    <h2 className="text-lg font-bold text-slate-800">创建任务</h2>
                    <p className="mt-1 text-xs text-slate-500">
                        选择模型与策略，配置调仓/买卖时点与风控参数后启动。每个用户最多并行 10 个模拟任务。
                    </p>
                </div>

                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                    <div className="mb-3 text-sm font-bold text-slate-800">基础配置</div>
                    <div className="mb-3">
                        <div className="mb-1.5 text-xs font-semibold text-slate-600">任务名（选填）</div>
                        <input
                            type="text"
                            maxLength={64}
                            value={taskName}
                            onChange={(e) => setTaskName(e.target.value)}
                            placeholder="例如：观察窗口备注 / 对照实验"
                            className="w-full rounded-xl border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900 outline-none focus:border-indigo-500"
                        />
                    </div>
                    <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                        <div>
                            <div className="mb-1.5 text-xs font-semibold text-slate-600">策略</div>
                            <div className="flex gap-2">
                                <Select
                                    value={strategyId || undefined}
                                    onChange={(v) => setStrategyId(String(v))}
                                    options={strategyOptions}
                                    placeholder="选择已验证策略"
                                    className="w-full"
                                    showSearch
                                    loading={strategiesLoading}
                                    optionFilterProp="label"
                                />
                                <button
                                    type="button"
                                    onClick={() => void loadStrategies()}
                                    className="rounded-lg border border-slate-200 p-2 text-slate-400 hover:text-indigo-600"
                                    title="刷新策略"
                                >
                                    <RefreshCw size={14} className={strategiesLoading ? 'animate-spin' : ''} />
                                </button>
                            </div>
                        </div>
                        <div>
                            <div className="mb-1.5 text-xs font-semibold text-slate-600">评分模型</div>
                            <Select
                                value={modelId || undefined}
                                onChange={(v) => setModelId(String(v))}
                                options={models.map((m) => ({ value: m.model_id, label: m.label }))}
                                placeholder="选择评分模型"
                                className="w-full"
                                showSearch
                                optionFilterProp="label"
                            />
                        </div>
                        <div>
                            <div className="mb-1.5 text-xs font-semibold text-slate-600">初始资金（元）</div>
                            <input
                                type="number"
                                min={10000}
                                step={10000}
                                value={initialCapital}
                                onChange={(e) => setInitialCapital(Number(e.target.value) || 1_000_000)}
                                className="w-full rounded-xl border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-900 outline-none focus:border-indigo-500"
                            />
                        </div>
                    </div>
                    {selectedStrategy && !selectedStrategy.is_verified && (
                        <Alert className="mt-3" type="warning" showIcon message="该策略未经验证，无法启动模拟实盘" />
                    )}
                </div>

                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                    <div className="mb-3 text-sm font-bold text-slate-800">策略执行参数</div>
                    <p className="mb-3 text-xs text-slate-500">
                        调仓节奏、买卖时点、股票池与风控拦截——与原先「开启实时模拟」向导一致。
                    </p>
                    <LiveTradeConfigForm
                        executionConfig={executionConfig}
                        liveTradeConfig={liveTradeConfig}
                        onExecutionConfigChange={setExecutionConfig}
                        onLiveTradeConfigChange={setLiveTradeConfig}
                        validationIssues={issues}
                    />
                    <div className="mt-4 flex justify-end">
                        <button
                            type="button"
                            disabled={submitting || runningCount >= 10 || !strategyId}
                            onClick={() => void handleStart()}
                            className={`inline-flex items-center gap-2 rounded-xl px-6 py-2.5 text-xs font-bold text-white shadow-sm ${
                                submitting || runningCount >= 10 || !strategyId
                                    ? 'bg-slate-300'
                                    : 'bg-indigo-600 hover:bg-indigo-700'
                            }`}
                        >
                            <Play size={14} />
                            {submitting ? '启动中…' : `启动实盘任务（${runningCount}/10）`}
                        </button>
                    </div>
                </div>

                <div className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
                    <div className="mb-3 flex items-center justify-between">
                        <div className="text-sm font-bold text-slate-800">任务列表</div>
                        <div className="text-xs text-slate-400">{runningCount}/10 运行中</div>
                    </div>
                    {liveTasks.length === 0 ? (
                        <div className="text-xs text-slate-400">暂无任务。配置上方参数后启动。</div>
                    ) : (
                        <div className="space-y-2">
                            {liveTasks.map((task) => {
                                const tid = task.task_id;
                                const selected = selectedTaskId === tid;
                                const status = String(task.status || 'running').toLowerCase();
                                const stopped = status === 'stopped';
                                const statusLabel = stopped
                                    ? '已停止'
                                    : (task.trading_permission || status);
                                return (
                                    <div
                                        key={tid}
                                        className={`flex items-center justify-between gap-2 rounded-xl border px-3 py-2 ${
                                            selected ? 'border-indigo-200 bg-indigo-50' : 'border-slate-200 bg-slate-50'
                                        }`}
                                    >
                                        <button
                                            type="button"
                                            className="min-w-0 text-left"
                                            onClick={() => onSelectTask?.(tid)}
                                        >
                                            <div className="truncate text-xs font-semibold text-slate-800">
                                                {task.strategy_name || task.strategy_id || tid}
                                            </div>
                                            <div className="truncate text-[11px] text-slate-500">
                                                {(task.task_name || '').trim() || '未命名'} · {task.model_id || '默认模型'} · {statusLabel}
                                            </div>
                                            <div className="truncate font-mono text-[10px] text-slate-400">{tid}</div>
                                        </button>
                                        <div className="flex shrink-0 items-center gap-1.5">
                                            {!stopped && (
                                                <button
                                                    type="button"
                                                    disabled={taskActing}
                                                    onClick={() => void handleStopTask(tid)}
                                                    className="inline-flex items-center gap-1 rounded-lg border border-red-200 px-2 py-1 text-[11px] font-semibold text-red-600 hover:bg-red-50"
                                                >
                                                    <Square size={11} fill="currentColor" /> 停止
                                                </button>
                                            )}
                                            {tid !== 'legacy' && (
                                                <button
                                                    type="button"
                                                    disabled={taskActing}
                                                    onClick={() => void handleRemoveTask(tid)}
                                                    className="inline-flex items-center gap-1 rounded-lg border border-slate-200 px-2 py-1 text-[11px] font-semibold text-slate-600 hover:bg-slate-50 disabled:opacity-50"
                                                >
                                                    移除
                                                </button>
                                            )}
                                        </div>
                                    </div>
                                );
                            })}
                        </div>
                    )}
                </div>
            </div>
        </div>
    );
};

export default CreateLiveTaskPage;
