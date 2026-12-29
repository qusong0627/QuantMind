import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import {
  Search, Play, Calendar, Sparkles, RefreshCw, Layers, Database, Sliders, Clock,
  Cpu, TrendingUp, BarChart3, History, Shield, CheckCircle2, AlertCircle, Info, Star,
  LayoutGrid, ArrowRight, Activity
} from 'lucide-react';
import {
  Button, Input, Select, DatePicker, message, Spin, Tooltip, Tag, Tabs, Badge, Card, Table, Typography, Empty
} from 'antd';
import dayjs, { Dayjs } from 'dayjs';
import { clsx } from 'clsx';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  inferenceCenterService,
  SingleStockPredictionResponse,
  AvailableModelOption,
  KlineItem,
} from '../services/inferenceCenterService';
import {
  modelTrainingService,
  UserModelRecord,
  SystemModelRecord,
  InferenceRunRecord,
  InferencePrecheckResult,
  LatestInferenceRunInfo,
} from '../services/modelTrainingService';
import {
  calcTimeSplitStats,
  extractModelType,
  formatTrendLabel,
  getMeta,
  getMetrics,
  isSystemModel,
  modelDisplayName,
  systemModelToUserModel,
} from './modelRegistryUtils';
import { InferenceCenterPanel } from './modelRegistryPanels';
import { StockPoolPickerModal } from '../components/backtest/StockPoolPickerModal';
import type { StockPoolOption } from '../services/stockPoolOptionService';
import { StockForecastChart } from '../features/inference-center/components/StockForecastChart';
import { ModelScoreCurveGrid } from '../features/inference-center/components/ModelScoreCurveGrid';
import { InferenceHistoryPanel } from '../components/inference/InferenceHistoryPanel';
import { TradingShell, TradingMain } from '../components/layout/TradingShell';
import { useAppSelector } from '../store';
import { selectCurrentMarket } from '../store/slices/uiSlice';
import { getMarketConfig } from '../config/marketConfig';
import { normalizeSymbol, splitPrefixCode, toSuffixCode } from '../utils/portfolioUtils';
import { stockListService, Stock } from '../services/stockListService';

const { Text } = Typography;

// 个股推理同时使用的模型数量上限（与后端 consensus_model_ids[:6] 保持一致）
const MAX_CONSENSUS_MODELS = 6;

// 模型卡片类型
type ModelCardOption = AvailableModelOption & {
  category: 'tree' | 'dl' | 'ensemble';
  tag: string;
  horizonDesc: string;
  sharpe: number;
  quantileSupport: boolean;
};

