import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Modal, Select, Switch } from 'antd';
import { AlertTriangle, FileText, Loader2, RefreshCw, Scissors, Send, Settings2, ShieldAlert, Terminal } from 'lucide-react';
import type { ManualExecutionTaskRecord } from '../../../services/realTradingService';
import { realTradingService } from '../../../services/realTradingService';
import { fmtMoney } from '../policy';
import { DEFAULT_CONFIG } from '../journal';
import type { DecisionConfig, PlanEvaluation } from '../types';
import { BTN_PRIMARY, BTN_SECONDARY, CheckTag, INPUT_CLASS, fmtRatio, type SelectOption } from './ui';

const MODAL_TITLE = 'text-base font-bold leading-6 text-slate-900';
const MODAL_SUB = 'mt-0.5 text-xs text-slate-500';
const MODAL_ICON = 'flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-indigo-50 text-indigo-600';

interface SubmitModalProps {
    open: boolean;
    evaluation: PlanEvaluation | null;
    submitting: boolean;
    submitError: string | null;
    onClose: () => void;
    onSubmit: (note: string) => void;
}

export const SubmitModal: React.FC<SubmitModalProps> = ({ open, evaluation, submitting, submitError, onClose, onSubmit }) => {
    const [note, setNote] = useState('');
    const [confirmed, setConfirmed] = useState(false);
    useEffect(() => {
        if (open) {
            setNote('');
            setConfirmed(false);
        }
    }, [open]);

    const warns = evaluation?.checks.filter((c) => c.status === 'warn') || [];
    const blockedOrders = evaluation?.orders.filter((o) => o.status === 'block') || [];
    const needConfirm = evaluation?.decision === 'REVIEW' || warns.length > 0 || blockedOrders.length > 0;
    const canSubmit = !!evaluation && evaluation.decision !== 'HOLD' && !submitting && (!needConfirm || confirmed);

    return (
        <Modal open={open} onCancel={onClose} footer={null} width={640} title={null} destroyOnHidden>
            <div className="pt-1">
                <div className="flex items-start gap-3">
                    <div className={MODAL_ICON}><Send size={18} /></div>
                    <div className="min-w-0">
                        <h3 className={MODAL_TITLE}>手动提交模拟执行</h3>
                        <p className={MODAL_SUB}>仅模拟盘 · 提交本次预案的全部委托</p>
                    </div>
                </div>

                {evaluation && (
                    <div className="mt-5 space-y-3">
                        <div className="rounded-xl border border-slate-200/80 bg-slate-50/70 p-3">
                            <div className="grid grid-cols-2 gap-2">
                                <div className="col-span-2 flex min-w-0 items-center justify-between gap-3 rounded-xl border border-slate-100 bg-white px-3 py-2">
                                    <span className="shrink-0 text-xs font-bold text-slate-500">策略</span>
                                    <span className="truncate text-xs font-bold text-slate-700" title={evaluation.strategyName}>{evaluation.strategyName}</span>
                                </div>
                                <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-100 bg-white px-3 py-2">
                                    <span className="shrink-0 text-xs font-bold text-slate-500">预测交易日</span>
                                    <span className="truncate font-mono sd-mono text-xs font-bold text-slate-700">{evaluation.predictionDate || '--'}</span>
                                </div>
                                <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-100 bg-white px-3 py-2">
                                    <span className="shrink-0 text-xs font-bold text-slate-500">委托笔数</span>
                                    <span className="truncate font-mono sd-mono text-xs font-bold text-slate-700">
                                        {evaluation.totals.buyCount + evaluation.totals.sellCount} 笔
                                        {evaluation.totals.skippedCount > 0 && (
                                            <span className="ml-1 font-bold text-amber-600">（未生成 {evaluation.totals.skippedCount}）</span>
                                        )}
                                    </span>
                                </div>
                                <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-100 bg-white px-3 py-2">
                                    <span className="shrink-0 text-xs font-bold text-slate-500">买入</span>
                                    <span className="truncate font-mono sd-mono text-xs font-bold text-emerald-700">{evaluation.totals.buyCount} 笔 / {fmtMoney(evaluation.totals.buyAmount)}</span>
                                </div>
                                <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-100 bg-white px-3 py-2">
                                    <span className="shrink-0 text-xs font-bold text-slate-500">卖出</span>
                                    <span className="truncate font-mono sd-mono text-xs font-bold text-red-700">{evaluation.totals.sellCount} 笔 / {fmtMoney(evaluation.totals.sellAmount)}</span>
                                </div>
                            </div>
                        </div>

                        {evaluation.exposure.scaled && Math.abs(evaluation.exposure.rawPost - evaluation.exposure.post) > 0.0005 && (
                            <div className="rounded-xl border border-indigo-200 bg-indigo-50/70 px-3.5 py-3">
                                <div className="flex items-center gap-1.5 text-xs font-bold text-indigo-700">
                                    <Scissors size={13} strokeWidth={2.4} />
                                    已按环境目标自动调仓
                                </div>
                                <p className="mt-1 text-xs leading-5 text-indigo-700/90">
                                    策略原始预案后仓位 {fmtRatio(evaluation.exposure.rawPost, 1)}，已按目标 {fmtRatio(evaluation.exposure.target, 0)} 自动调仓至 {fmtRatio(evaluation.exposure.post, 1)}（低配目标持仓按等权加仓，先剔除低分持仓降仓，再按推理分优先分配买入预算）；本次提交的是调仓后的实际执行清单。
                                </p>
                            </div>
                        )}

                        {evaluation.exposure.lotLimited && (
                            <div className="rounded-xl border border-amber-200 bg-amber-50/70 px-3.5 py-3">
                                <div className="flex items-center gap-1.5 text-xs font-bold text-amber-700">
                                    <AlertTriangle size={13} strokeWidth={2.4} />
                                    整手约束导致未达目标仓位
                                </div>
                                <p className="mt-1 text-xs leading-5 text-amber-700/90">
                                    受 100 股整手限制，按环境目标 {fmtRatio(evaluation.exposure.target, 0)} 调仓后实际计划仓位为 {fmtRatio(evaluation.exposure.post, 1)}，距目标还差 {fmtRatio(evaluation.exposure.targetGap, 2)}；本次提交的是按整手取整后的实际执行清单。
                                </p>
                            </div>
                        )}

                        {evaluation.decision === 'REVIEW' && (
                            <div className="rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-3">
                                <div className="flex items-center gap-1.5 text-xs font-bold text-amber-700"><AlertTriangle size={14} />{evaluation.headline}</div>
                            </div>
                        )}

                        {warns.length > 0 && (
                            <div className="rounded-xl border border-amber-200 bg-amber-50 px-3.5 py-3">
                                <div className="text-xs font-bold text-amber-700">计划级提醒</div>
                                <ul className="mt-2 space-y-1 text-xs leading-5 text-amber-700">
                                    {warns.map((c) => <li key={c.id}>· {c.label}：{c.detail}</li>)}
                                </ul>
                            </div>
                        )}

                        {blockedOrders.length > 0 && (
                            <div className="rounded-xl border border-red-200 bg-red-50 px-3.5 py-3">
                                <div className="text-xs font-bold text-red-700">{blockedOrders.length} 笔委托触发风控拦截，提交即视为人工放行</div>
                                <ul className="mt-2 max-h-[140px] space-y-1.5 overflow-auto pr-1 text-xs leading-5 text-red-700 sd-scroll">
                                    {blockedOrders.map((o) => (
                                        <li key={o.key} className="flex items-start gap-2">
                                            <span className="mt-0.5 shrink-0"><CheckTag status="block" /></span>
                                            <span>{o.actionLabel} {o.name}（{o.symbol}）：{o.checks.filter((c) => c.status === 'block').map((c) => c.detail).join('；')}</span>
                                        </li>
                                    ))}
                                </ul>
                            </div>
                        )}

                        <div>
                            <label className="mb-1.5 block text-xs font-bold text-slate-500">决策备注（可选，记入决策日志）</label>
                            <textarea
                                value={note}
                                onChange={(event) => setNote(event.target.value)}
                                rows={2}
                                placeholder="例如：盘前人工复核后提交"
                                className="w-full resize-none rounded-xl border border-slate-200 bg-white px-3 py-2 text-xs leading-5 text-slate-700 outline-none transition-colors focus:border-indigo-400 focus:ring-2 focus:ring-indigo-100"
                            />
                        </div>

                        {needConfirm && (
                            <label className="flex cursor-pointer items-start gap-2.5 rounded-xl border border-slate-100 bg-slate-50/70 px-3.5 py-3 text-xs leading-5 text-slate-600">
                                <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} className="mt-1 accent-indigo-600" />
                                <span>我已阅读以上提醒与拦截项，确认按预案提交全部委托到模拟盘。</span>
                            </label>
                        )}

                        {submitError && (
                            <div className="flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-xs leading-5 text-red-700">
                                <ShieldAlert size={14} className="mt-0.5 shrink-0" />{submitError}
                            </div>
                        )}
                    </div>
                )}

                <div className="mt-6 flex items-center justify-end gap-2">
                    <button type="button" onClick={onClose} disabled={submitting} className={BTN_SECONDARY}>取消</button>
                    <button type="button" onClick={() => onSubmit(note.trim())} disabled={!canSubmit} className={BTN_PRIMARY}>
                        {submitting ? <Loader2 size={14} className="animate-spin" /> : <Send size={14} />}
                        {submitting ? '提交中…' : '确认提交模拟执行'}
                    </button>
                </div>
            </div>
        </Modal>
    );
};

