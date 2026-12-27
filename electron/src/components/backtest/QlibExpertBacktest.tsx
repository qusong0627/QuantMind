/**
 * Qlib 专家模式回测组件
 * 左侧代码编辑，右侧结果输出。
 */

import React, { useState, useRef, useEffect, useMemo } from 'react';
import { motion } from 'framer-motion';
import Editor from '@monaco-editor/react';
import { Play, RefreshCw, Code2, Settings2, BarChart3, Info, AlertCircle, Upload, Cloud, CalendarRange, Layers } from 'lucide-react';
import type { StockPoolOption } from '../../services/stockPoolOptionService';
import { StockPoolPickerModal } from './StockPoolPickerModal';

import type { BacktestConfig, BacktestResult } from '../../services/backtestService';
import { strategyManagementService } from '../../services/strategyManagementService';
import { QlibBacktestResult, QlibStrategyParams } from '../../types/backtest/qlib';
import { BACKTEST_CONFIG } from '../../config/backtest';
import { MultiStockCodeInput } from './MultiStockCodeInput';
import { authService } from '../../features/auth/services/authService';
import { normalizeUserId } from '../../features/strategy-wizard/utils/userId';
import { QlibResultDisplay, ErrorLogModal } from './QlibResultComponents';
import { blendBacktestProgress, getBacktestStageMessage } from './progressUtils';
import { useAppSelector } from '../../store';
import { selectCurrentMarket } from '../../store/slices/uiSlice';
import { getMarketConfig } from '../../config/marketConfig';
import { message, DatePicker } from 'antd';
import dayjs from 'dayjs';

const MARKET_UNIVERSE_PRESETS: Record<string, { label: string; value: string; custom?: boolean }[]> = {
  CN: [
    { label: '全部', value: 'all' },
    { label: '沪深300', value: 'csi300' },
    { label: '中证500', value: 'csi500' },
    { label: '中证800', value: 'csi800' },
    { label: '中证1000', value: 'csi1000' },
    { label: '自定义', value: '__custom__', custom: true },
  ],
  HK: [
    { label: '全部港股', value: 'all' },
  ],
  US: [
    { label: '全部美股', value: 'all' },
  ],
  CRYPTO: [
    { label: '全部加密货币', value: 'all' },
    { label: 'Layer 1', value: 'layer1' },
  ],
};

const DATE_RE = '\\d{4}-\\d{2}-\\d{2}';

