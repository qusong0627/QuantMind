import React, { useEffect, useMemo, useRef, useState } from 'react';
import './smart-decision.css';
import { AlertTriangle, Bot, ClipboardList, LineChart, RefreshCw, ScrollText, ShieldCheck } from 'lucide-react';
import { Modal, Select, message } from 'antd';
import type {
    ManualExecutionPreview,
    SmartDecisionAlert,
    SmartDecisionConfigResponse,
    SmartDecisionRobotOverview,
    SmartDecisionStatus,
} from '../../services/realTradingService';
import { realTradingService } from '../../services/realTradingService';
import { modelTrainingService } from '../../services/modelTrainingService';
import type { InferenceRunRecord } from '../../services/modelTrainingService';
import { strategyManagementService } from '../../services/strategyManagementService';
import type { StrategyFile } from '../../types/backtest/strategy';
import {
    fetchCompositeSeries,
    fetchInferenceSignals,
    fetchLatestBreadth,
    fetchFundBackground,
    fetchSimulationAccount,
    fetchStockKline,
} from './api';
import { computeRegime } from './regime';
import { buildSignalLookup, drawdownFromSeries, evaluatePlan, executionWindowOpen } from './policy';
import {
    DEFAULT_CONFIG,
    loadConfig,
    loadLastPlanEvaluation,
    mapJournalEntry,
    mapServerPlanEvaluation,
    newEntryId,
    saveConfig,
    saveLastPlanEvaluation,
    toJournalPayload,
    type SavedPlanRecord,
} from './journal';
import type {
    AccountSnapshot,
    BreadthSnapshot,
    FundBackground,
    DecisionConfig,
    IndexSeries,
    InferenceSignalItem,
    JournalEntry,
    KlineBar,
    PlanEvaluation,
} from './types';
import {
    accountSignature,
    buildPlanContextKey,
    clearPlanCache,
    loadPlanCache,
    localDayKey,
    savePlanCache,
    updateCachedPlanEvaluation,
} from './planCache';
import { CommandBar } from './components/CommandBar';
import { DecisionOverview } from './components/DecisionOverview';
import { MarketEnvironment } from './components/MarketEnvironment';
import { DecisionBoard, type StatusFilter } from './components/DecisionBoard';
import { GatesPanel, type GateFilter } from './components/GatesPanel';
import { JournalPanel, type JournalFilter } from './components/JournalPanel';
import RobotPanel from './components/RobotPanel';
import { AlertsModal } from './components/AlertsModal';
import { ConfigModal, RecordsModal, SubmitModal } from './components/ExecutionModals';
import { CARD, type SelectOption } from './components/ui';

const MODEL_STORAGE_KEY = 'qm:smart_decision:model';
const STRATEGY_STORAGE_KEY = 'qm:smart_decision:strategy';
const AUTO_REFRESH_MS = 5 * 60 * 1000;
const JOURNAL_POLL_MS = 8000;
const ALERTS_POLL_MS = 30000;
const CLOCK_MS = 60 * 1000;
const JOURNAL_LIMIT = 300;
const JOURNAL_PAGE_SIZE = 100;
const EMPTY_PLAN_NOTICE = '计算后无可执行的调仓';
const isNoExecutablePlanMessage = (message: string): boolean => /无可执行的?调仓/.test(message);

interface SmartDecisionPageProps {
    currentMarket: string;
    userId: string;
    isActive: boolean;
}

interface BindingState {
    model_id: string;
    strategy_id: string;
    run_id: string;
}

function extractError(error: unknown, fallback: string): string {
    if (typeof error === 'object' && error !== null) {
        const anyErr = error as any;
        const detail = anyErr?.response?.data?.detail;
        if (typeof detail === 'string' && detail.trim()) return detail;
        const msg = anyErr?.response?.data?.message || anyErr?.response?.data?.error?.message;
        if (typeof msg === 'string' && msg.trim()) return msg;
        if (typeof anyErr?.message === 'string' && anyErr.message.trim()) return anyErr.message;
    }
    return fallback;
}

function mergeServerConfig(source?: Partial<DecisionConfig> | null): DecisionConfig {
    return {
        ...DEFAULT_CONFIG,
        ...(source || {}),
        exposure: {
            ...DEFAULT_CONFIG.exposure,
            ...((source && source.exposure) || {}),
        },
    };
}