const statusStyle: Record<string, { label: string; className: string }> = {
    queued: { label: '排队中', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    validating: { label: '校验中', className: 'border-amber-200 bg-amber-50 text-amber-700' },
    dispatching: { label: '派发中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    running: { label: '执行中', className: 'border-indigo-200 bg-indigo-50 text-indigo-700' },
    completed: { label: '已完成', className: 'border-emerald-200 bg-emerald-50 text-emerald-700' },
    failed: { label: '失败', className: 'border-red-200 bg-red-50 text-red-700' },
    cancelled: { label: '已取消', className: 'border-slate-200 bg-slate-100 text-slate-600' },
};

export const RecordsModal: React.FC<{ open: boolean; onClose: () => void; refreshSignal?: number }> = ({ open, onClose, refreshSignal }) => {
    const [tasks, setTasks] = useState<ManualExecutionTaskRecord[]>([]);
    const [loading, setLoading] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [selectedId, setSelectedId] = useState<string | null>(null);
    const [logs, setLogs] = useState<string[]>([]);
    const [logsLoading, setLogsLoading] = useState(false);
    const [reloadKey, setReloadKey] = useState(0);

    const loadTasks = useCallback(async (silent = false) => {
        if (!silent) {
            setLoading(true);
            setError(null);
        }
        try {
            const response = await realTradingService.listManualExecutions(30, { task_type: 'manual' });
            const items = Array.isArray(response.items) ? response.items : [];
            setTasks(items);
            setSelectedId((prev) => prev || items[0]?.task_id || null);
        } catch (err) {
            if (!silent) setError(err instanceof Error ? err.message : '执行记录加载失败');
        } finally {
            if (!silent) setLoading(false);
        }
    }, []);

    useEffect(() => {
        if (open) void loadTasks();
    }, [open, reloadKey, refreshSignal, loadTasks]);

    useEffect(() => {
        if (!open) return;
        const timer = window.setInterval(() => {
            void loadTasks(true);
        }, 3000);
        return () => window.clearInterval(timer);
    }, [open, loadTasks]);

    useEffect(() => {
        if (!open || !selectedId) {
            setLogs([]);
            return;
        }
        let cancelled = false;
        let first = true;
        const fetchLogs = async () => {
            if (first) setLogsLoading(true);
            try {
                const response = await realTradingService.getManualExecutionLogs(selectedId, '0-0', 200);
                if (cancelled) return;
                const entries = Array.isArray(response.entries) ? response.entries : [];
                const lines = entries.map((entry) => `${entry.ts ? new Date(entry.ts).toLocaleTimeString('zh-CN', { hour12: false }) : ''} ${entry.line || ''}`.trim());
                if (lines.length === 0 && response.snapshot?.last_line) lines.push(response.snapshot.last_line);
                setLogs(lines);
            } catch {
                if (!cancelled && first) setLogs(['日志暂不可用']);
            } finally {
                if (!cancelled && first) {
                    setLogsLoading(false);
                    first = false;
                }
            }
        };
        void fetchLogs();
        const timer = window.setInterval(() => {
            void fetchLogs();
        }, 3000);
        return () => {
            cancelled = true;
            window.clearInterval(timer);
        };
    }, [open, selectedId, reloadKey]);

    const selectedTask = useMemo(() => tasks.find((task) => task.task_id === selectedId) || null, [tasks, selectedId]);

    return (
        <Modal open={open} onCancel={onClose} footer={null} width={1040} title={null} destroyOnHidden>
            <div className="pt-1">
                <div className="flex items-center justify-between gap-3 pr-9">
                    <div className="flex items-center gap-3">
                        <div className={MODAL_ICON}><FileText size={18} /></div>
                        <div>
                            <h3 className={MODAL_TITLE}>执行记录</h3>
                            <p className={MODAL_SUB}>模拟盘执行任务与运行日志（状态自动刷新）</p>
                        </div>
                    </div>
                    <button type="button" onClick={() => setReloadKey((value) => value + 1)} disabled={loading} className={BTN_SECONDARY}>
                        <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />刷新
                    </button>
                </div>

                {error && <div className="mt-3 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-xs font-bold text-red-700">{error}</div>}

                <div className="mt-4 grid max-h-[540px] grid-cols-1 gap-3 overflow-hidden md:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
                    <div className="max-h-[540px] overflow-auto rounded-xl border border-slate-100 sd-scroll">
                        <table className="w-full min-w-[580px] text-left text-xs">
                            <thead className="sticky top-0 z-10 bg-slate-50 text-xs font-bold text-slate-500">
                                <tr>
                                    {['创建时间', '预测日', '策略', '状态', '信号/委托', '成功/失败'].map((label) => <th key={label} className="whitespace-nowrap border-b border-slate-100 px-3 py-2.5 font-bold first:pl-4 last:pr-4">{label}</th>)}
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-slate-100">
                                {loading && <tr><td colSpan={6} className="px-3 py-10 text-center text-slate-400"><Loader2 size={16} className="mx-auto animate-spin text-indigo-500" /></td></tr>}
                                {!loading && tasks.length === 0 && <tr><td colSpan={6} className="px-3 py-10 text-center text-xs text-slate-400">暂无执行记录</td></tr>}
                                {!loading && tasks.map((task) => {
                                    const st = statusStyle[task.status] || { label: task.status || '--', className: 'border-slate-200 bg-slate-100 text-slate-600' };
                                    return (
                                        <tr key={task.task_id} onClick={() => setSelectedId(task.task_id)} className={`cursor-pointer transition-colors ${selectedId === task.task_id ? 'bg-indigo-50/60' : 'hover:bg-slate-50/70'}`}>
                                            <td className="whitespace-nowrap px-3 py-2.5 pl-4 font-mono sd-mono text-xs text-slate-600">{task.created_at ? new Date(task.created_at).toLocaleString('zh-CN', { hour12: false }) : '--'}</td>
                                            <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs text-slate-600">{task.prediction_trade_date || '--'}</td>
                                            <td className="max-w-[130px] truncate px-3 py-2.5 text-xs text-slate-700" title={task.strategy_name}>{task.strategy_name || '--'}</td>
                                            <td className="whitespace-nowrap px-3 py-2.5"><span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-black leading-4 ${st.className}`}>{st.label}</span></td>
                                            <td className="whitespace-nowrap px-3 py-2.5 font-mono sd-mono text-xs text-slate-600">{task.signal_count ?? '--'} / {task.order_count ?? '--'}</td>
                                            <td className="whitespace-nowrap px-3 py-2.5 pr-4 font-mono sd-mono text-xs"><span className="font-bold text-emerald-600">{task.success_count ?? 0}</span> / <span className={Number(task.failed_count) > 0 ? 'font-bold text-red-600' : 'text-slate-400'}>{task.failed_count ?? 0}</span></td>
                                        </tr>
                                    );
                                })}
                            </tbody>
                        </table>
                    </div>
                    <div className="flex max-h-[540px] min-h-[240px] flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-950">
                        <div className="flex items-center justify-between border-b border-slate-800 px-3.5 py-2.5 text-xs text-slate-300">
                            <span className="inline-flex items-center gap-1.5 font-bold"><Terminal size={14} />执行日志</span>
                            {selectedTask && <span className="font-mono sd-mono text-[11px] text-slate-500">{selectedTask.task_id.slice(-8)}</span>}
                        </div>
                        {selectedTask && (
                            <div className="grid grid-cols-3 gap-2 border-b border-slate-800 px-3.5 py-2.5 text-[11px] text-slate-400">
                                <div><div className="text-slate-500">进度</div><div className="mt-1 font-mono sd-mono text-xs text-slate-200">{selectedTask.progress ?? 0}%</div></div>
                                <div><div className="text-slate-500">阶段</div><div className="mt-1 truncate text-xs text-slate-200" title={selectedTask.stage || ''}>{selectedTask.stage || '--'}</div></div>
                                <div><div className="text-slate-500">错误</div><div className="mt-1 truncate text-xs text-red-300" title={selectedTask.error_message || ''}>{selectedTask.error_message || '无'}</div></div>
                            </div>
                        )}
                        <div className="min-h-0 flex-1 overflow-auto p-3.5 font-mono sd-mono text-xs leading-5 text-slate-300 sd-scroll">
                            {!selectedTask && <div className="font-sans text-slate-500">选择左侧任务查看日志</div>}
                            {selectedTask && logsLoading && <div className="font-sans text-slate-500">加载日志…</div>}
                            {selectedTask && !logsLoading && logs.length === 0 && <div className="font-sans text-slate-500">暂无日志输出</div>}
                            {selectedTask && !logsLoading && logs.map((line, index) => <div key={index} className="break-all whitespace-pre-wrap">{line}</div>)}
                        </div>
                    </div>
                </div>
            </div>
        </Modal>
    );
};

interface ConfigModalProps {
    open: boolean;
    config: DecisionConfig;
    modelOptions: SelectOption[];
    runOptions: SelectOption[];
    strategyOptions: SelectOption[];
    modelId: string;
    runId: string;
    strategyId: string;
    loadingContext: boolean;
    lastPlanAt: Date | null;
    onModelChange: (value: string) => void;
    onRunChange: (value: string) => void;
    onStrategyChange: (value: string) => void;
    onClose: () => void;
    onSave: (config: DecisionConfig) => void;
}

const INDEX_OPTIONS = [
    { value: '000300.SH', label: '沪深300' },
    { value: '000905.SH', label: '中证500' },
    { value: '000852.SH', label: '中证1000' },
    { value: '000001.SH', label: '上证指数' },
];

const REGIME_FIELDS: Array<{ key: 'attack' | 'shock' | 'defense' | 'crisis'; label: string }> = [
    { key: 'attack', label: '进攻' },
    { key: 'shock', label: '震荡' },
    { key: 'defense', label: '防守' },
    { key: 'crisis', label: '危机' },
];

const toPct = (ratio: number) => Number((ratio * 100).toFixed(2));

interface ConfigDraft {
    indexCode: string;
    exposure: Record<string, string>;
    exposureTolerance: string;
    maxSingleWeight: string;
    drawdownLimit: string;
    liquidityWarnRatio: string;
    liquidityBlockRatio: string;
    priceGapWarn: string;
    staleTradingDays: string;
    excludeSt: boolean;
}

type ConfigTextKey = Exclude<keyof ConfigDraft, 'exposure' | 'indexCode' | 'excludeSt'>;

const GroupHead: React.FC<{ children: React.ReactNode; right?: React.ReactNode }> = ({ children, right }) => (
    <div className="mb-2.5 flex items-center gap-2">
        <span className="h-3 w-[3px] rounded-full bg-indigo-500" />
        <span className="shrink-0 text-xs font-bold text-slate-700">{children}</span>
        <span className="h-px flex-1 bg-slate-100" />
        {right}
    </div>
);

const ContextSelect: React.FC<{ label: string; value: string; options: SelectOption[]; onChange: (value: string) => void; placeholder: string }> = ({ label, value, options, onChange, placeholder }) => (
    <div className="block min-w-0">
        <span className="mb-1 block text-xs font-bold text-slate-500">{label}</span>
        <Select
            value={value || undefined}
            onChange={(next) => {
                const nextValue = String(next ?? '');
                if (nextValue !== value) onChange(nextValue);
            }}
            options={options}
            placeholder={placeholder}
            disabled={options.length === 0}
            showSearch
            optionFilterProp="label"
            popupMatchSelectWidth={false}
            className="w-full sd-config-select"
            classNames={{ popup: { root: 'sd-config-select-popup' } }}
            notFoundContent={options.length === 0 ? placeholder : '无匹配项'}
        />
    </div>
);

export const ConfigModal: React.FC<ConfigModalProps> = ({
    open,
    config,
    modelOptions,
    runOptions,
    strategyOptions,
    modelId,
    runId,
    strategyId,
    loadingContext,
    lastPlanAt,
    onModelChange,
    onRunChange,
    onStrategyChange,
    onClose,
    onSave,
}) => {
    const [draft, setDraft] = useState<ConfigDraft | null>(null);

    useEffect(() => {
        if (!open) return;
        setDraft({
            indexCode: config.indexCode,
            exposure: Object.fromEntries(REGIME_FIELDS.map((f) => [f.key, String(toPct(config.exposure[f.key]))])),
            exposureTolerance: String(toPct(config.exposureTolerance)),
            maxSingleWeight: String(toPct(config.maxSingleWeight)),
            drawdownLimit: String(toPct(config.drawdownLimit)),
            liquidityWarnRatio: String(toPct(config.liquidityWarnRatio)),
            liquidityBlockRatio: String(toPct(config.liquidityBlockRatio)),
            priceGapWarn: String(toPct(config.priceGapWarn)),
            staleTradingDays: String(config.staleTradingDays),
            excludeSt: config.excludeSt !== false,
        });
    }, [open, config]);

    if (!draft) return null;

    const setField = (key: keyof ConfigDraft, value: string) => setDraft({ ...draft, [key]: value });

    const handleSave = () => {
        const num = (value: string, fallback: number) => {
            const n = Number(value);
            return Number.isFinite(n) ? n : fallback;
        };
        const exposure = { ...DEFAULT_CONFIG.exposure };
        REGIME_FIELDS.forEach((f) => {
            exposure[f.key] = Math.min(1, Math.max(0, num(draft.exposure[f.key], DEFAULT_CONFIG.exposure[f.key] * 100) / 100));
        });
        onSave({
            ...config,
            indexCode: draft.indexCode,
            exposure,
            exposureTolerance: Math.max(0, num(draft.exposureTolerance, toPct(config.exposureTolerance)) / 100),
            maxSingleWeight: Math.min(1, Math.max(0.01, num(draft.maxSingleWeight, toPct(config.maxSingleWeight)) / 100)),
            drawdownLimit: Math.min(1, Math.max(0.01, num(draft.drawdownLimit, toPct(config.drawdownLimit)) / 100)),
            liquidityWarnRatio: Math.max(0, num(draft.liquidityWarnRatio, toPct(config.liquidityWarnRatio)) / 100),
            liquidityBlockRatio: Math.max(0, num(draft.liquidityBlockRatio, toPct(config.liquidityBlockRatio)) / 100),
            priceGapWarn: Math.max(0, num(draft.priceGapWarn, toPct(config.priceGapWarn)) / 100),
            staleTradingDays: Math.max(0, Math.round(num(draft.staleTradingDays, config.staleTradingDays))),
            excludeSt: draft.excludeSt,
        });
    };

    const field = (label: string, key: ConfigTextKey, suffix: string) => (
        <label className="block min-w-0">
            <span className="mb-1 block text-xs font-bold text-slate-500">{label}</span>
            <div className="flex items-center gap-2">
                <input
                    type="number"
                    value={draft[key]}
                    onChange={(event) => setField(key, event.target.value)}
                    className={INPUT_CLASS}
                />
                <span className="w-5 shrink-0 text-xs font-bold text-slate-400">{suffix}</span>
            </div>
        </label>
    );

    return (
        <Modal open={open} onCancel={onClose} footer={null} width={720} centered title={null} destroyOnHidden>
            <div className="pt-1">
                <div className="flex items-center gap-3">
                    <div className={MODAL_ICON}><Settings2 size={18} /></div>
                    <div>
                        <h3 className={MODAL_TITLE}>决策配置</h3>
                        <p className={MODAL_SUB}>基础配置、环境目标仓位与风控阈值</p>
                    </div>
                </div>

                <div className="mt-4 space-y-4">
                    <div>
                        <GroupHead
                            right={(
                                <span
                                    className="inline-flex shrink-0 items-center gap-1.5 text-[11px] text-slate-400"
                                    title={lastPlanAt ? '同一模型、批次、策略与目标仓位下复用本机已生成的预案；账户发生变化或点击「重新评估」时才会重新计算' : undefined}
                                >
                                    {loadingContext && <Loader2 size={12} className="animate-spin text-indigo-500" />}
                                    {lastPlanAt ? `预案生成 ${lastPlanAt.toLocaleTimeString('zh-CN', { hour12: false })}` : '等待生成预案'}
                                </span>
                            )}
                        >
                            基础配置
                        </GroupHead>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                            <ContextSelect label="模型" value={modelId} options={modelOptions} onChange={onModelChange} placeholder="暂无可用模型" />
                            <ContextSelect label="推理批次" value={runId} options={runOptions} onChange={onRunChange} placeholder="暂无已完成批次" />
                            <ContextSelect label="策略" value={strategyId} options={strategyOptions} onChange={onStrategyChange} placeholder="暂无策略" />
                        </div>
                    </div>

                    <div className="border-t border-slate-100 pt-3.5">
                        <GroupHead>基准与时效</GroupHead>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                            <div className="block min-w-0">
                                <span className="mb-1 block text-xs font-bold text-slate-500">环境判断基准指数</span>
                                <Select
                                    value={draft.indexCode}
                                    onChange={(next) => setField('indexCode', String(next))}
                                    options={INDEX_OPTIONS.map((o) => ({ value: o.value, label: `${o.label}（${o.value}）` }))}
                                    popupMatchSelectWidth={false}
                                    className="w-full sd-config-select"
                                    classNames={{ popup: { root: 'sd-config-select-popup' } }}
                                />
                            </div>
                            {field('允许落后的交易日数', 'staleTradingDays', '日')}
                        </div>
                    </div>

                    <div className="border-t border-slate-100 pt-3.5">
                        <GroupHead>各环境目标仓位</GroupHead>
                        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                            {REGIME_FIELDS.map((f) => (
                                <label key={f.key} className="block min-w-0">
                                    <span className="mb-1 block text-xs font-bold text-slate-500">{f.label}</span>
                                    <div className="flex items-center gap-2">
                                        <input
                                            type="number"
                                            value={draft.exposure[f.key]}
                                            onChange={(event) => setDraft({ ...draft, exposure: { ...draft.exposure, [f.key]: event.target.value } })}
                                            className={INPUT_CLASS}
                                        />
                                        <span className="w-5 shrink-0 text-xs font-bold text-slate-400">%</span>
                                    </div>
                                </label>
                            ))}
                        </div>
                    </div>

                    <div className="border-t border-slate-100 pt-3.5">
                        <GroupHead>仓位与回撤</GroupHead>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                            {field('仓位超出目标的容差', 'exposureTolerance', '%')}
                            {field('单票成交后权重上限', 'maxSingleWeight', '%')}
                            {field('账户回撤熔断线', 'drawdownLimit', '%')}
                        </div>
                    </div>

                    <div className="border-t border-slate-100 pt-3.5">
                        <GroupHead>成交约束</GroupHead>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                            {field('价格偏离提醒', 'priceGapWarn', '%')}
                            {field('流动性提醒线', 'liquidityWarnRatio', '%')}
                            {field('流动性拦截线', 'liquidityBlockRatio', '%')}
                        </div>
                    </div>

                    <div className="border-t border-slate-100 pt-3.5">
                        <GroupHead>标的过滤</GroupHead>
                        <div className="flex items-center justify-between gap-4 rounded-xl border border-slate-200/80 bg-slate-50/70 px-3 py-2.5">
                            <div className="min-w-0">
                                <div className="text-xs font-bold text-slate-700">剔除 ST / *ST / 退市风险股</div>
                                <p className="mt-0.5 text-[11px] leading-4 text-slate-400">
                                    开启后，决策与提交阶段拦截风险警示股买入；关闭后不额外拦截，按策略候选筛选结果执行（卖出不受限制）。
                                </p>
                            </div>
                            <Switch
                                size="small"
                                checked={draft.excludeSt}
                                onChange={(checked) => setDraft({ ...draft, excludeSt: checked })}
                                aria-label="剔除 ST"
                            />
                        </div>
                    </div>
                </div>

                <div className="mt-5 flex items-center justify-end gap-2">
                    <button type="button" onClick={onClose} className={BTN_SECONDARY}>取消</button>
                    <button type="button" onClick={handleSave} className={BTN_PRIMARY}>保存配置</button>
                </div>
            </div>
        </Modal>
    );
};