/** 从策略代码提取回测日期（代码优先，与后端 extract_backtest_dates 口径一致） */
export function extractDatesFromCode(code: string): { start_date: string; end_date: string } | null {
  const pick = (re: RegExp): string | null => {
    const m = code.match(re);
    return m && m[1] ? m[1] : null;
  };
  // 1. BACKTEST_CONFIG = {"start_date": ..., "end_date": ...}（键也接受 start/end）
  const cfgBlock = code.match(/BACKTEST_CONFIG\s*=\s*\{([\s\S]*?)\}/);
  if (cfgBlock) {
    const body = cfgBlock[1];
    const s = pick(new RegExp(`["'](?:start_date|start)["']\\s*:\\s*["'](${DATE_RE})["']`));
    const e = pick(new RegExp(`["'](?:end_date|end)["']\\s*:\\s*["'](${DATE_RE})["']`));
    if (s && e) return { start_date: s, end_date: e };
  }
  // 2. get_backtest_config() 内 return 的字典
  const fnBlock = code.match(/def\s+get_backtest_config\s*\([\s\S]*?return\s*\{([\s\S]*?)\}/);
  if (fnBlock) {
    const body = fnBlock[1];
    const s = pick(new RegExp(`["'](?:start_date|start)["']\\s*:\\s*["'](${DATE_RE})["']`));
    const e = pick(new RegExp(`["'](?:end_date|end)["']\\s*:\\s*["'](${DATE_RE})["']`));
    if (s && e) return { start_date: s, end_date: e };
  }
  // 3. START_DATE / END_DATE 成对常量
  const s = pick(new RegExp(`^START_DATE\\s*=\\s*["'](${DATE_RE})["']`, 'm'));
  const e = pick(new RegExp(`^END_DATE\\s*=\\s*["'](${DATE_RE})["']`, 'm'));
  if (s && e) return { start_date: s, end_date: e };
  return null;
}

export const QlibExpertBacktest: React.FC = () => {
  const stopPollingRef = useRef<(() => void) | null>(null);
  const progressTimerRef = useRef<number | null>(null);
  const progressRef = useRef<number>(0);
  const backendProgressRef = useRef<number>(0);
  const runStartedAtRef = useRef<number>(0);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const currentMarket = useAppSelector(selectCurrentMarket);
  const marketConfig = getMarketConfig(currentMarket);
  const UNIVERSE_PRESETS = useMemo(() => MARKET_UNIVERSE_PRESETS[currentMarket] || MARKET_UNIVERSE_PRESETS.CN, [currentMarket]);
  const [strategyCode, setStrategyCode] = useState<string>(DEFAULT_EXPERT_CODE);
  const [isSaving, setIsSaving] = useState(false);
  const [showSaveModal, setShowSaveModal] = useState(false);
  const [saveName, setSaveName] = useState('');
  const [saveDescription, setSaveDescription] = useState('由专家模式生成');

  const handleImportFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const content = await strategyManagementService.readLocalFile(file);
      setStrategyCode(content);
    } catch (err: any) {
      setError(`导入失败: ${err.message}`);
    }
  };

  const handleOpenSaveModal = () => {
    if (!strategyCode.trim()) {
      setError('策略代码不能为空');
      return;
    }
    const now = new Date();
    const dateStr = `${(now.getMonth() + 1).toString().padStart(2, '0')}${now.getDate().toString().padStart(2, '0')}_${now.getHours().toString().padStart(2, '0')}${now.getMinutes().toString().padStart(2, '0')}`;
    setSaveName(`专家策略_${dateStr}`);
    setShowSaveModal(true);
  };

  const handleSaveToCloud = async () => {
    if (!saveName.trim()) {
      message.warning('请输入策略名称');
      return;
    }

    setIsSaving(true);
    try {
      // 1. 预检：从代码中提取结构化配置 (为支撑10万并发做准备)
      const extractedParams = await strategyManagementService.extractConfig(strategyCode);

      // 2. 正式保存
      await strategyManagementService.saveStrategy({
        name: saveName,
        code: strategyCode,
        description: saveDescription,
        source: 'personal',
        is_verified: false,
        is_qlib_format: true,
        language: 'qlib',
        tags: ['ExpertMode'],
        parameters: extractedParams
      });
      setShowSaveModal(false);
      message.success('策略已成功保存至个人中心（已通过配置合规性验证）');
    } catch (err: any) {
      setError(`验证或保存失败: ${err.message}`);
    } finally {
      setIsSaving(false);
    }
  };

  // 基础配置
  const [universePath, setUniversePath] = useState<string>('all');
  const [customPoolOpen, setCustomPoolOpen] = useState(false);
  const [selectedCustomPool, setSelectedCustomPool] = useState<StockPoolOption | null>(null);
  const customPoolActive = universePath.startsWith('pool:');
  const [startDate, setStartDate] = useState<string>(BACKTEST_CONFIG.QLIB.DEFAULT_START);
  const [endDate, setEndDate] = useState<string>(BACKTEST_CONFIG.QLIB.DEFAULT_END);
  const [initialCapital, setInitialCapital] = useState(1000000);
  const [benchmark, setBenchmark] = useState(marketConfig.benchmark);
  
  // 数据日期范围（从后端获取）
  const [dataMinDate, setDataMinDate] = useState<string | null>(null);
  const [dataMaxDate, setDataMaxDate] = useState<string | null>(null);

  const [isRunning, setIsRunning] = useState(false);
  const [progress, setProgress] = useState(0);
  const [progressMessage, setProgressMessage] = useState('准备中...');
  const [result, setResult] = useState<BacktestResult | QlibBacktestResult | null>(null);
  const [error, setError] = useState('');
  const [fullTraceback, setFullTraceback] = useState('');
  const [lastBacktestId, setLastBacktestId] = useState('');
  const [showErrorLog, setShowErrorLog] = useState(false);

  const stopSimulatedProgress = () => {
    if (progressTimerRef.current != null) {
      window.clearInterval(progressTimerRef.current);
      progressTimerRef.current = null;
    }
  };

  const startSimulatedProgress = () => {
    stopSimulatedProgress();
    runStartedAtRef.current = Date.now();
    progressRef.current = 3;
    backendProgressRef.current = 0;
    setProgress(3);
    setProgressMessage('正在准备回测任务...');
    progressTimerRef.current = window.setInterval(() => {
      const next = blendBacktestProgress(
        progressRef.current || 0,
        backendProgressRef.current || 0,
        Math.max(0, Date.now() - runStartedAtRef.current)
      );
      progressRef.current = next;
      setProgress(next);
      setProgressMessage(
        getBacktestStageMessage(next, backendProgressRef.current || 0)
      );
    }, 800);
  };

  const updateProgressMonotonic = (nextProgress: number, status?: string) => {
    const bounded = Math.min(99, Math.max(0, nextProgress));
    backendProgressRef.current = Math.max(backendProgressRef.current || 0, bounded);
    const merged = Math.max(progressRef.current || 0, bounded);
    progressRef.current = merged;
    setProgress(merged);
    setProgressMessage(
      getBacktestStageMessage(merged, backendProgressRef.current, status)
    );
  };

  const handleRun = async (overrideCode?: string) => {
    // 防御性处理：确保 codeToRun 始终是字符串，避免 React 事件对象干扰
    const codeToRun = (typeof overrideCode === 'string') ? overrideCode : strategyCode;

    if (!codeToRun || typeof codeToRun !== 'string' || !codeToRun.trim()) {
      setError('策略代码不能为空');
      return;
    }

    setIsRunning(true);
    setProgress(0);
    setProgressMessage('准备中...');
    setResult(null);
    setError('');
    startSimulatedProgress();

    try {
      const storedUser = authService.getStoredUser() as any;
      const resolvedUserId = storedUser?.id ?? storedUser?.user_id;
      if (!resolvedUserId) throw new Error('未登录或用户信息缺失');

      // 专家模式代码优先：代码中指定了回测日期则覆盖 UI 输入（后端同样会解析覆盖）
      const codeDates = extractDatesFromCode(codeToRun);
      const effectiveStart = codeDates?.start_date ?? startDate;
      const effectiveEnd = codeDates?.end_date ?? endDate;
      if (codeDates) {
        if (codeDates.start_date !== startDate) setStartDate(codeDates.start_date);
        if (codeDates.end_date !== endDate) setEndDate(codeDates.end_date);
      }

      const config: BacktestConfig = {
        symbol: universePath,
        start_date: effectiveStart,
        end_date: effectiveEnd,
        initial_capital: initialCapital,
        user_id: normalizeUserId(resolvedUserId),
        pool_id: universePath.startsWith('pool:') ? universePath : undefined,
        strategy_type: 'CustomStrategy',
        // 专家模式代码优先：不传 strategy_params，后端以 STRATEGY_CONFIG 为准补全缺失项
        benchmark_symbol: benchmark,
        strategy_code: codeToRun,
        commission: 0.00025,
        qlib_provider_uri: marketConfig.qlibProviderUri,
        qlib_region: marketConfig.qlibRegion,
      };

      const { backtestService } = await import('../../services/backtestService');
      const response = await backtestService.runBacktest(config);

      if (response.status === 'completed') {
        finishRun(response);
      } else if (response.status === 'failed') {
        failRun(response.error_message || '回测启动失败', response.backtest_id, response.full_error);
      } else {
        stopPollingRef.current = backtestService.pollStatus(response.backtest_id, {
          onProgress: (p, status) => {
            const normalized = p <= 1 ? p * 100 : p;
            updateProgressMonotonic(normalized, status);
          },
          onComplete: (final) => finishRun(final),
          onError: (err) => failRun(err.message, response.backtest_id, (err as any).traceback)
        });
      }
    } catch (err: any) {
      failRun(err.message);
    }
  };

  const finishRun = (res: BacktestResult | QlibBacktestResult) => {
    stopSimulatedProgress();
    setResult(res);
    setProgress(100);
    setProgressMessage('回测已完成');
    setIsRunning(false);
  };

  const failRun = (msg: string, backtestId?: string, traceback?: string) => {
    stopSimulatedProgress();
    setError(msg);
    setFullTraceback(traceback || '');
    setLastBacktestId(backtestId || '');
    setIsRunning(false);
    setProgress(0);
    setProgressMessage('回测失败');
  };

  useEffect(() => {
    return () => {
      stopSimulatedProgress();
      if (stopPollingRef.current) stopPollingRef.current();
    };
  }, []);

  // 获取 Qlib 数据日期范围
  useEffect(() => {
    const fetchDataRange = async () => {
      const { backtestService } = await import('../../services/backtestService');
      const result = await backtestService.getQlibDataRange();
      if (result.exists && result.min_date && result.max_date) {
        setDataMinDate(result.min_date);
        setDataMaxDate(result.max_date);
      }
    };
    fetchDataRange();
  }, []);

  // 市场切换时重置基准和股票池
  useEffect(() => {
    setBenchmark(marketConfig.benchmark);
    setUniversePath('all');
  }, [currentMarket]);

  return (
    <motion.div
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.25 }}
      className="flex h-full bg-white overflow-hidden rounded-2xl border border-slate-200 shadow-sm"
    >
      {/* 左侧：代码编辑区 */}
      <div className="w-1/2 flex flex-col border-r border-slate-200">
        <div className="p-4 border-b border-slate-100 flex items-center justify-between bg-slate-50/50">
          <div className="flex items-center gap-2">
            <span className="w-8 h-8 rounded-xl bg-indigo-500/10 flex items-center justify-center"><Code2 className="w-4 h-4 text-indigo-600" /></span>
            <div>
              <p className="text-[11px] font-semibold text-slate-500 uppercase tracking-wider mb-0.5">Expert Mode</p>
              <span className="text-lg font-bold text-slate-800 tracking-tight">Python 策略编辑器</span>
            </div>
          </div>
          <div className="flex items-center gap-3">
            <button
              onClick={() => fileInputRef.current?.click()}
              className="text-[10px] bg-white border border-slate-200 px-3 py-1.5 rounded-xl flex items-center gap-1 hover:bg-slate-50 transition-colors"
            >
              <Upload className="w-3 h-3" /> 导入文件
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".py,.txt"
              onChange={handleImportFile}
              className="hidden"
            />
            <button
              onClick={handleOpenSaveModal}
              disabled={isSaving}
              className="text-[10px] bg-indigo-50 text-indigo-600 border border-indigo-100 px-3 py-1.5 rounded-xl flex items-center gap-1 hover:bg-indigo-100 transition-colors disabled:opacity-50"
            >
              <Cloud className="w-3 h-3" />
              保存到个人中心
            </button>
            <div className="text-[10px] text-slate-400 font-mono ml-1">ExpertMode</div>
          </div>
        </div>
        <div className="flex-1 relative">
          <Editor
            height="100%"
            defaultLanguage="python"
            theme="vs-dark"
            value={strategyCode}
            onChange={(val) => setStrategyCode(val || '')}
            options={{
              fontSize: 13,
              minimap: { enabled: false },
              scrollBeyondLastLine: false,
              automaticLayout: true,
              padding: { top: 10 }
            }}
          />
        </div>
      </div>

      {/* 右侧：结果与控制区 */}
      <div className="w-1/2 flex flex-col overflow-hidden bg-slate-50/30">
        {/* 控制面板 */}
        <div className="p-6 border-b border-slate-200 bg-white space-y-6">
          <div>
            <p className="text-[11px] font-semibold text-slate-500 uppercase tracking-wider mb-1">Execution Setup</p>
            <h3 className="text-lg font-bold text-slate-800 tracking-tight">专家回测参数</h3>
          </div>
          <div className="flex items-start gap-2 rounded-2xl border border-indigo-100 bg-indigo-50/60 px-3 py-2 text-[11px] text-indigo-700 shadow-sm">
            <span className="w-7 h-7 rounded-xl bg-indigo-500/10 flex items-center justify-center shrink-0"><Info className="w-3.5 h-3.5 text-indigo-600" /></span>
            <span>
              口径：前端显式参数优先，后端会自动补全与兼容修复；若要跨入口保持一致，请显式传入
              <code className="mx-1 rounded bg-white/70 px-1 py-0.5 font-mono text-[10px]">initial_capital</code>
              和
              <code className="mx-1 rounded bg-white/70 px-1 py-0.5 font-mono text-[10px]">deal_price</code>。
            </span>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-[10px] font-bold text-slate-400 uppercase mb-1">开始日期</label>
              <DatePicker
                value={startDate ? dayjs(startDate) : null}
                onChange={(date) => setStartDate(date ? date.format('YYYY-MM-DD') : '')}
                format="YYYY-MM-DD"
                allowClear={false}
                disabledDate={(current) => {
                  if (!current) return false;
                  const text = current.format('YYYY-MM-DD');
                  const min = dataMinDate || BACKTEST_CONFIG.QLIB.DATA_START;
                  const max = dataMaxDate || BACKTEST_CONFIG.QLIB.DATA_END;
                  return text < min || text > max;
                }}
                className="w-full qm-date-picker"
                classNames={{ popup: { root: 'qm-date-popup' } }}
                placeholder="选择开始日期"
              />
            </div>
            <div>
              <label className="block text-[10px] font-bold text-slate-400 uppercase mb-1">结束日期</label>
              <DatePicker
                value={endDate ? dayjs(endDate) : null}
                onChange={(date) => setEndDate(date ? date.format('YYYY-MM-DD') : '')}
                format="YYYY-MM-DD"
                allowClear={false}
                disabledDate={(current) => {
                  if (!current) return false;
                  const text = current.format('YYYY-MM-DD');
                  const min = dataMinDate || BACKTEST_CONFIG.QLIB.DATA_START;
                  const max = dataMaxDate || BACKTEST_CONFIG.QLIB.DATA_END;
                  return text < min || text > max;
                }}
                className="w-full qm-date-picker"
                classNames={{ popup: { root: 'qm-date-popup' } }}
                placeholder="选择结束日期"
              />
            </div>
          </div>
          
          {dataMinDate && dataMaxDate && (
            <div className="flex items-center gap-2 text-[10px] text-slate-500 bg-slate-50 px-3 py-1.5 rounded-lg">
              <CalendarRange className="w-3 h-3 text-indigo-500" />
              <span>数据有效期：</span>
              <span className="font-mono text-slate-700">{dataMinDate}</span>
              <span className="text-slate-400">~</span>
              <span className="font-mono text-slate-700">{dataMaxDate}</span>
            </div>
          )}

          <div>
            <label className="block text-[10px] font-bold text-slate-400 uppercase mb-2">股票池 (Symbols)</label>
            <div className="grid grid-cols-3 gap-2">
              {UNIVERSE_PRESETS.map((preset) => {
                const active = preset.custom
                  ? customPoolActive
                  : universePath === preset.value;
                return (
                  <button
                    key={preset.value}
                    type="button"
                    onClick={() => {
                      if (preset.custom) {
                        setCustomPoolOpen(true);
                        return;
                      }
                      setSelectedCustomPool(null);
                      setUniversePath(preset.value);
                    }}
                    className={`px-2 py-2 text-[10px] font-bold rounded-xl border transition-all flex items-center justify-center gap-1 ${
                      active
                        ? 'bg-indigo-600 text-white border-indigo-600 shadow-sm'
                        : 'bg-white text-slate-600 border-slate-200 hover:border-indigo-300 hover:text-indigo-600'
                    }`}
                  >
                    {preset.custom && <Layers className="w-3 h-3" />}
                    {preset.custom && customPoolActive && selectedCustomPool
                      ? selectedCustomPool.name
                      : preset.label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex items-center gap-4">
            <div className="flex-1">
              <label className="block text-[10px] font-bold text-slate-400 uppercase mb-1">初始资金</label>
              <input type="number" value={initialCapital} onChange={(e) => setInitialCapital(Number(e.target.value))} className="w-full px-3 py-2 bg-slate-50 border border-slate-200 rounded-xl text-xs focus:ring-1 focus:ring-indigo-500 outline-none" />
            </div>
            <button
              onClick={() => handleRun()}
              disabled={isRunning}
              className="mt-5 px-8 py-2 bg-indigo-600 text-white rounded-xl font-bold hover:shadow-lg transition-shadow flex items-center gap-2 shadow-sm disabled:opacity-50"
            >
              {isRunning ? <RefreshCw className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4 fill-current" />}
              执行代码
            </button>
          </div>

          {error && (
            <div className="p-3 bg-red-50 border border-red-100 rounded-xl flex items-center justify-between">
              <div className="flex items-center gap-2 text-red-600 text-xs font-medium truncate">
                <AlertCircle className="w-4 h-4" /> {error}
              </div>
              <button onClick={() => setShowErrorLog(true)} className="text-[10px] text-red-700 underline shrink-0">调试</button>
            </div>
          )}
        </div>

        {/* 结果显示 */}
        <div className="flex-1 overflow-y-auto p-6 custom-scrollbar">
          {isRunning ? (
            <div className="h-full flex flex-col items-center justify-center space-y-4">
              <div className="w-12 h-12 border-4 border-indigo-100 border-t-indigo-600 rounded-full animate-spin"></div>
              <div className="text-sm font-bold text-slate-500">{progressMessage} {progress.toFixed(0)}%</div>
            </div>
          ) : result ? (
            <QlibResultDisplay result={result} />
          ) : (
            <div className="h-full flex flex-col items-center justify-center text-slate-300 space-y-4">
              <BarChart3 className="w-16 h-16 opacity-10" />
              <p className="text-sm font-medium">等待代码执行结果</p>
            </div>
          )}
        </div>
      </div>
      {showErrorLog && (
        <ErrorLogModal
          error={error}
          traceback={fullTraceback}
          backtestId={lastBacktestId}
          onClose={() => setShowErrorLog(false)}
          onFixed={(repairedCode) => {
            if (repairedCode) {
              setStrategyCode(repairedCode);
            }
          }}
        />
      )}

      {/* 保存策略模态框 */}
      {showSaveModal && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-[100] p-4">
          <motion.div
            initial={{ opacity: 0, y: 8, scale: 0.98 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            transition={{ duration: 0.25 }}
            className="bg-white rounded-2xl border border-slate-200 shadow-2xl w-full max-w-md overflow-hidden"
          >
            <div className="p-6 border-b border-slate-100 flex items-center justify-between bg-indigo-50/30">
              <div className="flex items-center gap-2">
                <Cloud className="w-5 h-5 text-indigo-600" />
                <h3 className="font-bold text-slate-800">保存策略至个人中心</h3>
              </div>
              <button
                onClick={() => setShowSaveModal(false)}
                className="text-slate-400 hover:text-slate-600 transition-colors"
              >
                <RefreshCw className="w-4 h-4 rotate-45" />
              </button>
            </div>

            <div className="p-6 space-y-4">
              <div>
                <label className="block text-xs font-bold text-slate-400 uppercase mb-2">策略名称</label>
                <input
                  type="text"
                  value={saveName}
                  onChange={(e) => setSaveName(e.target.value)}
                  placeholder="请输入策略名称"
                  className="w-full px-4 py-3 bg-slate-50 border border-slate-200 rounded-xl text-sm focus:ring-2 focus:ring-indigo-500 focus:border-transparent outline-none transition-all"
                  autoFocus
                />
              </div>

              <div>
                <label className="block text-xs font-bold text-slate-400 uppercase mb-2">策略描述 (可选)</label>
              <textarea
                value={saveDescription}
                onChange={(e) => setSaveDescription(e.target.value)}
                placeholder="简单描述一下你的策略逻辑（标准口径）..."
                rows={3}
                className="w-full px-4 py-3 bg-slate-50 border border-slate-200 rounded-xl text-sm focus:ring-2 focus:ring-indigo-500 focus:border-transparent outline-none transition-all resize-none"
              />
              </div>

              <div className="pt-2 flex gap-3">
                <button
                  onClick={() => setShowSaveModal(false)}
                  className="flex-1 py-3 border border-slate-200 text-slate-600 rounded-xl font-bold hover:bg-slate-50 transition-all text-sm"
                >
                  取消
                </button>
                <button
                  onClick={handleSaveToCloud}
                  disabled={isSaving || !saveName.trim()}
                  className="flex-1 py-3 bg-indigo-600 text-white rounded-xl font-bold hover:bg-indigo-700 transition-all shadow-sm disabled:opacity-50 flex items-center justify-center gap-2 text-sm"
                >
                  {isSaving ? (
                    <RefreshCw className="w-4 h-4 animate-spin" />
                  ) : (
                    <Cloud className="w-4 h-4" />
                  )}
                  确认保存
                </button>
              </div>
            </div>
          </motion.div>
        </div>
      )}
      <StockPoolPickerModal
        open={customPoolOpen}
        onClose={() => setCustomPoolOpen(false)}
        selectedPoolId={selectedCustomPool?.pool_id}
        market={currentMarket === 'CN' ? 'CN' : undefined}
        title="专家回测股票池"
        onSelect={(pool) => {
          setSelectedCustomPool(pool);
          setUniversePath(`pool:${pool.code}`);
          setCustomPoolOpen(false);
        }}
      />
    </motion.div>
  );
};

const DEFAULT_EXPERT_CODE = `"""
QUANTMIND QLIB 策略开发规范
===================================

 口径说明：
 - 当前系统是云端 AI-IDE + 回测中心的组合，不再要求固定函数名或固定模板结构。
 - 专家模式支持 STRATEGY_CONFIG / get_strategy_config() / get_strategy_instance()。
 - 专家模式代码优先：代码中写的 topk/n_drop 等参数以代码为准，不会被前端覆盖；
   代码缺失的参数后端会自动补全。回测日期也可在代码中指定（见下），不指定默认近一年。

1. 推荐策略结构
----------------
Qlib 引擎会优先解析 STRATEGY_CONFIG 或 get_strategy_config()。

核心参数：
- class: 策略实现类名（如 RedisTopkStrategy、RedisLongShortTopkStrategy）。
- module_path: Python 模块路径。
- kwargs: 传给策略构造函数的参数：
    - signal: 通常使用 "<PRED>"，表示平台默认生产模型预测分。
    - topk: 每期选股数量。
    - n_drop: 每期调仓数量，0 表示按全量调仓处理。
    - rebalance_days: 调仓周期（交易日）。
    - max_leverage: 最大杠杆倍数。

2. 当前系统默认口径
--------------------
- 初始资金：专家模式 UI 默认 100 万；若走后端接口，请显式传入 initial_capital。
- 基准指数：默认 000300.SH。
- 成交价格：后端默认 close；若要降低前视偏差，建议显式切换为 open。
- 交易参数：topk=10、n_drop=0、rebalance_days=5 是常见默认值，代码中显式写出即以代码为准。
- 回测日期：如需固定区间，在代码中二选一写出（写出即覆盖 UI 日期）：
    BACKTEST_CONFIG = {"start_date": "2024-01-01", "end_date": "2024-12-31"}
  或：
    START_DATE = "2024-01-01"
    END_DATE = "2024-12-31"
  不写则默认近一年。

3. 推荐模板
-----------
"""

from backend.services.engine.qlib_app.utils.extended_strategies import RedisTopkStrategy


def get_strategy_config():
    """入口函数：返回策略配置字典"""
    return {
        "class": "RedisTopkStrategy",
        "module_path": "backend.services.engine.qlib_app.utils.extended_strategies",
        "kwargs": {
            "signal": "<PRED>",
            "topk": 10,
            "n_drop": 0,
            "rebalance_days": 5,
            "max_leverage": 1.0,
            "only_tradable": True,
        }
    }


STRATEGY_CONFIG = get_strategy_config()
`;