export const InferenceCenterPage: React.FC = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const currentMarket = useAppSelector(selectCurrentMarket);
  const marketConfig = getMarketConfig(currentMarket);

  // 顶层 Tab：'cross-section'（市场截面推理）| 'individual'（个股推理中心）
  // 从别的页面带 state.tab 跳进来时要真正生效（原来三元两支都写 'cross-section'，该 Tab 永远进不去）
  const initialTopTab = (location.state as any)?.tab === 'individual' ? 'individual' : 'cross-section';
  const initialModelId = (location.state as any)?.modelId || '';
  const [topTab, setTopTab] = useState<'cross-section' | 'individual'>(initialTopTab);

  // ─────────────────────────────────────────────────────────────
  // 模块 1：市场截面推理 (Cross-Section Inference) 状态
  // ─────────────────────────────────────────────────────────────
  const [crossSectionMode, setCrossSectionMode] = useState<'single' | 'history'>('single');
  const [registeredModels, setRegisteredModels] = useState<UserModelRecord[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [selectedModelId, setSelectedModelId] = useState<string>(initialModelId);
  const [inferenceDate, setInferenceDate] = useState<Dayjs | null>(dayjs());
  const [inferenceTargetDate, setInferenceTargetDate] = useState<string>('');
  const [inferenceTargetLoading, setInferenceTargetLoading] = useState(false);
  const [inferenceRunning, setInferenceRunning] = useState(false);
  const [backfilling, setBackfilling] = useState(false);
  const [backfillProgress, setBackfillProgress] = useState(0);
  const [coverageRefreshSeq, setCoverageRefreshSeq] = useState(0);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const [lastInferenceRun, setLastInferenceRun] = useState<InferenceRunRecord | null>(null);
  const [latestInferenceRun, setLatestInferenceRun] = useState<LatestInferenceRunInfo | null>(null);
  const [latestInferenceRunLoading, setLatestInferenceRunLoading] = useState(false);
  const [inferencePrecheck, setInferencePrecheck] = useState<InferencePrecheckResult | null>(null);
  const [inferencePrecheckLoading, setInferencePrecheckLoading] = useState(false);
  const [inferenceHistory, setInferenceHistory] = useState<InferenceRunRecord[]>([]);
  const [inferenceHistoryLoading, setInferenceHistoryLoading] = useState(false);
  const [historyRunIdFilter, setHistoryRunIdFilter] = useState('');
  const [historyStatusFilter, setHistoryStatusFilter] = useState<'all' | 'running' | 'completed' | 'failed'>('all');
  const [historyDateFilter, setHistoryDateFilter] = useState<Dayjs | null>(null);
  // 单日推理股票池（P3）：null=全市场，否则 pool:<code> 引用；只裁信号，不进 pred.parquet
  const [inferPoolRef, setInferPoolRef] = useState<string | null>(null);
  const [inferPoolName, setInferPoolName] = useState<string>('');
  const [inferPoolId, setInferPoolId] = useState<string | null>(null);
  const [inferPoolPickerOpen, setInferPoolPickerOpen] = useState(false);

  // ─────────────────────────────────────────────────────────────
  // 模块 2：个股推理中心 (Individual Stock Inference) 状态
  // ─────────────────────────────────────────────────────────────
  const [symbol, setSymbol] = useState('600519.SH');
  const [inputCode, setInputCode] = useState('600519.SH');
  const [singleStockModelId, setSingleStockModelId] = useState<string>('');
  const [modelCategoryFilter, setModelCategoryFilter] = useState<'all' | 'dl' | 'tree' | 'ensemble'>('all');
  const [horizon, setHorizon] = useState<number>(5);
  const [singleStockDate, setSingleStockDate] = useState<Dayjs | null>(dayjs());
  const [consensusModelIds, setConsensusModelIds] = useState<string[]>([]);
  const [singleStockLoading, setSingleStockLoading] = useState(false);
  const [availableModels, setAvailableModels] = useState<ModelCardOption[]>([]);
  const [individualModelsLoading, setIndividualModelsLoading] = useState(false);
  const [kline, setKline] = useState<KlineItem[]>([]);
  const [prediction, setPrediction] = useState<SingleStockPredictionResponse | null>(null);
  // 目标代码联想搜索
  const [codeSuggestions, setCodeSuggestions] = useState<Stock[]>([]);
  const [showCodeSuggestions, setShowCodeSuggestions] = useState(false);

  // 挂载时预加载本地股票列表（内存搜索，零延迟）
  useEffect(() => {
    stockListService.load().catch((err) => {
      console.warn('[InferenceCenter] 股票列表加载失败，联想搜索降级为直接输入:', err);
    });
  }, []);

  // 输入防抖联想：代码或名称模糊匹配
  useEffect(() => {
    const kw = inputCode.trim();
    if (!showCodeSuggestions || kw.length < 2) {
      setCodeSuggestions([]);
      return;
    }
    const timer = setTimeout(() => {
      try {
        // 前缀式/后缀式/裸码统一走 splitPrefixCode 取裸码部分，兼容本地 code 字段
        const [, bare] = splitPrefixCode(kw);
        const digits = bare.replace(/[^\dA-Za-z]/g, '');
        const results = stockListService.isLoaded()
          ? stockListService.search(kw, 8).length
            ? stockListService.search(kw, 8)
            : (digits && digits !== kw ? stockListService.search(digits, 8) : [])
          : [];
        setCodeSuggestions(results);
      } catch {
        setCodeSuggestions([]);
      }
    }, 250);
    return () => clearTimeout(timer);
  }, [inputCode, showCodeSuggestions]);

  const handleSelectSuggestion = (stock: Stock) => {
    // 本地索引 symbol 已是后缀式(600000.SH)；market 为纯市场前缀(BJ/SH/SZ)时拼接得前缀式，
    // 统一经 normalizeSymbol 归一为后缀式。优先直接用 symbol，避免 market 口径变化导致拼接错误。
    const normalized = normalizeSymbol(stock.symbol || `${stock.market}${stock.code}`);
    setShowCodeSuggestions(false);
    setCodeSuggestions([]);
    handleCommitSingleCode(normalized);
  };

  // ─────────────────────────────────────────────────────────────
  // 截面推理：按当前市场加载注册模型（用户模型 + 系统模型）
  // ─────────────────────────────────────────────────────────────
  const loadRegisteredModels = useCallback(async () => {
    setModelsLoading(true);
    try {
      const marketUpper = currentMarket.toUpperCase();
      const [uRes, sList] = await Promise.all([
        modelTrainingService.listUserModels(false, marketUpper).catch(() => ({ items: [], total: 0 })),
        modelTrainingService.listSystemModels(marketUpper).catch(() => []),
      ]);
      const activeUser = (uRes.items || []).filter((m) => m.status !== 'archived');
      const activeSys = (sList || []).map(systemModelToUserModel);
      const combined = [...activeUser, ...activeSys];
      setRegisteredModels(combined);

      setSelectedModelId((prev) => {
        if (combined.length > 0) {
          if (!prev || !combined.some((m) => m.model_id === prev)) {
            const defaultM = combined.find((m) => m.is_default) || combined[0];
            return defaultM.model_id;
          }
          return prev;
        }
        // 当前市场没有可用模型：清空选择，避免残留其他市场的模型
        return '';
      });
    } catch (err) {
      console.error('加载注册模型失败:', err);
    } finally {
      setModelsLoading(false);
    }
  }, [currentMarket]);

  const prevMarketRef = useRef(currentMarket);
  useEffect(() => {
    if (prevMarketRef.current !== currentMarket) {
      prevMarketRef.current = currentMarket;
      setRegisteredModels([]);
      setSelectedModelId('');
    }
    void loadRegisteredModels();
  }, [currentMarket, loadRegisteredModels]);

  const selectedModel = useMemo(() => {
    return registeredModels.find((m) => m.model_id === selectedModelId) || registeredModels[0] || null;
  }, [registeredModels, selectedModelId]);

  const horizonDays = useMemo(() => {
    if (!selectedModel) return 5;
    const meta = getMeta(selectedModel);
    return Number(meta?.target_horizon_days ?? meta?.target_horizon ?? 5);
  }, [selectedModel]);

  // 截面推理：Precheck（基准日跟随后端的数据回退，避免输入框与实际数据日不一致）
  const loadPrecheck = useCallback(async (modelId: string, checkDate?: string) => {
    setInferencePrecheckLoading(true);
    try {
      const resp = await modelTrainingService.precheckInference(modelId, checkDate);
      setInferencePrecheck(resp);
      // 后端在请求日无数据时会自动回退到最新可用数据日（data_trade_date），
      // 输入框必须同步，否则“行情基准日”显示的日期与实际推理用的数据日脱节。
      // 预测目标 T+N 由 loadInferenceTargetDate 按回退后的基准日重算，这里不再复写。
      const resolvedDataDate = resp?.data_trade_date;
      if (resolvedDataDate && checkDate && resolvedDataDate !== checkDate) {
        setInferenceDate(dayjs(resolvedDataDate));
        message.info(`所选日期 ${checkDate} 无可用数据，已回退到最新数据日 ${resolvedDataDate}`);
      }
      return resp;
    } catch {
      setInferencePrecheck(null);
      return null;
    } finally {
      setInferencePrecheckLoading(false);
    }
  }, []);

  // 截面推理：目标日期
  const loadInferenceTargetDate = useCallback(async () => {
    if (!inferenceDate) {
      setInferenceTargetDate('—');
      return;
    }
    setInferenceTargetLoading(true);
    try {
      const base = inferenceDate.format('YYYY-MM-DD');
      const resolved = await modelTrainingService.resolveInferenceDateByCalendar(marketConfig.calendar, base);
      const predicted = await modelTrainingService.calcTargetDateByCalendar(marketConfig.calendar, resolved.date, horizonDays);
      setInferenceTargetDate(predicted || '—');
    } catch {
      setInferenceTargetDate('—');
    } finally {
      setInferenceTargetLoading(false);
    }
  }, [inferenceDate, horizonDays, marketConfig.calendar]);

  // 截面推理：历史与状态
  const loadInferenceHistory = useCallback(async (
    modelId: string,
    options?: { runId?: string; status?: string; inferenceDate?: string; page?: number; pageSize?: number }
  ) => {
    setInferenceHistoryLoading(true);
    try {
      const resp = await modelTrainingService.listInferenceHistory(modelId, {
        runId: options?.runId,
        status: options?.status,
        inferenceDate: options?.inferenceDate,
        page: options?.page ?? 1,
        pageSize: options?.pageSize ?? 20,
      });
      setInferenceHistory(resp.items);
      const firstCompleted = resp.items.find((r) => r.status === 'completed') ?? null;
      setLastInferenceRun((prev) => (prev === null ? firstCompleted : prev));
    } catch {
      setInferenceHistory([]);
    } finally {
      setInferenceHistoryLoading(false);
    }
  }, []);

  const loadLatestInferenceRun = useCallback(async (modelId: string) => {
    setLatestInferenceRunLoading(true);
    try {
      const latest = await modelTrainingService.getLatestInferenceRun(modelId);
      setLatestInferenceRun(latest);
    } catch {
      setLatestInferenceRun(null);
    } finally {
      setLatestInferenceRunLoading(false);
    }
  }, []);

  const refreshCrossSectionPanel = useCallback(async (modelId: string) => {
    const currentDate = inferenceDate ? inferenceDate.format('YYYY-MM-DD') : undefined;
    await Promise.all([
      loadPrecheck(modelId, currentDate),
      loadLatestInferenceRun(modelId),
    ]);
  }, [inferenceDate, loadLatestInferenceRun, loadPrecheck]);

  useEffect(() => {
    if (selectedModel && topTab === 'cross-section' && crossSectionMode === 'single') {
      void refreshCrossSectionPanel(selectedModel.model_id);
    }
  }, [selectedModel?.model_id, topTab, crossSectionMode, inferenceDate, refreshCrossSectionPanel]);

  useEffect(() => {
    if (topTab === 'cross-section') {
      void loadInferenceTargetDate();
    }
  }, [topTab, loadInferenceTargetDate]);

  useEffect(() => {
    if (selectedModel && topTab === 'cross-section' && crossSectionMode === 'single') {
      void loadInferenceHistory(selectedModel.model_id, {
        runId: historyRunIdFilter || undefined,
        status: historyStatusFilter === 'all' ? undefined : historyStatusFilter,
        inferenceDate: historyDateFilter ? historyDateFilter.format('YYYY-MM-DD') : undefined,
        page: 1,
        pageSize: 20,
      });
    }
  }, [selectedModel?.model_id, topTab, crossSectionMode, historyRunIdFilter, historyStatusFilter, historyDateFilter, loadInferenceHistory]);

  useEffect(() => {
    setLastInferenceRun(null);
    setLatestInferenceRun(null);
  }, [selectedModel?.model_id]);

  const handleRunCrossSectionInference = async () => {
    if (!selectedModel || !inferenceDate) return;
    setInferenceRunning(true);
    setLastInferenceRun(null);
    try {
      const isSystemModel = selectedModel.model_id.startsWith('sys-');
      // 默认走模型管理同款历史补全接口（自动补全全部缺失交易日至最新）；
      // 仅当系统只读模型（无法写回 pred.parquet）或显式指定自定义股票池时走单日推理接口。
      if (!isSystemModel && !inferPoolRef) {
        const storageKey = `qm:backfill:${selectedModel.model_id}`;
        const res = (await modelTrainingService.triggerInferenceBackfill(
          selectedModel.model_id,
        )) as {
          task_id?: string;
          taskId?: string;
          status?: string;
          message?: string;
          error?: string;
          appended?: number;
        };
        const taskId = res?.task_id || res?.taskId;
        if (!taskId) {
          if (res?.status === 'completed') {
            message.success(res?.message || '历史推理已是最新，无需补全');
            setCoverageRefreshSeq((s) => s + 1);
            void refreshCrossSectionPanel(selectedModel.model_id);
            void loadInferenceHistory(selectedModel.model_id);
          } else {
            message.error(res?.error || res?.message || '推理补全无法启动');
          }
          return;
        }

        localStorage.setItem(storageKey, taskId);
        setBackfilling(true);
        setBackfillProgress(0);
        const startedAt = Date.now();
        // 轮询补全任务直到终态（2 分钟后降频为 5s）
        while (mountedRef.current) {
          const interval = Date.now() - startedAt > 2 * 60 * 1000 ? 5000 : 2000;
          await new Promise((resolve) => window.setTimeout(resolve, interval));
          if (!mountedRef.current) return;
          let st: {
            status?: string;
            progress?: number;
            appended?: number;
            failed?: number;
            error?: string;
          };
          try {
            st = await modelTrainingService.getBackfillStatus(
              selectedModel.model_id,
              taskId,
            );
          } catch (pollErr: any) {
            const status = pollErr?.response?.status ?? pollErr?.status;
            if (status === 404) {
              localStorage.removeItem(storageKey);
              message.warning('补全任务状态已丢失（服务可能重启过），请重新检测缺口');
              setCoverageRefreshSeq((s) => s + 1);
              return;
            }
            throw pollErr;
          }
          const pct = Math.max(0, Math.min(100, Math.round(Number(st?.progress ?? 0))));
          setBackfillProgress(pct);
          if (st?.status === 'running') {
            continue;
          }
          localStorage.removeItem(storageKey);
          if (st?.status === 'completed') {
            setBackfillProgress(100);
            message.success(
              st?.appended
                ? `截面推理补全已完成（已补全 ${st.appended} 个交易日）`
                : '截面推理补全已完成',
            );
          } else if (st?.status === 'partial') {
            message.warning(st?.error || '截面推理部分补全完成');
          } else {
            message.error(st?.error || '截面推理补全失败');
          }
          setCoverageRefreshSeq((s) => s + 1);
          void refreshCrossSectionPanel(selectedModel.model_id);
          void loadInferenceHistory(selectedModel.model_id);
          return;
        }
        return;
      }

      const requestedDateStr = inferenceDate.format('YYYY-MM-DD');
      const resolvedDate = await modelTrainingService.resolveInferenceDateByCalendar(marketConfig.calendar, requestedDateStr);
      const inferenceDateStr = resolvedDate.date;
      if (resolvedDate.adjusted && inferenceDateStr) {
        setInferenceDate(dayjs(inferenceDateStr));
        message.info(`所选日期 ${requestedDateStr} 非交易日，已自动回退到最近交易日 ${inferenceDateStr}`);
      }
      const precheck = await loadPrecheck(selectedModel.model_id, inferenceDateStr);
      if (!precheck?.passed) {
        message.error('前置检查未通过，请先处理阻断项');
        return;
      }
      const runInfo = await modelTrainingService.runModelInference(selectedModel.model_id, inferenceDateStr, inferPoolRef ?? undefined);
      setLastInferenceRun(runInfo);
      message.success(`截面推理已完成: 产物已入库（样本数: ${runInfo.signals_count}${inferPoolName ? `，股票池: ${inferPoolName}` : ''}）`);
      setCoverageRefreshSeq((s) => s + 1);
      void refreshCrossSectionPanel(selectedModel.model_id);
      void loadInferenceHistory(selectedModel.model_id);
    } catch (err: any) {
      message.error(`推理失败: ${err?.message ?? '未知错误'}`);
    } finally {
      if (mountedRef.current) {
        setInferenceRunning(false);
        setBackfilling(false);
        setBackfillProgress(0);
      }
    }
  };

  const handleSetDefaultModel = async () => {
    if (!selectedModel) return;
    const canonicalId = selectedModel.model_id.startsWith('sys-') ? selectedModel.model_id.slice(4) : selectedModel.model_id;
    try {
      await modelTrainingService.setDefaultModel(canonicalId);
      message.success(`已设为默认模型：${selectedModel.model_id}`);
      await loadRegisteredModels();
    } catch (err: any) {
      message.error(`设置失败: ${err?.message ?? '未知'}`);
    }
  };

  const handleDeleteHistory = async (runId: string) => {
    if (!selectedModel) return;
    try {
      await modelTrainingService.deleteInferenceHistory(runId);
      message.success('历史记录已删除');
      void loadInferenceHistory(selectedModel.model_id);
      void loadLatestInferenceRun(selectedModel.model_id);
    } catch (err: any) {
      message.error(`删除失败: ${err?.message ?? '未知错误'}`);
    }
  };

  // ─────────────────────────────────────────────────────────────
  // 个股推理中心：获取可用模型与执行真实预测
  // ─────────────────────────────────────────────────────────────
  useEffect(() => {
    let cancelled = false;
    setIndividualModelsLoading(true);
    setAvailableModels([]);
    setSingleStockModelId('');
    setConsensusModelIds([]);
    inferenceCenterService
      .getAvailableModels(currentMarket)
      .then((list) => {
        if (cancelled) return;
        const liveModels: ModelCardOption[] = (list || [])
          .filter((m) => Boolean(m.modelId))
          .map((m) => {
          const kind = String(m.modelType || m.modelId || '').toLowerCase();
          const isDL =
            kind.includes('ensemble') || kind.includes('stacking') ? false :
            kind.includes('tft') || kind.includes('gru') || kind.includes('lstm') ||
            kind.includes('transformer') || kind.includes('pytorch') || kind.includes('tensorflow') ||
            kind.includes('dl');
          const isEns = kind.includes('ensemble') || kind.includes('stacking');
          return {
            ...m,
            category: isEns ? 'ensemble' : isDL ? 'dl' : 'tree',
            tag: m.hasInference ? '已训练' : '生产可用',
            horizonDesc: 'T+1 ~ T+10 灵活周期',
            sharpe: 0,
            quantileSupport: false,
          };
        });
        setAvailableModels(liveModels);
        if (liveModels.length > 0) {
          setSingleStockModelId(liveModels[0].modelId);
          // 个股推理默认同时使用全部可用模型（最多 6 个，与后端上限一致）
          setConsensusModelIds(liveModels.slice(0, MAX_CONSENSUS_MODELS).map((m) => m.modelId));
        }
      })
      .catch((err) => {
        console.warn('获取个股推理模型列表失败:', err);
        if (!cancelled) {
          setAvailableModels([]);
          setSingleStockModelId('');
          setConsensusModelIds([]);
        }
      })
      .finally(() => {
        if (!cancelled) setIndividualModelsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [currentMarket]);

  const handleRunSingleStockInference = useCallback(async (
    targetSymbol?: string,
    targetModelId?: string,
    targetHorizon?: number
  ) => {
    const sym = normalizeSymbol((targetSymbol || symbol || '600519.SH').trim());
    // 主模型：显式指定 > 首个勾选模型；勾选的模型集合整体传给后端同时推理
    const mId = targetModelId || singleStockModelId || consensusModelIds[0] || '';
    const hor = targetHorizon || horizon;

    if (!sym) {
      message.warning('请输入有效的股票代码');
      return;
    }

    setPrediction(null);
    setSingleStockLoading(true);
    try {
      const dateStr = singleStockDate ? singleStockDate.format('YYYY-MM-DD') : undefined;
      // K 线取 [基准日前100天, 最新] 全窗口：既覆盖基准日锚点，又能展示基准日后
      // 实际走势对照预测；数字口径（基准价/扇形）仍按基准日截断，无前视泄露
      const startStr = singleStockDate ? singleStockDate.subtract(100, 'day').format('YYYY-MM-DD') : undefined;
      const klineData = await inferenceCenterService.getStockKline(sym, 60, undefined, startStr);
      if (klineData && klineData.length > 0) {
        setKline(klineData);
      }

      const res = await inferenceCenterService.predictSingleStock({
        symbol: sym,
        model_id: mId || undefined,
        date: dateStr,
        horizon: hor,
        market: currentMarket,
        consensus_model_ids: consensusModelIds.length ? consensusModelIds : undefined,
        execute: Boolean(targetSymbol === undefined && targetModelId === undefined),
      });

      if (res && res.status === 'success') {
        setPrediction(res);
        // 所选日期无数据时后端会回退到最近数据日，明确提示避免误以为选中日期生效
        if (dateStr && res.as_of_date && res.as_of_date !== dateStr) {
          message.info(`所选 ${dateStr} 无可用数据，已回退到最近数据日 ${res.as_of_date}`);
        }
        if (!singleStockModelId && res.model_id) {
          setSingleStockModelId(res.model_id);
        }
      }
    } catch (e: any) {
      console.error('获取真实推理数据失败:', e);
      const apiMessage =
        e?.response?.data?.detail ||
        e?.response?.data?.error?.message ||
        e?.response?.data?.message;
      message.error(apiMessage || `推理接口异常: ${e?.message || '未知错误'}`);
    } finally {
      setSingleStockLoading(false);
    }
  }, [symbol, singleStockModelId, horizon, singleStockDate, currentMarket, consensusModelIds]);

  const filteredSingleModels = useMemo(() => {
    if (modelCategoryFilter === 'all') return availableModels;
    return availableModels.filter((m) => m.category === modelCategoryFilter);
  }, [availableModels, modelCategoryFilter]);

  const currentSelectedSingleModel = useMemo(() => {
    return availableModels.find((m) => m.modelId === singleStockModelId) || availableModels[0];
  }, [availableModels, singleStockModelId]);

  // 勾选/取消模型：已勾选集合即本次个股推理同时使用的模型（最多 6 个）
  const toggleConsensusModel = useCallback((modelId: string) => {
    if (consensusModelIds.includes(modelId)) {
      const next = consensusModelIds.filter((id) => id !== modelId);
      setConsensusModelIds(next);
      if (singleStockModelId === modelId) {
        setSingleStockModelId(next[0] || '');
      }
      return;
    }
    if (consensusModelIds.length >= MAX_CONSENSUS_MODELS) {
      message.warning(`最多同时使用 ${MAX_CONSENSUS_MODELS} 个模型`);
      return;
    }
    const next = [...consensusModelIds, modelId];
    setConsensusModelIds(next);
    if (!singleStockModelId) setSingleStockModelId(modelId);
  }, [consensusModelIds, singleStockModelId]);

  const handleCommitSingleCode = (raw: string) => {
    if (!raw.trim()) return;
    const normalized = normalizeSymbol(raw.trim());
    setSymbol(normalized);
    setInputCode(normalized);
    handleRunSingleStockInference(normalized);
  };

  const statusLabel = inferenceRunning
    ? '推理执行中'
    : inferencePrecheck?.passed
      ? '环境就绪'
      : inferencePrecheck
        ? '预检阻断'
        : '等待模型';

  const statusDotClass = inferenceRunning
    ? 'bg-amber-400 animate-pulse'
    : inferencePrecheck?.passed
      ? 'bg-emerald-500'
      : inferencePrecheck
        ? 'bg-red-500'
        : 'bg-slate-300';

  const handleClearPool = () => {
    setInferPoolRef(null);
    setInferPoolName('');
    setInferPoolId(null);
  };

  return (
    <TradingShell>
      <div className="flex h-full w-full flex-col overflow-hidden select-none">
        {/* 紧凑单行顶栏（三段式：对齐企业版布局 + 浅色 slate/indigo 规范） */}
        <header className="flex h-[68px] shrink-0 items-center justify-between gap-4 border-b border-slate-200/80 bg-white px-6">
          {/* 左：标题与市场标识 */}
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-xl border border-indigo-100 bg-indigo-50 text-indigo-600">
              <Cpu size={17} />
            </div>
            <div>
              <div className="flex items-center gap-2 text-[11px] font-extrabold uppercase tracking-[0.22em] text-slate-400">
                <span>Inference engine</span>
                <span className="h-px w-5 bg-slate-200" />
                <span>{currentMarket.toUpperCase()}</span>
              </div>
              <div className="flex items-center gap-2">
                <h1 className="m-0 text-[17px] font-black leading-tight tracking-tight text-slate-800">
                  模型推理中心
                </h1>
                <span className="rounded-md border border-indigo-100 bg-indigo-50 px-2 py-0.5 text-[11px] font-bold text-indigo-600">
                  {marketConfig.label}截面
                </span>
              </div>
            </div>
          </div>

          {/* 中：一体化分段模式切换 */}
          <div className="flex items-center rounded-xl border border-slate-200/80 bg-slate-100/80 p-1">
            <button
              type="button"
              onClick={() => { setTopTab('cross-section'); setCrossSectionMode('single'); }}
              className={clsx(
                'flex items-center gap-2 rounded-lg px-4 py-1.5 text-[12px] font-bold transition-all',
                topTab === 'cross-section' && crossSectionMode === 'single'
                  ? 'bg-white text-indigo-600 shadow-sm ring-1 ring-slate-200/70'
                  : 'text-slate-500 hover:text-slate-800'
              )}
            >
              <Play size={13} fill={topTab === 'cross-section' && crossSectionMode === 'single' ? 'currentColor' : 'none'} />
              单日推理
              {inferenceRunning && <span className="h-1.5 w-1.5 rounded-full bg-amber-500 animate-pulse" />}
            </button>
            <button
              type="button"
              onClick={() => { setTopTab('cross-section'); setCrossSectionMode('history'); }}
              className={clsx(
                'flex items-center gap-2 rounded-lg px-4 py-1.5 text-[12px] font-bold transition-all',
                topTab === 'cross-section' && crossSectionMode === 'history'
                  ? 'bg-white text-indigo-600 shadow-sm ring-1 ring-slate-200/70'
                  : 'text-slate-500 hover:text-slate-800'
              )}
            >
              <History size={13} />
              推理历史
            </button>
            <button
              type="button"
              onClick={() => setTopTab('individual')}
              className={clsx(
                'flex items-center gap-2 rounded-lg px-4 py-1.5 text-[12px] font-bold transition-all',
                topTab === 'individual'
                  ? 'bg-white text-indigo-600 shadow-sm ring-1 ring-slate-200/70'
                  : 'text-slate-500 hover:text-slate-800'
              )}
            >
              <TrendingUp size={13} />
              个股推理
            </button>
          </div>

          {/* 右：状态胶囊 + 快捷跳转按钮 */}
          <div className="flex items-center gap-2 text-[12px] font-semibold">
            <div className="hidden items-center gap-2 rounded-full border border-slate-200 bg-white px-3 py-1.5 text-slate-600 md:flex">
              <span className={`h-1.5 w-1.5 rounded-full ${statusDotClass}`} />
              <span>{statusLabel}</span>
            </div>
            <button
              type="button"
              onClick={() => navigate('/model-training')}
              className="hidden items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-slate-600 transition-colors hover:border-indigo-300 hover:text-indigo-600 lg:inline-flex"
            >
              <Sparkles size={13} />
              模型训练
            </button>
            <button
              type="button"
              onClick={() => navigate('/model-registry')}
              className="hidden items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-slate-600 transition-colors hover:border-indigo-300 hover:text-indigo-600 lg:inline-flex"
            >
              <Database size={13} />
              模型仓库
            </button>
          </div>
        </header>

        {/* 全宽点阵主画布 */}
        <TradingMain>
          <div
            className={clsx(
              'custom-scrollbar h-full p-5',
              topTab === 'cross-section' && crossSectionMode === 'single'
                ? 'overflow-y-auto xl:overflow-hidden'
                : topTab === 'individual'
                  ? 'overflow-hidden'
                  : 'overflow-y-auto pb-12'
            )}
          >
            {/* ================= 模式 1：市场截面推理 ================= */}
            {topTab === 'cross-section' && (
              modelsLoading && registeredModels.length === 0 ? (
                <div className="flex h-full min-h-[320px] flex-col items-center justify-center gap-2 rounded-[22px] border border-slate-200/80 bg-white">
                  <Spin />
                  <span className="text-xs text-slate-400">正在加载推理模型…</span>
                </div>
              ) : !selectedModel ? (
                <div className="flex h-full min-h-[360px] flex-col items-center justify-center gap-4 rounded-[22px] border border-slate-200/80 bg-white px-6 text-center shadow-sm">
                  <div className="flex h-12 w-12 items-center justify-center rounded-2xl border border-indigo-100 bg-indigo-50 text-indigo-600">
                    <Cpu size={22} />
                  </div>
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description={
                      <div className="space-y-1">
                        <p className="m-0 text-sm font-black text-slate-800">
                          当前市场暂无可用模型（{marketConfig.label}）
                        </p>
                        <p className="m-0 text-xs text-slate-400">
                          请先在本市场训练/注册模型，或切换回已有模型的市场
                        </p>
                      </div>
                    }
                  />
                  <div className="flex items-center gap-2.5">
                    <button
                      type="button"
                      onClick={() => navigate('/model-training')}
                      className="flex h-10 items-center gap-2 rounded-lg bg-indigo-600 px-5 text-[12px] font-bold text-white shadow-sm transition-colors hover:bg-indigo-700"
                    >
                      去训练模型
                    </button>
                    <button
                      type="button"
                      onClick={() => navigate('/model-registry')}
                      className="flex h-10 items-center rounded-lg border border-slate-200 bg-white px-5 text-[12px] font-bold text-slate-700 transition-colors hover:border-indigo-300 hover:text-indigo-600"
                    >
                      模型仓库
                    </button>
                  </div>
                </div>
              ) : crossSectionMode === 'single' ? (
                <InferenceCenterPanel
                  model={selectedModel}
                  registeredModels={registeredModels}
                  modelsLoading={modelsLoading}
                  onSelectModel={setSelectedModelId}
                  marketLabel={marketConfig.label}
                  inferenceDate={inferenceDate}
                  onDateChange={setInferenceDate}
                  targetDate={inferenceTargetDate}
                  targetDateLoading={inferenceTargetLoading}
                  horizonDays={horizonDays}
                  running={inferenceRunning}
                  onRun={handleRunCrossSectionInference}
                  onRunAsDefault={handleSetDefaultModel}
                  isDefault={selectedModel.is_default}
                  defaultModel={registeredModels.find((m) => m.is_default) ?? null}
                  lastRun={lastInferenceRun}
                  history={inferenceHistory}
                  historyLoading={inferenceHistoryLoading}
                  latestInferenceRun={latestInferenceRun}
                  latestInferenceRunLoading={latestInferenceRunLoading}
                  precheck={inferencePrecheck}
                  precheckLoading={inferencePrecheckLoading}
                  onRefreshPrecheck={() => {
                    if (selectedModel) {
                      void loadPrecheck(selectedModel.model_id, inferenceDate?.format('YYYY-MM-DD'));
                    }
                  }}
                  historyRunIdFilter={historyRunIdFilter}
                  onHistoryRunIdFilterChange={setHistoryRunIdFilter}
                  historyStatusFilter={historyStatusFilter}
                  onHistoryStatusFilterChange={setHistoryStatusFilter}
                  historyDateFilter={historyDateFilter}
                  onHistoryDateFilterChange={setHistoryDateFilter}
                  onDeleteHistory={handleDeleteHistory}
                  inferPoolRef={inferPoolRef}
                  inferPoolName={inferPoolName}
                  onOpenPoolPicker={() => setInferPoolPickerOpen(true)}
                  onClearPool={handleClearPool}
                  backfilling={backfilling}
                  backfillProgress={backfillProgress}
                  coverageRefreshSeq={coverageRefreshSeq}
                />
              ) : (
                <div className="space-y-4">
                  {/* 推理历史顶部紧凑模型切换条 */}
                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-[22px] border border-slate-200/80 bg-white px-5 py-3 shadow-sm">
                    <div className="flex items-center gap-3">
                      <span className="text-xs font-bold text-slate-500">当前查看模型</span>
                      <div className="rounded-lg border border-slate-200 bg-[#f6f8fa] px-2">
                        <Select
                          value={selectedModelId || undefined}
                          onChange={setSelectedModelId}
                          loading={modelsLoading}
                          variant="borderless"
                          className="!w-80 [&_.ant-select-selection-item]:!text-[13px] [&_.ant-select-selection-item]:!font-bold [&_.ant-select-selection-item]:!text-slate-800"
                          options={registeredModels.map((m) => ({
                            value: m.model_id,
                            label: (
                              <div className="flex items-center justify-between gap-2 text-[13px]">
                                <span className="truncate font-semibold">{modelDisplayName(m)}</span>
                                {m.is_default && (
                                  <span className="rounded-md border border-indigo-100 bg-indigo-50 px-1.5 py-0.5 text-[10px] font-bold text-indigo-600">默认</span>
                                )}
                              </div>
                            ),
                          }))}
                        />
                      </div>
                    </div>
                    <span className="font-mono text-xs text-slate-400">
                      模型 ID：{selectedModel.model_id}
                    </span>
                  </div>

                  <InferenceHistoryPanel modelId={selectedModel.model_id} onDelete={handleDeleteHistory} />
                </div>
              )
            )}

            {/* ================= 模式 2：个股推理中心 ================= */}
            {topTab === 'individual' && (
              <div className="flex h-full min-h-0 overflow-hidden rounded-[22px] border border-slate-200/80 bg-white shadow-sm">
          {/* 左侧：个股参数配置 */}
          <div className="w-80 shrink-0 flex flex-col border-r border-slate-200 bg-white p-5 overflow-y-auto custom-scrollbar">
            <div className="flex items-center justify-between pb-3.5 border-b border-slate-100 mb-4 px-1">
              <div className="flex items-center gap-2.5">
                <div className="w-8 h-8 rounded-xl bg-indigo-50 border border-indigo-100 flex items-center justify-center text-indigo-600">
                  <Sliders className="w-4 h-4" />
                </div>
                <div>
                  <h3 className="text-sm font-black text-slate-800 m-0">个股预测配置</h3>
                  <p className="text-[10px] text-slate-600 m-0">目标代码 · 预测周期 · 模型选型</p>
                </div>
              </div>
              <span className="w-2 h-2 rounded-full bg-emerald-500 shadow-[0_0_6px_rgba(16,185,129,0.8)]" />
            </div>

            <div className="flex flex-col gap-3.5 mb-4 flex-1 min-h-0">
              {/* 目标个股 */}
              <div className="flex flex-col gap-1.5">
                <span className="text-[11px] font-bold text-slate-700 flex items-center gap-1">
                  <Search className="w-3.5 h-3.5 text-indigo-500" /> 目标代码
                </span>
                <div className="relative">
                  <div className="flex items-center bg-slate-50/70 border border-slate-200 hover:border-indigo-400 focus-within:border-indigo-500 focus-within:bg-white focus-within:ring-2 focus-within:ring-indigo-100 rounded-xl px-3 py-1.5 transition-all shadow-2xs">
                    <Input
                      variant="borderless"
                      placeholder="输入代码/名称搜索 (如 600036 或 茅台)"
                      value={inputCode}
                      onChange={(e) => {
                        setInputCode(e.target.value.toUpperCase());
                        setShowCodeSuggestions(true);
                      }}
                      onFocus={() => setShowCodeSuggestions(true)}
                      onBlur={() => {
                        // 延迟提交，给下拉项的 click 留出触发窗口
                        window.setTimeout(() => {
                          setShowCodeSuggestions(false);
                          handleCommitSingleCode(inputCode);
                        }, 160);
                      }}
                      onPressEnter={() => handleCommitSingleCode(inputCode)}
                      onKeyDown={(e) => {
                        if (e.key === 'Escape') setShowCodeSuggestions(false);
                      }}
                      className="p-0 font-mono font-bold text-sm text-indigo-600 focus:outline-none"
                      style={{ flex: 1, minWidth: 100, padding: 0 }}
                    />
                    <div className="flex items-center gap-1 pl-2 border-l border-slate-200 shrink-0">
                      <span className="text-xs font-bold text-slate-700 select-none">
                        {prediction?.stock_name || '标的资产'}
                      </span>
                    </div>
                  </div>

                  {/* 联想下拉：本地股票列表内存搜索 */}
                  {showCodeSuggestions && codeSuggestions.length > 0 && (
                    <div className="absolute z-50 left-0 right-0 top-full mt-1 bg-white border border-slate-200 rounded-xl shadow-lg max-h-60 overflow-y-auto custom-scrollbar">
                      {codeSuggestions.map((s) => (
                        <div
                          key={s.symbol}
                          // 阻止 mousedown 抢先触发输入框 onBlur 提交
                          onMouseDown={(e) => e.preventDefault()}
                          onClick={() => handleSelectSuggestion(s)}
                          className="px-3 py-2 hover:bg-indigo-50 cursor-pointer border-b border-slate-50 last:border-b-0 flex items-center justify-between gap-2"
                        >
                          <span className="text-xs font-bold text-slate-700 truncate">
                            {s.name || s.code}
                          </span>
                          <span className="text-[11px] font-mono text-indigo-600 shrink-0">
                            {normalizeSymbol(s.symbol || `${s.market}${s.code}`)}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>

              {/* 预测周期 */}
              <div className="flex flex-col gap-1.5">
                <span className="text-[11px] font-bold text-slate-700 flex items-center gap-1">
                  <Clock className="w-3.5 h-3.5 text-indigo-500" /> 预测周期 (Horizon)
                </span>
                <Select
                  value={horizon}
                  onChange={(val) => setHorizon(val)}
                  style={{ width: '100%', height: 34 }}
                  options={[
                    { label: 'T+1 次日预期', value: 1 },
                    { label: 'T+3 短线周期', value: 3 },
                    { label: 'T+5 一周趋势 (推荐)', value: 5 },
                    { label: 'T+10 双周展望', value: 10 },
                  ]}
                />
              </div>

              {/* 基准日期 */}
              <div className="flex flex-col gap-1.5">
                <span className="text-[11px] font-bold text-slate-700 flex items-center gap-1">
                  <Calendar className="w-3.5 h-3.5 text-amber-500" /> 基准日期 (支持盲测)
                </span>
                <DatePicker
                  value={singleStockDate}
                  onChange={(d) => setSingleStockDate(d)}
                  style={{ width: '100%', height: 34, borderRadius: 10 }}
                  allowClear={false}
                />
                {prediction?.as_of_date && singleStockDate &&
                  prediction.as_of_date !== singleStockDate.format('YYYY-MM-DD') && (
                  <span className="text-[10px] text-amber-600 font-semibold leading-tight">
                    实际数据日：{prediction.as_of_date}（所选日期无数据已回退）
                  </span>
                )}
              </div>

              {/* 模型选型 */}
              <div className="flex flex-col gap-1.5 flex-1 min-h-[220px]">
                <div className="flex items-center justify-between">
                  <span className="text-[11px] font-bold text-slate-700 flex items-center gap-1">
                    <Database className="w-3.5 h-3.5 text-indigo-500" /> 模型选型
                    <Tooltip title={`勾选参与本次个股推理的模型，将同时执行推理（最多 ${MAX_CONSENSUS_MODELS} 个，首个为主模型）`}>
                      <span className="ml-1 text-[10px] font-mono font-bold text-indigo-600 bg-indigo-50 px-1.5 py-0.2 rounded-md border border-indigo-100 cursor-help">
                        {consensusModelIds.length}/{MAX_CONSENSUS_MODELS}
                      </span>
                    </Tooltip>
                  </span>
                  <div className="flex items-center gap-1 bg-slate-200/70 p-0.5 rounded-lg text-[11px]">
                    {(['all', 'dl', 'tree'] as const).map((cat) => (
                      <button
                        key={cat}
                        type="button"
                        onClick={() => setModelCategoryFilter(cat)}
                        className={clsx(
                          'px-2 py-0.5 rounded-md font-bold transition-all',
                          modelCategoryFilter === cat ? 'bg-white text-indigo-700 shadow-2xs' : 'text-slate-700 hover:text-slate-900'
                        )}
                      >
                        {cat === 'all' ? '全部' : cat === 'dl' ? '深度' : '树模'}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="flex flex-col gap-2 flex-1 min-h-0 overflow-y-auto custom-scrollbar pr-0.5">
                  {individualModelsLoading ? (
                    <div className="flex flex-1 items-center justify-center py-10">
                      <Spin size="small" />
                    </div>
                  ) : filteredSingleModels.length === 0 ? (
                    <div className="flex flex-1 flex-col items-center justify-center gap-2 py-8 px-2 text-center">
                      <Empty
                        image={Empty.PRESENTED_IMAGE_SIMPLE}
                        description={
                          <span className="text-xs text-slate-500">
                            当前市场暂无可用模型（{marketConfig.label}）
                          </span>
                        }
                      />
                      <Button
                        size="small"
                        type="link"
                        className="text-xs font-bold"
                        onClick={() => navigate('/model-training')}
                      >
                        去训练模型
                      </Button>
                    </div>
                  ) : (
                  filteredSingleModels.map((m) => {
                    const isSelected = consensusModelIds.includes(m.modelId);
                    const isMain = isSelected && (singleStockModelId || consensusModelIds[0]) === m.modelId;
                    return (
                      <div
                        key={m.modelId}
                        onClick={() => toggleConsensusModel(m.modelId)}
                        className={clsx(
                          'p-2.5 rounded-xl border transition-all cursor-pointer flex flex-col gap-1',
                          isSelected
                            ? 'bg-indigo-50/80 border-indigo-400 ring-2 ring-indigo-100 shadow-xs'
                            : 'bg-white border-slate-300 hover:bg-slate-50 hover:border-slate-400'
                        )}
                      >
                        <div className="flex items-center justify-between">
                          <span className={clsx('text-[13px] font-black truncate', isSelected ? 'text-indigo-800' : 'text-slate-900')}>
                            {m.modelName}
                          </span>
                          <span className="flex items-center gap-1 shrink-0">
                            {isMain && (
                              <span className="text-[10px] font-bold px-1.5 py-0.2 rounded bg-indigo-600 text-white">主</span>
                            )}
                            <span className="text-[10px] font-bold font-mono px-1.5 py-0.2 rounded bg-slate-100 border border-slate-300 text-slate-700">
                              {m.tag}
                            </span>
                          </span>
                        </div>
                        <div className="flex items-center justify-between text-[11px] font-semibold text-slate-700">
                          <span>{m.horizonDesc}</span>
                          {isSelected && <CheckCircle2 size={12} className="text-indigo-600 shrink-0" />}
                        </div>
                      </div>
                    );
                  })
                  )}
                </div>
              </div>
            </div>

            <div className="mt-auto pt-3 border-t border-slate-100">
              <Button
                type="primary"
                block
                icon={<Play size={15} fill="currentColor" />}
                loading={singleStockLoading}
                disabled={consensusModelIds.length === 0 || individualModelsLoading}
                onClick={() => handleRunSingleStockInference()}
                style={{
                  height: 40,
                  borderRadius: 12,
                  fontWeight: 800,
                  fontSize: 13,
                  background: '#4f46e5',
                  boxShadow: '0 4px 14px rgba(37, 99, 235, 0.28)',
                }}
              >
                {consensusModelIds.length > 1
                  ? `开始个股推理（同时 ${consensusModelIds.length} 个模型）`
                  : '开始个股推理'}
              </Button>
            </div>
          </div>

          {/* 右侧：预测结果与图表 */}
          <div className="flex-1 min-w-0 flex flex-col bg-slate-50/50 overflow-hidden">
            {prediction ? (
              <div className="bg-white px-6 py-3.5 border-b border-slate-200 flex items-center justify-between shrink-0 z-10">
                <div className="flex items-center gap-4">
                  <div className="flex items-center gap-2">
                    <span className="text-lg font-black text-slate-800 tracking-tight">
                      {prediction.stock_name}
                    </span>
                    <span className="text-xs font-mono font-bold text-indigo-600 bg-indigo-50 px-2 py-0.5 rounded-lg border border-indigo-100/80">
                      {prediction.symbol}
                    </span>
                  </div>
                  <div className="h-5 w-[1px] bg-slate-200" />
                  <div className="flex items-baseline gap-1.5 font-mono">
                    <span className="text-xs text-slate-600 font-medium">基准价格</span>
                    <span className="text-base font-black text-slate-900">
                      ¥{prediction.current_price ? prediction.current_price.toFixed(2) : '—'}
                    </span>
                  </div>
                </div>

                <div className="flex items-center gap-3">
                  <div className="flex items-center gap-1.5 text-xs text-slate-700 bg-slate-50 px-3 py-1.5 rounded-xl border border-slate-200">
                    <span>模型信号分数:</span>
                    <strong className={clsx('font-mono font-black', prediction.expected_return >= 0 ? 'text-red-600' : 'text-emerald-600')}>
                      {prediction.predicted_score.toFixed(4)}
                    </strong>
                  </div>
                  <div className="flex items-center gap-1.5 bg-red-50/70 border border-red-100 px-3 py-1 rounded-xl">
                    <span className="text-[11px] text-slate-700 font-semibold">来源:</span>
                    <span className="text-xs font-black font-mono text-red-600">真实推理</span>
                  </div>
                </div>
              </div>
            ) : (
              <div className="bg-white px-6 py-4 border-b border-slate-200 flex items-center justify-between shrink-0 z-10">
                <span className="text-sm text-slate-600 font-semibold">请在左侧选择标的并点击「开始个股推理」</span>
              </div>
            )}

            <div className="flex-1 min-h-0 p-4 flex flex-col gap-3 overflow-hidden">
              {singleStockLoading && !prediction ? (
                <div className="flex-1 flex flex-col items-center justify-center gap-3 bg-white rounded-2xl border border-slate-200 shadow-xs min-h-[300px]">
                  <Spin size="large" />
                  <span className="text-xs font-semibold text-slate-600">正在接入真实推理引擎与行情...</span>
                </div>
              ) : prediction ? (
                <div className="flex-1 min-h-0 flex flex-col gap-3 overflow-hidden">
                  {prediction.forecast_warning && (
                    <div className="rounded-2xl border border-amber-200 bg-amber-50 px-4 py-2.5 text-xs font-semibold text-amber-800">
                      {prediction.forecast_warning}
                    </div>
                  )}
                  <div className="grid grid-cols-1 lg:grid-cols-3 gap-3 shrink-0" style={{ height: '360px', minHeight: '360px' }}>
                    <div className="lg:col-span-2 bg-white rounded-2xl border border-slate-200 shadow-xs flex flex-col overflow-hidden">
                      <StockForecastChart
                        kline={kline}
                        forecast={prediction.forecast_curve}
                        symbol={prediction.symbol}
                        stockName={prediction.stock_name}
                        currentPrice={prediction.current_price}
                        modelName={prediction.model_name || currentSelectedSingleModel?.modelName}
                        asOfDate={prediction.as_of_date}
                      />
                    </div>

                    <div className="bg-white rounded-2xl p-5 border border-slate-200 shadow-xs flex flex-col justify-between">
                      <div>
                        <div className="flex items-center justify-between pb-2.5 border-b border-slate-100 mb-3">
                          <span className="text-xs font-bold text-slate-700">模型推理指标</span>
                          <Tag color="blue" className="rounded font-mono text-[10px] m-0">Persisted Model Score</Tag>
                        </div>

                        <div className="p-3.5 bg-slate-50/80 rounded-2xl border border-slate-200/80 mb-3 text-center">
                          <span className="text-[11px] text-slate-600 font-semibold block mb-0.5">模型信号分数</span>
                          <span className={clsx('text-2xl font-black font-mono', prediction.expected_return >= 0 ? 'text-red-600' : 'text-emerald-600')}>
                            {prediction.predicted_score.toFixed(4)}
                          </span>
                        </div>

                        <div className="p-3.5 bg-slate-50 rounded-2xl border border-slate-200/80">
                          <div className="flex items-center justify-between mb-2">
                            <span className="text-xs font-bold text-slate-700">分位数区间</span>
                            <Tooltip title={prediction.p10_return != null && prediction.p90_return != null ? '真实 LightGBM 分位回归结果，区间已按验证集校准。' : '当前注册模型未启用分位推理，因此不展示估算区间。'}>
                              <Sparkles className="w-3.5 h-3.5 text-slate-600 cursor-pointer" />
                            </Tooltip>
                          </div>
                          {prediction.p10_return != null && prediction.p90_return != null ? (
                            <>
                              <div className="grid grid-cols-3 gap-2 text-center">
                                <div><div className="text-[10px] text-emerald-600">P10 下界</div><div className="font-mono text-xs font-bold text-emerald-700">{prediction.p10_return.toFixed(2)}%</div></div>
                                <div><div className="text-[10px] text-indigo-600">P50 中枢</div><div className="font-mono text-xs font-bold text-indigo-700">{(prediction.p50_return ?? 0).toFixed(2)}%</div></div>
                                <div><div className="text-[10px] text-red-600">P90 上界</div><div className="font-mono text-xs font-bold text-red-700">{prediction.p90_return.toFixed(2)}%</div></div>
                              </div>
                              <p className="mt-2 text-[10px] text-slate-600 m-0">验证集校准覆盖率：{prediction.confidence > 0 ? `${(prediction.confidence * 100).toFixed(1)}%` : '—'}</p>
                            </>
                          ) : (
                            <p className="text-[11px] leading-relaxed text-slate-600 m-0">该模型未启用分位推理；当前仅提供真实信号分数。</p>
                          )}
                        </div>
                      </div>

                      <div className="pt-2.5 border-t border-slate-100 text-[11px] text-slate-600 flex items-center justify-between">
                        <span>模型准确率 (IC): <strong className="text-slate-700 font-mono">{currentSelectedSingleModel?.accuracy != null && currentSelectedSingleModel.accuracy !== 0 ? (typeof currentSelectedSingleModel.accuracy === 'number' ? currentSelectedSingleModel.accuracy.toFixed(3) : currentSelectedSingleModel.accuracy) : '—'}</strong></span>
                        <span>绩效指标: <strong className="text-slate-700 font-mono">以注册信息为准</strong></span>
                      </div>
                    </div>
                  </div>

                  <div className="flex-1 min-h-0 bg-white rounded-2xl border border-slate-200 shadow-xs overflow-hidden">
                    <ModelScoreCurveGrid
                      consensus={prediction.consensus}
                      consensusScore={prediction.consensus_score}
                      selectedCount={consensusModelIds.length}
                      suffixSymbol={toSuffixCode(prediction.symbol || symbol)}
                      asOfDate={prediction.as_of_date}
                    />
                  </div>
                </div>
              ) : (
                <div className="flex-1 flex flex-col items-center justify-center gap-3 bg-white rounded-2xl border border-dashed border-slate-200 text-slate-600 min-h-[300px]">
                  <Database size={28} className="opacity-30" />
                  <span className="text-xs font-semibold">请在左侧配置参数并点击「开始个股推理」查看多维量化分析</span>
                </div>
              )}
            </div>
          </div>
        </div>
            )}
          </div>
        </TradingMain>
      </div>

      <StockPoolPickerModal
        open={inferPoolPickerOpen}
        onClose={() => setInferPoolPickerOpen(false)}
        selectedPoolId={inferPoolId}
        market={currentMarket}
        title="推理股票池"
        onSelect={(pool: StockPoolOption) => {
          setInferPoolRef(`pool:${pool.code}`);
          setInferPoolName(pool.name);
          setInferPoolId(pool.pool_id);
          setInferPoolPickerOpen(false);
        }}
      />
    </TradingShell>
  );
};

export default InferenceCenterPage;