const SmartDecisionPage: React.FC<SmartDecisionPageProps> = ({ currentMarket, userId, isActive }) => {
    const market = currentMarket || 'CN';

    const [models, setModels] = useState<Array<{ model_id: string; display_name?: string; model_name?: string; algorithm?: string }>>([]);
    const [strategies, setStrategies] = useState<StrategyFile[]>([]);
    const [runs, setRuns] = useState<InferenceRunRecord[]>([]);
    const [selectedModelId, setSelectedModelId] = useState('');
    const [selectedRunId, setSelectedRunId] = useState('');
    const [selectedStrategyId, setSelectedStrategyId] = useState('');

    const [config, setConfig] = useState<DecisionConfig>(() => loadConfig());
    const [journal, setJournal] = useState<JournalEntry[]>([]);
    const [journalLoaded, setJournalLoaded] = useState(false);
    const [journalLoading, setJournalLoading] = useState(false);
    const [journalLoadingMore, setJournalLoadingMore] = useState(false);
    const [journalTotal, setJournalTotal] = useState(0);
    const [journalHasMore, setJournalHasMore] = useState(false);
    const [journalStart, setJournalStart] = useState('');
    const [journalEnd, setJournalEnd] = useState('');
    const [journalExporting, setJournalExporting] = useState(false);
    const [now, setNow] = useState<Date>(() => new Date());

    const [status, setStatus] = useState<SmartDecisionStatus | null>(null);
    const [alerts, setAlerts] = useState<SmartDecisionAlert[]>([]);
    const [unreadAlerts, setUnreadAlerts] = useState(0);
    const [alertsOpen, setAlertsOpen] = useState(false);
    const [alertsLoading, setAlertsLoading] = useState(false);
    const [markingAlerts, setMarkingAlerts] = useState(false);
    const [sseConnected, setSseConnected] = useState(false);

    const [indexSeries, setIndexSeries] = useState<IndexSeries | null>(null);
    const [breadth, setBreadth] = useState<BreadthSnapshot | null>(null);
    const [fundBackground, setFundBackground] = useState<FundBackground | null>(null);
    const [snapshotTotals, setSnapshotTotals] = useState<number[]>([]);
    const [marketLoading, setMarketLoading] = useState(false);
    const [marketError, setMarketError] = useState<string | null>(null);

    const [preview, setPreview] = useState<ManualExecutionPreview | null>(null);
    const [account, setAccount] = useState<AccountSnapshot | null>(null);
    const [signalLookup, setSignalLookup] = useState<Map<string, InferenceSignalItem>>(new Map());
    const [klines, setKlines] = useState<Record<string, KlineBar[]>>({});
    // 从本机预案缓存恢复的评估快照：行情/上下文加载完成前先直接展示，避免每次进入都空转等待
    const [restoredEvaluation, setRestoredEvaluation] = useState<PlanEvaluation | null>(null);
    const hydratedCacheKeyRef = useRef('');
    const savedEvalSigRef = useRef('');
    const [planReady, setPlanReady] = useState(false);
    const [loadingContext, setLoadingContext] = useState(false);
    const [loadingRuns, setLoadingRuns] = useState(false);
    const [loadingPreview, setLoadingPreview] = useState(false);
    const [previewError, setPreviewError] = useState<string | null>(null);
    const [emptyPlanNotice, setEmptyPlanNotice] = useState<string | null>(null);
    const [lastPlanAt, setLastPlanAt] = useState<Date | null>(null);
    const [lastPlan, setLastPlan] = useState<SavedPlanRecord | null>(() => loadLastPlanEvaluation(userId, market));
    const [selectedKey, setSelectedKey] = useState<string | null>(null);
    const [refreshTick, setRefreshTick] = useState(0);
    const [planTick, setPlanTick] = useState(0);
    const [accountTick, setAccountTick] = useState(0);
    const [tab, setTab] = useState<'orders' | 'gates' | 'market' | 'journal' | 'robot'>('orders');
    const [robot, setRobot] = useState<SmartDecisionRobotOverview | null>(null);
    const [robotLoading, setRobotLoading] = useState(false);
    const [robotError, setRobotError] = useState<string | null>(null);
    const [robotTick, setRobotTick] = useState(0);
    const [orderFilter, setOrderFilter] = useState<StatusFilter>('all');
    const [gateFilter, setGateFilter] = useState<GateFilter>('all');
    const [journalFilter, setJournalFilter] = useState<JournalFilter>('all');

    const [submitOpen, setSubmitOpen] = useState(false);
    const [submitting, setSubmitting] = useState(false);
    const [submitError, setSubmitError] = useState<string | null>(null);
    const [recordsOpen, setRecordsOpen] = useState(false);
    const [recordsRefreshSignal, setRecordsRefreshSignal] = useState(0);
    const [configOpen, setConfigOpen] = useState(false);

    const requestSeqRef = useRef(0);
    const lastSavedPlanSigRef = useRef('');
    const accountRef = useRef<AccountSnapshot | null>(null);
    const loadingPreviewRef = useRef(false);
    loadingPreviewRef.current = loadingPreview;
    accountRef.current = account;
    const runsRef = useRef<InferenceRunRecord[]>([]);
    const journalRef = useRef<JournalEntry[]>([]);
    const journalReqSeqRef = useRef(0);
    const pendingJournalIdsRef = useRef<Set<string>>(new Set());
    const decisionSeenRef = useRef<Set<string>>(new Set());
    const submittingRef = useRef(false);
    const bindingRef = useRef<BindingState>({ model_id: '', strategy_id: '', run_id: '' });
    // 仅记录用户在本会话里手动挑选的推理批次；未手选时自动跟随模型最新已完成批次
    const manualRunRef = useRef<string>('');
    const modelIdRef = useRef(selectedModelId);
    const strategyIdRef = useRef(selectedStrategyId);
    const journalQueryRef = useRef({ filter: journalFilter, start: journalStart, end: journalEnd });
    modelIdRef.current = selectedModelId;
    strategyIdRef.current = selectedStrategyId;
    journalQueryRef.current = { filter: journalFilter, start: journalStart, end: journalEnd };
    useEffect(() => { runsRef.current = runs; }, [runs]);

    const persistBinding = (patch: Partial<BindingState>) => {
        bindingRef.current = { ...bindingRef.current, ...patch };
        void realTradingService.updateSmartDecisionConfig({ binding: patch }).catch((error) => {
            console.warn('决策上下文绑定保存失败', error);
        });
    };

    const applyServerConfig = (response: SmartDecisionConfigResponse) => {
        const next = mergeServerConfig(response?.config);
        saveConfig(next);
        setConfig(next);
        if (response?.status) setStatus(response.status);
    };

    const fetchJournalPage = async (offset: number, append: boolean): Promise<boolean> => {
        const query = journalQueryRef.current;
        const seq = ++journalReqSeqRef.current;
        try {
            const response = await realTradingService.listDecisionJournal(JOURNAL_PAGE_SIZE, {
                offset,
                filter: query.filter === 'all' ? undefined : query.filter,
                start: query.start || undefined,
                end: query.end || undefined,
            });
            if (seq !== journalReqSeqRef.current) return false;
            const items = (Array.isArray(response?.items) ? response.items : []).map(mapJournalEntry);
            items.forEach((item) => {
                if (item.kind === 'decision') decisionSeenRef.current.add(`${item.previewHash}|${item.decision}|${item.regime}`);
            });
            const total = Number(response?.total ?? items.length);
            if (append) {
                const seen = new Set(journalRef.current.map((item) => item.id));
                const merged = [...journalRef.current, ...items.filter((item) => !seen.has(item.id))].slice(0, JOURNAL_LIMIT);
                journalRef.current = merged;
                setJournal(merged);
                setJournalHasMore(!!response?.has_more && merged.length < JOURNAL_LIMIT);
            } else {
                const serverIds = new Set(items.map((item) => item.id));
                const allowPending = query.filter === 'all' && !query.start && !query.end;
                const pending = allowPending
                    ? journalRef.current.filter((item) => pendingJournalIdsRef.current.has(item.id) && !serverIds.has(item.id))
                    : [];
                const merged = [...pending, ...items];
                journalRef.current = merged;
                setJournal(merged);
                setJournalHasMore(!!response?.has_more);
            }
            setJournalTotal(total);
            return true;
        } catch {
            return false;
        }
    };

    const recordJournal = async (entry: JournalEntry): Promise<void> => {
        pendingJournalIdsRef.current.add(entry.id);
        if (entry.kind === 'decision') decisionSeenRef.current.add(`${entry.previewHash}|${entry.decision}|${entry.regime}`);
        const query = journalQueryRef.current;
        if (query.filter === 'all' && !query.start && !query.end) {
            const merged = [entry, ...journalRef.current.filter((item) => item.id !== entry.id)];
            journalRef.current = merged;
            setJournal(merged);
            setJournalTotal((value) => value + 1);
        }
        try {
            await realTradingService.createDecisionJournal(toJournalPayload(entry));
        } catch (error) {
            console.warn('决策日志保存失败', error);
        } finally {
            pendingJournalIdsRef.current.delete(entry.id);
        }
    };

    const loadAlerts = async (withSpinner = false) => {
        if (withSpinner) setAlertsLoading(true);
        try {
            const response = await realTradingService.listSmartDecisionAlerts(50, false);
            setAlerts(Array.isArray(response?.items) ? response.items : []);
            setUnreadAlerts(Number(response?.unread ?? 0));
        } catch {
            // 静默失败，等待下一轮刷新
        } finally {
            if (withSpinner) setAlertsLoading(false);
        }
    };

    const refreshAux = async () => {
        try {
            const [statusResp] = await Promise.all([
                realTradingService.getSmartDecisionStatus(),
                loadAlerts(false),
            ]);
            if (statusResp) {
                setStatus(statusResp);
                setUnreadAlerts((prev) => Number(statusResp.unread_alerts ?? prev));
            }
        } catch {
            // 静默失败
        }
    };

    const handleMarkAlertsRead = async (ids?: string[]) => {
        setMarkingAlerts(true);
        try {
            const response = await realTradingService.markSmartDecisionAlertsRead(ids);
            setUnreadAlerts(Number(response?.unread ?? 0));
            setAlerts((prev) => prev.map((item) => {
                if (!ids || ids.includes(item.id)) {
                    return { ...item, read_at: item.read_at || new Date().toISOString() };
                }
                return item;
            }));
        } catch (error) {
            message.error(extractError(error, '标记已读失败'));
        } finally {
            setMarkingAlerts(false);
        }
    };

    // 决策日志：服务端筛选 / 分页
    useEffect(() => {
        if (!isActive) return;
        let cancelled = false;
        setJournalLoading(true);
        void fetchJournalPage(0, false).then((ok) => {
            if (cancelled) return;
            setJournalLoaded(true);
            if (!ok) console.warn('决策日志加载失败，将在下一轮重试');
        }).finally(() => {
            if (!cancelled) setJournalLoading(false);
        });
        return () => { cancelled = true; };
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isActive, userId, journalFilter, journalStart, journalEnd]);

    // 状态与告警：低频兜底轮询
    useEffect(() => {
        if (!isActive || !userId) return;
        void refreshAux();
        const timer = window.setInterval(() => { void refreshAux(); }, ALERTS_POLL_MS);
        return () => window.clearInterval(timer);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isActive, userId]);

    // SSE 实时推送：日志 / 任务 / 告警任一变化即刷新；断线自动回退轮询
    useEffect(() => {
        if (!isActive || !userId) return;
        let closed = false;
        let source: EventSource | null = null;
        let fallbackTimer: number | null = null;

        const fallbackRun = () => {
            void fetchJournalPage(0, false);
            void refreshAux();
            setRecordsRefreshSignal((value) => value + 1);
            setAccountTick((value) => value + 1);
        };
        const startFallback = () => {
            if (fallbackTimer !== null || closed) return;
            fallbackTimer = window.setInterval(fallbackRun, JOURNAL_POLL_MS);
        };
        const stopFallback = () => {
            if (fallbackTimer !== null) {
                window.clearInterval(fallbackTimer);
                fallbackTimer = null;
            }
        };

        const url = realTradingService.getDecisionStreamUrl();
        if (!url) {
            startFallback();
            return () => {
                closed = true;
                stopFallback();
            };
        }
        source = new EventSource(url);
        source.onopen = () => {
            if (closed) return;
            setSseConnected(true);
            stopFallback();
        };
        source.addEventListener('update', () => {
            if (closed) return;
            setSseConnected(true);
            fallbackRun();
        });
        source.onerror = () => {
            if (closed) return;
            setSseConnected(false);
            startFallback();
        };
        return () => {
            closed = true;
            stopFallback();
            source?.close();
            setSseConnected(false);
        };
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isActive, userId]);

    useEffect(() => {
        const timer = window.setInterval(() => setNow(new Date()), CLOCK_MS);
        return () => window.clearInterval(timer);
    }, []);

    useEffect(() => {
        if (!isActive) return;
        const timer = window.setInterval(() => setRefreshTick((value) => value + 1), AUTO_REFRESH_MS);
        return () => window.clearInterval(timer);
    }, [isActive]);

    // 决策配置与上下文：优先使用服务端持久化的配置与绑定
    useEffect(() => {
        if (!isActive) return;
        let cancelled = false;
        setLoadingContext(true);
        Promise.all([
            modelTrainingService.listUserModels(false, market).catch(() => ({ items: [] as any[], total: 0 })),
            modelTrainingService.getDefaultModel(market).catch(() => null),
            strategyManagementService.loadStrategies(userId).catch(() => [] as StrategyFile[]),
            realTradingService.getSmartDecisionConfig().catch(() => null),
        ]).then(([modelResp, defaultModel, strategyList, serverConfig]) => {
            if (cancelled) return;

            if (serverConfig) {
                applyServerConfig(serverConfig);
                const serverBinding = serverConfig.binding;
                if (serverBinding) {
                    bindingRef.current = {
                        model_id: String(serverBinding.model_id || ''),
                        strategy_id: String(serverBinding.strategy_id || ''),
                        run_id: String(serverBinding.run_id || ''),
                    };
                }
            }

            const items = Array.isArray(modelResp?.items) ? modelResp.items : [];
            setModels(items);
            const savedModel = localStorage.getItem(MODEL_STORAGE_KEY) || '';
            const defaultId = defaultModel?.model_id || '';
            const modelIds = items.map((item) => item.model_id);
            const chosenModel = [bindingRef.current.model_id, modelIdRef.current, savedModel, defaultId, modelIds[0]]
                .find((id) => id && modelIds.includes(id)) || '';
            setSelectedModelId(chosenModel);
            if (chosenModel && chosenModel !== bindingRef.current.model_id) {
                persistBinding({ model_id: chosenModel, run_id: '' });
            }

            const list = Array.isArray(strategyList) ? strategyList : [];
            setStrategies(list);
            const savedStrategy = localStorage.getItem(STRATEGY_STORAGE_KEY) || '';
            const preferred = list.find((item) => item.parameters?.strategy_type === 'standard_topk')?.id
                || list.find((item) => item.is_verified)?.id
                || list[0]?.id
                || '';
            const chosenStrategy = [bindingRef.current.strategy_id, strategyIdRef.current, savedStrategy, preferred]
                .find((id) => id && list.some((item) => item.id === id)) || preferred;
            setSelectedStrategyId(chosenStrategy);
            if (chosenStrategy && chosenStrategy !== bindingRef.current.strategy_id) {
                persistBinding({ strategy_id: chosenStrategy });
            }
        }).finally(() => {
            if (!cancelled) setLoadingContext(false);
        });
        return () => { cancelled = true; };
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isActive, market, userId]);

    useEffect(() => {
        if (!isActive || !selectedModelId) {
            setRuns([]);
            return;
        }
        let cancelled = false;
        setLoadingRuns(true);
        setRuns([]);
        modelTrainingService.listInferenceHistory(selectedModelId, { status: 'completed', page: 1, pageSize: 30 })
            .then((resp) => {
                if (cancelled) return;
                const items = Array.isArray(resp?.items) ? resp.items : [];
                setRuns(items);
                // 默认跟随最新预测日的已完成批次（优先有信号明细的批次），新推理完成后自动切换；
                // 只有用户本会话手动选择了历史批次时才保留手选结果。
                const ordered = [...items].sort((a, b) => {
                    const byDate = String(b.prediction_trade_date || b.target_date || b.inference_date || '')
                        .localeCompare(String(a.prediction_trade_date || a.target_date || a.inference_date || ''));
                    if (byDate !== 0) return byDate;
                    // 同一预测日多次推理时，优先取有信号明细的批次
                    const bySignals = Number(b.signals_count || 0) > 0 ? 1 : 0;
                    const aSignals = Number(a.signals_count || 0) > 0 ? 1 : 0;
                    if (bySignals !== aSignals) return bySignals - aSignals;
                    return String(b.run_id || '').localeCompare(String(a.run_id || ''));
                });
                const manualRunId = manualRunRef.current;
                const targetRun = (manualRunId && ordered.find((item) => item.run_id === manualRunId))
                    || ordered[0];
                if (targetRun?.run_id) {
                    setSelectedRunId(targetRun.run_id);
                    if (targetRun.run_id !== bindingRef.current.run_id) {
                        persistBinding({ model_id: selectedModelId, run_id: targetRun.run_id });
                    }
                } else {
                    setSelectedRunId('');
                }
            })
            .catch(() => {
                if (!cancelled) {
                    setRuns([]);
                    setSelectedRunId('');
                }
            })
            .finally(() => {
                if (!cancelled) setLoadingRuns(false);
            });
        return () => { cancelled = true; };
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [isActive, selectedModelId, refreshTick]);

    useEffect(() => {
        if (!isActive) return;
        let cancelled = false;
        setMarketLoading(true);
        setMarketError(null);
        Promise.all([
            fetchCompositeSeries(500, true, config.indexCode),
            fetchLatestBreadth(true).catch(() => null),
            fetchFundBackground().catch(() => null),
        ]).then(async ([series, breadthData, fundData]) => {
            let nextSeries = series;
            let nextBreadth = breadthData;
            // 与服务端口径保持一致：实时指数与实时宽度必须同时可用才走盘中口径，
            // 否则整体回退到日线收盘数据，避免前端与后端评估出现口径差。
            if (!(series.realtime && breadthData?.realtime)) {
                const [dailySeries, dailyBreadth] = await Promise.all([
                    fetchCompositeSeries(500, false, config.indexCode),
                    fetchLatestBreadth(false).catch(() => null),
                ]);
                nextSeries = dailySeries;
                nextBreadth = dailyBreadth;
            }
            if (cancelled) return;
            setIndexSeries(nextSeries);
            setBreadth(nextBreadth);
            setFundBackground(fundData);
        }).catch((error) => {
            if (!cancelled) setMarketError(extractError(error, '指数行情加载失败'));
        }).finally(() => {
            if (!cancelled) setMarketLoading(false);
        });
        return () => { cancelled = true; };
    }, [isActive, config.indexCode, refreshTick]);

    useEffect(() => {
        if (!isActive) return;
        let cancelled = false;
        realTradingService.getSimulationDailySnapshots(400, market)
            .then((list) => {
                if (cancelled) return;
                setSnapshotTotals((Array.isArray(list) ? list : []).map((item) => Number(item.total_asset)));
            })
            .catch(() => {
                if (!cancelled) setSnapshotTotals([]);
            });
        return () => { cancelled = true; };
    }, [isActive, market, refreshTick]);

    const regime = useMemo(
        () => (indexSeries ? computeRegime({ series: indexSeries, breadth, config, fund: fundBackground }) : null),
        [indexSeries, breadth, config, fundBackground],
    );
    const exposureTarget = regime ? regime.exposureTarget : null;

    const selectedStrategyParams = useMemo(
        () => strategies.find((item) => item.id === selectedStrategyId)?.parameters ?? null,
        [strategies, selectedStrategyId],
    );

    // 预案上下文指纹：模型 / 批次 / 策略（含参数）/ 目标仓位 / 市场任一变化即视为新上下文
    const planDayKey = localDayKey(now);
    const planContextKey = useMemo(() => buildPlanContextKey({
        market,
        modelId: selectedModelId,
        runId: selectedRunId,
        strategyId: selectedStrategyId,
        strategyParams: selectedStrategyParams,
        tradingMode: 'SIMULATION',
        targetExposure: exposureTarget ?? -1,
    }), [market, selectedModelId, selectedRunId, selectedStrategyId, selectedStrategyParams, exposureTarget]);

    // 进入页面即刻回显本机缓存的上一次预案与评估结论（不等模型/批次/策略/行情接口返回），
    // 随后再由下方预案 effect 在上下文就绪后校验指纹：一致则沿用，不一致才重新生成。
    useEffect(() => {
        if (!isActive) return;
        const cacheKey = `${userId || 'anonymous'}:${market || 'CN'}`;
        if (hydratedCacheKeyRef.current === cacheKey) return;
        hydratedCacheKeyRef.current = cacheKey;
        const cached = loadPlanCache(userId, market);
        if (!cached || cached.day !== localDayKey()) return;
        if (cached.empty) {
            setEmptyPlanNotice(cached.message || EMPTY_PLAN_NOTICE);
            setAccount(cached.account);
            setLastPlanAt(new Date(cached.savedAt));
            return;
        }
        if (!cached.preview) return;
        setPreview(cached.preview);
        setAccount(cached.account);
        setSignalLookup(buildSignalLookup(cached.signals || []));
        setKlines(cached.klines || {});
        setPlanReady(true);
        setRestoredEvaluation(cached.evaluation ?? null);
        setEmptyPlanNotice(null);
        setPreviewError(null);
        setLastPlanAt(new Date(cached.savedAt));
    }, [isActive, userId, market]);

    useEffect(() => {
        if (!isActive || !selectedModelId || !selectedRunId || !selectedStrategyId || exposureTarget === null) return;
        const reqId = ++requestSeqRef.current;
        let cancelled = false;
        const stale = () => cancelled || reqId !== requestSeqRef.current;
        setPreviewError(null);

        // 同一交易日、同一上下文且账户未变化时，直接复用上次生成的预案：
        // 进入页面 / 切回标签页 / 自动刷新都不再重复请求预案接口与拉取信号、K 线。
        const cached = loadPlanCache(userId, market);
        if (cached && cached.key === planContextKey && cached.day === planDayKey && (cached.empty || cached.preview)) {
            if (cached.empty) {
                setPreview(null);
                setAccount(cached.account);
                setSignalLookup(new Map());
                setKlines({});
                setPlanReady(false);
                setRestoredEvaluation(null);
                setEmptyPlanNotice(cached.message || EMPTY_PLAN_NOTICE);
            } else if (cached.preview) {
                setPreview(cached.preview);
                setAccount(cached.account);
                setSignalLookup(buildSignalLookup(cached.signals || []));
                setKlines(cached.klines || {});
                setPlanReady(true);
                setRestoredEvaluation(cached.evaluation ?? null);
                setEmptyPlanNotice(null);
            }
            setLastPlanAt(new Date(cached.savedAt));
            setLoadingPreview(false);
            return () => { cancelled = true; };
        }

        // 上下文与缓存不一致（首次使用 / 切换了模型批次策略 / 目标仓位或账户变化）：清掉旧展示后重新生成
        setRestoredEvaluation(null);
        setPreview(null);
        setPlanReady(false);
        setEmptyPlanNotice(null);
        setLoadingPreview(true);

        (async () => {
            let plan: ManualExecutionPreview;
            try {
                plan = await realTradingService.previewManualExecution({
                    model_id: selectedModelId,
                    run_id: selectedRunId,
                    strategy_id: selectedStrategyId,
                    trading_mode: 'SIMULATION',
                    target_exposure: exposureTarget,
                });
            } catch (error) {
                if (!stale()) {
                    const message = extractError(error, '预案生成失败，请检查模型、推理批次与策略是否可用');
                    if (isNoExecutablePlanMessage(message)) {
                        // 计算后没有可执行调仓不是故障：保留上一次决策记录，仅在判定区做注释提示
                        setEmptyPlanNotice(EMPTY_PLAN_NOTICE);
                        setLoadingPreview(false);
                        // 无可调仓结论同样缓存，避免盘中反复进入页面重复计算；记录当时账户指纹用于后续变化检测
                        void fetchSimulationAccount(market).then((snap) => {
                            if (stale()) return;
                            setAccount(snap);
                            const savedAt = Date.now();
                            setLastPlanAt(new Date(savedAt));
                            savePlanCache(userId, market, {
                                key: planContextKey,
                                day: planDayKey,
                                savedAt,
                                empty: true,
                                message: EMPTY_PLAN_NOTICE,
                                preview: null,
                                account: snap,
                                signals: [],
                                klines: {},
                            });
                        }).catch(() => {
                            // 账户快照获取失败时仍缓存结论，账户变化交由下次刷新校验
                            const savedAt = Date.now();
                            setLastPlanAt(new Date(savedAt));
                            savePlanCache(userId, market, {
                                key: planContextKey,
                                day: planDayKey,
                                savedAt,
                                empty: true,
                                message: EMPTY_PLAN_NOTICE,
                                preview: null,
                                account: null,
                                signals: [],
                                klines: {},
                            });
                        });
                    } else {
                        setPreviewError(message);
                        setLoadingPreview(false);
                    }
                }
                return;
            }
            if (stale()) return;

            let snapshot: AccountSnapshot | null = null;
            try {
                snapshot = await fetchSimulationAccount(market);
            } catch {
                snapshot = null;
            }
            if (stale()) return;

            const runMeta = runsRef.current.find((item) => item.run_id === selectedRunId);
            const dataDate = runMeta?.data_trade_date || runMeta?.inference_date || '';
            const orderSymbols = Array.from(new Set([
                ...(plan.buy_orders || []),
                ...(plan.sell_orders || []),
                ...(plan.skipped_items || []),
            ].map((order) => String(order.symbol || '')).filter(Boolean)));

            const signalPromise = dataDate
                ? fetchInferenceSignals({ modelId: selectedModelId, runId: selectedRunId, date: dataDate, pageSize: 300 })
                    .catch(() => ({ items: [] as InferenceSignalItem[], total: 0 }))
                : Promise.resolve({ items: [] as InferenceSignalItem[], total: 0 });
            const klinePromise = Promise.all(orderSymbols.map((symbol) => fetchStockKline(symbol, 60)
                .then((bars) => ({ symbol, bars }))
                .catch(() => ({ symbol, bars: [] as KlineBar[] }))));

            const [signalResult, klineResult] = await Promise.all([signalPromise, klinePromise]);
            if (stale()) return;
            const klineMap: Record<string, KlineBar[]> = {};
            klineResult.forEach(({ symbol, bars }) => { if (bars.length > 0) klineMap[symbol] = bars; });
            // 新预案与依赖数据一次性提交，避免新预案配旧行情/旧信号的中间态闪烁
            setPreview(plan);
            setAccount(snapshot);
            setSignalLookup(buildSignalLookup(signalResult.items));
            setKlines(klineMap);
            setPlanReady(true);
            setRestoredEvaluation(null);
            setEmptyPlanNotice(null);
            const savedAt = Date.now();
            setLastPlanAt(new Date(savedAt));
            setLoadingPreview(false);
            savePlanCache(userId, market, {
                key: planContextKey,
                day: planDayKey,
                savedAt,
                preview: plan,
                account: snapshot,
                signals: signalResult.items,
                klines: klineMap,
            });
        })();

        return () => { cancelled = true; };
    }, [isActive, selectedModelId, selectedRunId, selectedStrategyId, market, exposureTarget, planTick, planContextKey, planDayKey, userId]);

    // 账户快照漂移检测：只有账户实际变化（成交 / 出入金）才失效缓存并重新生成预案
    useEffect(() => {
        if (!isActive || loadingPreviewRef.current) return;
        if (!planReady && !emptyPlanNotice) return;
        let cancelled = false;
        fetchSimulationAccount(market).then((snap) => {
            if (cancelled || !snap) return;
            const prev = accountRef.current;
            if (prev && accountSignature(prev) !== accountSignature(snap)) {
                clearPlanCache(userId, market);
                setAccount(snap);
                setPlanTick((value) => value + 1);
            } else if (!prev) {
                setAccount(snap);
            }
        }).catch(() => {
            // 账户查询失败时保持现有预案，等待下一次刷新
        });
        return () => { cancelled = true; };
    }, [isActive, market, userId, planReady, emptyPlanNotice, refreshTick, accountTick]);

    const drawdownPct = useMemo(
        () => drawdownFromSeries(snapshotTotals, account?.totalAsset ?? preview?.account_snapshot?.total_asset ?? null),
        [snapshotTotals, account, preview],
    );

    const evaluation: PlanEvaluation | null = useMemo(() => {
        if (!preview || !planReady || !regime) return null;
        return evaluatePlan({ preview, account, klines, signals: signalLookup, regime, config, drawdownPct, now });
    }, [preview, planReady, account, klines, signalLookup, regime, config, drawdownPct, now]);
    // 计算后无可执行调仓时，判定/仓位/委托继续展示上一次决策记录，直到新预案出现
    const resolvedEvaluation = evaluation ?? restoredEvaluation;
    const shownEvaluation = emptyPlanNotice ? (lastPlan?.evaluation ?? resolvedEvaluation) : resolvedEvaluation;

    useEffect(() => {
        lastSavedPlanSigRef.current = '';
        setLastPlan(loadLastPlanEvaluation(userId, market));
    }, [userId, market]);

    useEffect(() => {
        if (!evaluation || !planReady) return;
        const sig = [
            evaluation.previewHash,
            evaluation.decision,
            evaluation.exposure.post.toFixed(4),
            evaluation.totals.buyCount,
            evaluation.totals.sellCount,
            evaluation.totals.skippedCount,
            evaluation.totals.buyAmount.toFixed(2),
            evaluation.totals.sellAmount.toFixed(2),
            evaluation.checks.map((check) => `${check.id}:${check.status}`).join(','),
        ].join('|');
        if (lastSavedPlanSigRef.current === sig) return;
        lastSavedPlanSigRef.current = sig;
        const savedAt = new Date().toISOString();
        setLastPlan({ evaluation, savedAt });
        saveLastPlanEvaluation(userId, market, evaluation, savedAt);
    }, [evaluation, planReady, userId, market]);

    // 评估结论随行情/回撤变化重算后回写进本机预案缓存，下次进入可直接首屏回显
    useEffect(() => {
        if (!evaluation || !planReady || emptyPlanNotice) return;
        const sig = [
            evaluation.previewHash,
            evaluation.decision,
            evaluation.exposure.post.toFixed(4),
            evaluation.totals.buyCount,
            evaluation.totals.sellCount,
            evaluation.checks.map((check) => `${check.id}:${check.status}`).join(','),
        ].join('|');
        if (savedEvalSigRef.current === sig) return;
        savedEvalSigRef.current = sig;
        updateCachedPlanEvaluation(userId, market, planContextKey, planDayKey, evaluation);
    }, [evaluation, planReady, emptyPlanNotice, userId, market, planContextKey, planDayKey]);

    useEffect(() => {
        if (emptyPlanNotice) setSubmitOpen(false);
    }, [emptyPlanNotice]);

    // 当前计算无可执行调仓时，以服务端最近一次成功决策快照为准回显（服务端可被更正，时间相同也覆盖本地缓存）
    useEffect(() => {
        if (!emptyPlanNotice) return;
        let cancelled = false;
        (async () => {
            try {
                const remote = await realTradingService.getSmartDecisionLastPlan();
                if (cancelled) return;
                const mapped = mapServerPlanEvaluation(remote?.evaluation);
                if (!mapped) return;
                const savedAt = remote?.saved_at || new Date().toISOString();
                setLastPlan((prev) => {
                    const prevTime = prev?.savedAt ? new Date(prev.savedAt).getTime() : 0;
                    const nextTime = new Date(savedAt).getTime();
                    if (prev && prevTime > nextTime) return prev;
                    saveLastPlanEvaluation(userId, market, mapped, savedAt);
                    return { evaluation: mapped, savedAt };
                });
            } catch {
                // 服务端暂无快照时保持当前展示
            }
        })();
        return () => { cancelled = true; };
    }, [emptyPlanNotice, userId, market]);

    useEffect(() => {
        if (!evaluation || !regime || !journalLoaded) return;
        const seenKey = `${evaluation.previewHash}|${evaluation.decision}|${regime.regime}`;
        if (decisionSeenRef.current.has(seenKey)) return;
        void recordJournal({
            id: newEntryId(),
            at: new Date().toISOString(),
            kind: 'decision',
            decision: evaluation.decision,
            regime: regime.regime,
            predictionDate: evaluation.predictionDate,
            previewHash: evaluation.previewHash,
            strategyName: evaluation.strategyName,
            buyCount: evaluation.totals.buyCount,
            sellCount: evaluation.totals.sellCount,
            skippedCount: evaluation.totals.skippedCount,
            buyAmount: evaluation.totals.buyAmount,
            sellAmount: evaluation.totals.sellAmount,
            note: evaluation.headline,
        });
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [evaluation?.previewHash, evaluation?.decision, regime?.regime, journalLoaded]);

    // 手动重新评估：清空本机预案缓存并强制重新生成（同时刷新行情）
    const regeneratePlan = () => {
        clearPlanCache(userId, market);
        setRefreshTick((value) => value + 1);
        setPlanTick((value) => value + 1);
    };

    const submitPlan = async (
        plan: PlanEvaluation,
        kind: 'auto_execute' | 'manual_execute',
        note: string,
    ): Promise<boolean> => {
        if (!regime) return false;
        submittingRef.current = true;
        setSubmitting(true);
        setSubmitError(null);
        const base = {
            id: newEntryId(),
            at: new Date().toISOString(),
            kind,
            decision: plan.decision,
            regime: regime.regime,
            predictionDate: plan.predictionDate,
            previewHash: plan.previewHash,
            strategyName: plan.strategyName,
            buyCount: plan.totals.buyCount,
            sellCount: plan.totals.sellCount,
            skippedCount: plan.totals.skippedCount,
            buyAmount: plan.totals.buyAmount,
            sellAmount: plan.totals.sellAmount,
            note,
        };
        try {
            // 后端按 strategy_context（含 note）重算预览哈希，传入不同 note 会触发 409。
            // 因此备注只记入决策日志，提交载荷不附带 note。
            const response = await realTradingService.createManualExecution({
                model_id: plan.modelId,
                run_id: plan.runId,
                strategy_id: plan.strategyId,
                trading_mode: 'SIMULATION',
                preview_hash: plan.previewHash,
                ...(plan.exposure.appliedTarget !== null ? { target_exposure: plan.exposure.appliedTarget } : {}),
                idempotency_key: `manual:${plan.previewHash}`,
            });
            const taskId = response.task_id || response.status || 'submitted';
            void recordJournal({ ...base, taskId });
            setRecordsRefreshSignal((value) => value + 1);
            setAccountTick((value) => value + 1);
            setSubmitOpen(false);
            if (response.deduped) {
                message.info(`该预案已提交过，已复用任务 ${taskId}`);
            } else {
                message.success(`模拟执行任务已创建（${taskId}）`);
            }
            return true;
        } catch (error) {
            const text = extractError(error, '提交模拟执行失败，请稍后重试');
            void recordJournal({ ...base, error: text });
            setSubmitError(text);
            return false;
        } finally {
            submittingRef.current = false;
            setSubmitting(false);
        }
    };

    const persistConfig = async (next: DecisionConfig): Promise<boolean> => {
        saveConfig(next);
        setConfig(next);
        try {
            const response = await realTradingService.updateSmartDecisionConfig({
                config: next as unknown as Record<string, unknown>,
            });
            if (response) applyServerConfig(response);
            return true;
        } catch (error) {
            message.warning(`配置已保存在本地，但同步服务端失败：${extractError(error, '请稍后重试')}`);
            return false;
        }
    };

    const toggleAuto = () => {
        if (config.autoEnabled) {
            void persistConfig({ ...config, autoEnabled: false }).then((ok) => {
                if (ok) message.success('自动执行已关闭，后台调度不再自动提交');
            });
            return;
        }
        Modal.confirm({
            title: '开启自动执行（模拟盘）',
            content: '开启后由服务端后台常驻调度定时评估（约每 30 秒）：当决策结论为“自动执行”且处于交易时段（周一至周五 09:15–15:00，不含法定节假日判断）时自动提交到模拟盘。只连接模拟盘，不触及实盘；无需保持本页面打开；同一份预案不会重复提交；暂缓/人工复核结论只记录日志与告警，不会自动提交。',
            okText: '开启',
            cancelText: '取消',
            onOk: async () => {
                const ok = await persistConfig({ ...config, autoEnabled: true });
                if (ok) message.success('自动执行已开启，由服务端后台调度执行');
            },
        });
    };

    const lastAutoEntry = useMemo(
        () => journal.find((entry) => entry.kind === 'auto_execute' && !!entry.taskId),
        [journal],
    );
    const autoLine = (() => {
        if (!config.autoEnabled) return '自动执行已关闭，本页决策仅供参考';
        const windowText = status
            ? (status.window_open ? '执行窗口开放中' : '当前不在执行窗口（周一至周五 09:15–15:00）')
            : (executionWindowOpen(now) ? '执行窗口开放中' : '当前不在执行窗口（周一至周五 09:15–15:00）');
        const summary = status?.last_run_summary || null;
        const actionMap: Record<string, string> = {
            submitted: '已自动提交',
            blocked: '判定暂缓',
            review: '需人工复核',
            outside_window: '不在执行窗口',
            already_submitted: '该预案已提交过',
            no_trades: '本期无委托',
            submit_failed: '自动提交失败',
            error: '后台评估异常',
        };
        const actionLabel = summary ? (actionMap[String(summary.action || '')] || '') : '';
        const actionText = actionLabel
            ? `，最近评估：${actionLabel}${summary?.task_id ? `（${summary.task_id}）` : ''}${summary?.error ? `：${String(summary.error).slice(0, 60)}` : ''}`
            : '';
        const lastRunAt = status?.last_run_at || lastAutoEntry?.at || '';
        const lastText = lastRunAt ? `，上次评估 ${new Date(lastRunAt).toLocaleString('zh-CN', { hour12: false })}` : '';
        const channel = sseConnected ? '实时推送' : '轮询';
        return `自动执行已开启（服务端后台调度 · ${channel}） · ${windowText}${lastText}${actionText}`;
    })();

    // 对齐投研平台下拉风格：模型用简称、批次用「日期 批次」、策略只用名称
    const modelOptions: SelectOption[] = useMemo(() => models.map((model) => {
        const meta = (model as any).metadata_json || {};
        const raw = String(meta.hub_name || model.display_name || (model.model_name && model.model_name !== model.model_id ? model.model_name : '') || model.model_id);
        let short = raw
            .replace(/^[^-\s]+\s*-\s*/, '')
            .replace(/_CN$/i, '')
            .replace(/目标优化|优化模式|特征/g, '')
            .replace(/\s+/g, ' ')
            .trim();
        const frameworks = [meta.framework, meta.model_type, model.algorithm]
            .map((v: unknown) => String(v || '').trim())
            .filter(Boolean);
        frameworks.forEach((fw: string) => {
            short = short.replace(new RegExp(`(^|\\s)${fw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?=\\s|$)`, 'gi'), ' ');
        });
        short = short.replace(/^[\s·]+|[\s·]+$/g, '').replace(/\s+/g, ' ');
        return { value: model.model_id, label: short || raw, title: raw };
    }), [models]);

    const runDateCounts = useMemo(() => {
        const counts: Record<string, number> = {};
        runs.forEach((run) => {
            const date = String(run.prediction_trade_date || run.target_date || run.inference_date || '--');
            counts[date] = (counts[date] || 0) + 1;
        });
        return counts;
    }, [runs]);

    const runOptions: SelectOption[] = useMemo(() => runs.map((run) => {
        const date = String(run.prediction_trade_date || run.target_date || run.inference_date || '--');
        const suffix = runDateCounts[date] > 1 ? ` · ${run.run_id.slice(-4)}` : '';
        return {
            value: run.run_id,
            label: `${date} 批次${suffix}`,
            title: `${run.run_id} · ${run.signals_count ?? 0} 只`,
        };
    }), [runs, runDateCounts]);

    const strategyOptions: SelectOption[] = useMemo(() => strategies.map((strategy) => {
        const params = strategy.parameters || {};
        const detail = [params.topk !== undefined ? `TopK ${params.topk}` : '', params.n_drop !== undefined ? `剔除 ${params.n_drop}` : ''].filter(Boolean).join(' / ');
        return { value: strategy.id, label: strategy.name, title: detail ? `${strategy.name}（${detail}）` : strategy.name };
    }), [strategies]);

    const loading = loadingPreview || marketLoading || loadingRuns;
    // 已可直接展示评估结论（首屏缓存回显 / 新预案）时，后台的行情与上下文刷新不再表现为整页等待
    const blockingLoading = loading && !shownEvaluation;
    const previewHash = shownEvaluation?.previewHash;

    useEffect(() => {
        setOrderFilter('all');
    }, [previewHash]);

    const handleLoadMoreJournal = async () => {
        if (journalLoadingMore || !journalHasMore) return;
        setJournalLoadingMore(true);
        try {
            await fetchJournalPage(journalRef.current.length, true);
        } finally {
            setJournalLoadingMore(false);
        }
    };

    const handleExportJournal = async () => {
        setJournalExporting(true);
        try {
            const filename = await realTradingService.downloadDecisionJournal({
                filter: journalFilter === 'all' ? undefined : journalFilter,
                start: journalStart || undefined,
                end: journalEnd || undefined,
            });
            message.success(`已导出 ${filename}`);
        } catch (error) {
            message.error(extractError(error, '决策日志导出失败'));
        } finally {
            setJournalExporting(false);
        }
    };

    useEffect(() => {
        if (!isActive || tab !== 'robot') return;
        let cancelled = false;
        setRobotLoading(true);
        realTradingService
            .getSmartDecisionRobot()
            .then((res) => {
                if (cancelled) return;
                setRobot(res);
                setRobotError(null);
            })
            .catch((error) => {
                if (cancelled) return;
                setRobotError(extractError(error, '读取机器人状态失败'));
            })
            .finally(() => {
                if (!cancelled) setRobotLoading(false);
            });
        return () => { cancelled = true; };
    }, [isActive, tab, robotTick, refreshTick]);

    useEffect(() => {
        if (!isActive || tab !== 'robot') return;
        const timer = window.setInterval(() => setRobotTick((value) => value + 1), 15000);
        return () => window.clearInterval(timer);
    }, [isActive, tab]);

    const openAlerts = () => {
        setAlertsOpen(true);
        void loadAlerts(true);
    };

    const tabs = [
        { key: 'orders' as const, label: '策略候选', icon: ClipboardList },
        { key: 'gates' as const, label: '计划闸门', icon: ShieldCheck },
        { key: 'market' as const, label: '市场环境', icon: LineChart },
        { key: 'journal' as const, label: '决策日志', icon: ScrollText },
        { key: 'robot' as const, label: '机器人', icon: Bot },
    ];

    const orderFilters: Array<{ key: StatusFilter; label: string }> = [
        { key: 'all', label: '全部' },
        { key: 'block', label: '拦截' },
        { key: 'warn', label: '提醒' },
        { key: 'pass', label: '通过' },
    ];
    const gateChecks = shownEvaluation?.checks || [];
    const tabFilter: {
        items: Array<{ key: string; label: string }>;
        value: string;
        onChange: (value: string) => void;
        ariaLabel: string;
        title: string;
    } | null = tab === 'orders' && shownEvaluation
        ? {
            items: orderFilters,
            value: orderFilter,
            onChange: (value) => setOrderFilter(value as StatusFilter),
            ariaLabel: '委托状态筛选',
            title: '按风控状态筛选委托',
        }
        : tab === 'gates' && shownEvaluation
            ? {
                items: [
                    { key: 'all', label: '全部' },
                    { key: 'block', label: '拦截' },
                    { key: 'warn', label: '提醒' },
                    { key: 'pass', label: '通过' },
                ],
                value: gateFilter,
                onChange: (value) => setGateFilter(value as GateFilter),
                ariaLabel: '闸门状态筛选',
                title: '按闸门状态筛选',
            }
            : tab === 'journal'
                ? {
                    items: [
                        { key: 'all', label: '全部' },
                        { key: 'auto', label: '自动' },
                        { key: 'manual', label: '手动' },
                        { key: 'hold', label: '暂缓' },
                    ],
                    value: journalFilter,
                    onChange: (value) => setJournalFilter(value as JournalFilter),
                    ariaLabel: '日志类型筛选',
                    title: '按日志类型筛选',
                }
                : null;

    return (
        <div className="flex h-full min-h-0 flex-col gap-2 p-3">
            <CommandBar
                regime={regime}
                evaluation={shownEvaluation}
                loading={blockingLoading}
                onOpenConfig={() => setConfigOpen(true)}
                submitBlockedReason={emptyPlanNotice ? '当前计算后无可执行的调仓，展示已执行决策，暂不可提交' : null}
                onOpenAlerts={openAlerts}
                unreadAlerts={unreadAlerts}
                onSubmit={() => { setSubmitError(null); setSubmitOpen(true); }}
                submitting={submitting}
            />

            {marketError && (
                <div className="flex shrink-0 items-center justify-between gap-3 rounded-xl border border-red-200 bg-red-50 px-4 py-2.5 text-xs font-bold text-red-700">
                    <div className="flex min-w-0 items-center gap-2">
                        <AlertTriangle size={14} className="shrink-0" />
                        <span className="truncate" title={marketError}>行情数据异常：{marketError}</span>
                    </div>
                    <button type="button" onClick={() => setRefreshTick((value) => value + 1)} className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg border border-red-200 bg-white px-2.5 text-xs font-bold text-red-700 hover:bg-red-100">
                        <RefreshCw size={12} />重试
                    </button>
                </div>
            )}

            {previewError && (
                <div className="flex shrink-0 items-center justify-between gap-3 rounded-xl border border-red-200 bg-red-50 px-4 py-2.5 text-xs font-bold text-red-700">
                    <div className="flex min-w-0 items-center gap-2">
                        <AlertTriangle size={14} className="shrink-0" />
                        <span className="truncate" title={previewError}>无法生成预案：{previewError}</span>
                    </div>
                    <button type="button" onClick={() => setRefreshTick((value) => value + 1)} className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg border border-red-200 bg-white px-2.5 text-xs font-bold text-red-700 hover:bg-red-100">
                        <RefreshCw size={12} />重试
                    </button>
                </div>
            )}

            <div className="flex min-h-0 flex-1 gap-3 overflow-hidden">
                <DecisionOverview
                    regime={regime}
                    evaluation={shownEvaluation}
                    loading={blockingLoading}
                    planNotice={emptyPlanNotice}
                    planNoticeAt={lastPlan?.savedAt || null}
                    autoEnabled={config.autoEnabled}
                    autoLine={autoLine}
                    onToggleAuto={toggleAuto}
                    onRefresh={regeneratePlan}
                    onOpenRecords={() => setRecordsOpen(true)}
                    onOpenGates={() => setTab('gates')}
                />

                <section className={`flex min-w-0 flex-1 flex-col overflow-hidden ${CARD}`}>
                    {/* 页签条：位于内容卡片内部顶部 */}
                    <div className="flex shrink-0 items-center justify-between gap-4 px-4 pt-4 pb-0">
                        <div className="inline-flex shrink-0 items-center gap-0.5 rounded-full border border-slate-200 bg-slate-100 p-1">
                            {tabs.map((item) => {
                                const active = tab === item.key;
                                const Icon = item.icon;
                                return (
                                    <button
                                        key={item.key}
                                        type="button"
                                        onClick={() => setTab(item.key)}
                                        className={`inline-flex h-7 items-center gap-1.5 rounded-full px-3 text-xs transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-100 ${
                                            active
                                                ? 'bg-white font-bold text-indigo-600 shadow-sm'
                                                : 'font-medium text-slate-500 hover:text-slate-800'
                                        }`}
                                    >
                                        <Icon size={13} className={active ? 'text-indigo-500' : 'text-slate-400'} />
                                        {item.label}
                                    </button>
                                );
                            })}
                        </div>
                        <div className="flex min-w-0 items-center gap-1">
                            {tabFilter && (
                                <>
                                    <div className="hidden items-center gap-0.5 rounded-full border border-slate-200 bg-slate-100 p-1 min-[1400px]:inline-flex">
                                        {tabFilter.items.map((item) => {
                                            const active = tabFilter.value === item.key;
                                            return (
                                                <button
                                                    key={item.key}
                                                    type="button"
                                                    onClick={() => tabFilter.onChange(item.key)}
                                                    className={`inline-flex h-7 items-center gap-1.5 whitespace-nowrap rounded-full px-3 text-xs transition-all focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-100 ${
                                                        active
                                                            ? 'bg-white font-bold text-indigo-600 shadow-sm'
                                                            : 'font-medium text-slate-500 hover:text-slate-800'
                                                    }`}
                                                >
                                                    {item.label}
                                                </button>
                                            );
                                        })}
                                    </div>
                                    <Select
                                        value={tabFilter.value}
                                        onChange={tabFilter.onChange}
                                        options={tabFilter.items.map((item) => ({ value: item.key, label: item.label }))}
                                        aria-label={tabFilter.ariaLabel}
                                        title={tabFilter.title}
                                        className="sd-config-select sd-order-select min-[1400px]:hidden"
                                        classNames={{ popup: { root: 'sd-config-select-popup' } }}
                                    />
                                </>
                            )}
                            {tab === 'market' && regime && (
                                <span className="hidden truncate font-mono sd-mono text-[11px] text-slate-400 min-[1400px]:inline">{regime.indexName || regime.indexCode}{regime.realtime ? ` · 实时 ${regime.quoteTime?.slice(11, 19) || ''}` : ''}</span>
                            )}
                        </div>
                    </div>

                    <div className={`flex min-h-0 flex-1 flex-col overflow-hidden ${tab === 'market' ? 'bg-white p-4' : ''}`}>
                        {tab === 'orders' && (
                            <DecisionBoard
                                evaluation={shownEvaluation}
                                loading={loadingPreview}
                                planNotice={emptyPlanNotice}
                                selectedKey={selectedKey}
                                onSelect={setSelectedKey}
                                filter={orderFilter}
                            />
                        )}
                        {tab === 'gates' && (
                            <GatesPanel checks={shownEvaluation?.checks || []} loading={loadingPreview} filter={gateFilter} />
                        )}
                        {tab === 'market' && (
                            <MarketEnvironment
                                regime={regime}
                                breadth={breadth}
                                fundBackground={fundBackground}
                                loading={marketLoading}
                                error={!regime && marketError ? marketError : null}
                            />
                        )}
                        {tab === 'journal' && (
                            <JournalPanel
                                entries={journal}
                                filter={journalFilter}
                                loading={journalLoading}
                                total={journalTotal}
                                hasMore={journalHasMore}
                                loadingMore={journalLoadingMore}
                                start={journalStart}
                                end={journalEnd}
                                exporting={journalExporting}
                                onStartChange={setJournalStart}
                                onEndChange={setJournalEnd}
                                onLoadMore={() => { void handleLoadMoreJournal(); }}
                                onExport={() => { void handleExportJournal(); }}
                            />
                        )}
                        {tab === 'robot' && (
                            <RobotPanel
                                data={robot}
                                loading={robotLoading}
                                error={robotError}
                                onRefresh={() => setRobotTick((value) => value + 1)}
                            />
                        )}
                    </div>
                </section>
            </div>

            <SubmitModal
                open={submitOpen}
                evaluation={shownEvaluation}
                submitting={submitting}
                submitError={submitError}
                onClose={() => { if (!submitting) setSubmitOpen(false); }}
                onSubmit={(note) => {
                    if (!emptyPlanNotice && shownEvaluation) void submitPlan(shownEvaluation, 'manual_execute', note);
                }}
            />

            <ConfigModal
                open={configOpen}
                config={config}
                modelOptions={modelOptions}
                runOptions={runOptions}
                strategyOptions={strategyOptions}
                modelId={selectedModelId}
                runId={selectedRunId}
                strategyId={selectedStrategyId}
                loadingContext={loadingContext || loading}
                lastPlanAt={lastPlanAt}
                onModelChange={(value) => {
                    localStorage.setItem(MODEL_STORAGE_KEY, value);
                    manualRunRef.current = '';
                    setSelectedModelId(value);
                    persistBinding({ model_id: value, run_id: '' });
                }}
                onRunChange={(value) => {
                    manualRunRef.current = value;
                    setSelectedRunId(value);
                    persistBinding({ run_id: value });
                }}
                onStrategyChange={(value) => {
                    localStorage.setItem(STRATEGY_STORAGE_KEY, value);
                    setSelectedStrategyId(value);
                    persistBinding({ strategy_id: value });
                }}
                onClose={() => setConfigOpen(false)}
                onSave={(next) => {
                    void persistConfig(next);
                    setConfigOpen(false);
                }}
            />

            <RecordsModal
                open={recordsOpen}
                onClose={() => setRecordsOpen(false)}
                refreshSignal={recordsRefreshSignal}
            />

            <AlertsModal
                open={alertsOpen}
                alerts={alerts}
                unread={unreadAlerts}
                loading={alertsLoading}
                marking={markingAlerts}
                onClose={() => setAlertsOpen(false)}
                onRefresh={() => { void loadAlerts(true); }}
                onMarkRead={(ids) => { void handleMarkAlertsRead(ids); }}
            />
        </div>
    );
};

export default SmartDecisionPage;
