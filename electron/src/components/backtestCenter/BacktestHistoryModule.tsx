/**
 * 回测历史模块（适配新布局）
 */

import React, { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { AnimatePresence, motion } from 'framer-motion';
import ReactECharts from 'echarts-for-react';
import {
  Activity,
  BarChart3,
  Calendar,
  DollarSign,
  Search,
  Shield,
  Target,
  TrendingDown,
  TrendingUp,
  X,
} from 'lucide-react';
import { BacktestHistory, resolveStrategyName } from '../backtest/BacktestHistory';
import { useBacktestCenterStore } from '../../stores/backtestCenterStore';
import { backtestService, type BacktestResult } from '../../services/backtestService';
import { normalizeSymbol } from '../../utils/portfolioUtils';
import { authService } from '../../features/auth/services/authService';
import { normalizeUserId } from '../../features/strategy-wizard/utils/userId';

export const BacktestHistoryModule: React.FC = () => {
  const { backtestConfig } = useBacktestCenterStore();
  const storedUser = authService.getStoredUser() as
    | { id?: string | number; user_id?: string | number }
    | null;
  const resolvedUserId = storedUser?.id ?? storedUser?.user_id;
  const userId = normalizeUserId(resolvedUserId || backtestConfig.user_id || 'default');
  const [selectedBacktest, setSelectedBacktest] = useState<BacktestResult | null>(null);

  return (
    <div className="h-full p-4">
      <motion.div
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.25 }}
        className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4"
      >
        <BacktestHistory
          userId={userId}
          onViewDetail={(backtest) => setSelectedBacktest(backtest)}
        />
      </motion.div>

      <AnimatePresence>
        {selectedBacktest && (
          <BacktestDetailModal
            key={selectedBacktest.backtest_id}
            backtest={selectedBacktest}
            onClose={() => setSelectedBacktest(null)}
          />
        )}
      </AnimatePresence>
    </div>
  );
};

// ============================================================================
// 回测详情模态框
// ============================================================================

interface BacktestDetailModalProps {
  backtest: BacktestResult;
  onClose: () => void;
}

export const BacktestDetailModal: React.FC<BacktestDetailModalProps> = ({
  backtest: summary,
  onClose,
}) => {
  const [detail, setDetail] = useState<BacktestResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState('');
  const [side, setSide] = useState('all');
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError('');
    setDetail(null);
    setPage(1);
    backtestService.getResult(summary.backtest_id, false).then((result) => {
      if (!cancelled) setDetail(result);
    }).catch(() => {
      if (!cancelled) setError('完整回测结果加载失败，请重试。');
    }).finally(() => {
      if (!cancelled) setLoading(false);
    });
    return () => { cancelled = true; };
  }, [summary.backtest_id, attempt]);
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  const backtest = detail ? { ...summary, ...detail } : summary;
  const trades = (detail?.trades || []).filter((trade) =>
    (side === 'all' || trade.action === side) &&
    (!query || normalizeSymbol(trade.symbol).toLowerCase().includes(query.trim().toLowerCase()) || trade.date.includes(query.trim()))
  );
  const pageCount = Math.max(1, Math.ceil(trades.length / 20));
  const currentPage = Math.min(page, pageCount);
  const number = (value: number | undefined, digits = 2) =>
    typeof value === 'number' && Number.isFinite(value)
      ? value.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits }) : '—';
  const config = (backtest as BacktestResult & { config?: Record<string, unknown> }).config || {};
  const strategyName = resolveStrategyName(backtest);
  const detailStartDate = String(backtest.start_date || config.start_date || '-');
  const detailEndDate = String(backtest.end_date || config.end_date || '-');

  const formatMoneyAxisLabel = (value: number) => {
    if (!Number.isFinite(value)) return '0.00';
    const abs = Math.abs(value);
    if (abs >= 100000000) return `${(value / 100000000).toFixed(2)}亿`;
    if (abs >= 10000) return `${(value / 10000).toFixed(2)}万`;
    return value.toFixed(2);
  };

  const formatMoneyTooltip = (value: number) => {
    if (!Number.isFinite(value)) return '¥0.00';
    return `¥${value.toLocaleString('zh-CN', {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })}`;
  };

  const totalReturn = backtest.total_return || 0;
  const annualReturn = backtest.annual_return || 0;
  const equityValues = backtest.equity_curve?.map((d) => d.value) || [];
  const latestEquity = equityValues.length > 0 ? equityValues[equityValues.length - 1] : undefined;
  const drawdownValues =
    backtest.drawdown_curve?.map(
      (d: { value?: number; drawdown?: number }) => d.value ?? d.drawdown ?? 0
    ) || [];
  const maxDrawdownPoint = drawdownValues.length > 0 ? Math.max(...drawdownValues) : 0;

  const metrics = [
    {
      label: '总收益率',
      value: `${(totalReturn * 100).toFixed(2)}%`,
      icon: TrendingUp,
      valueColor: totalReturn > 0 ? 'text-red-600' : totalReturn < 0 ? 'text-emerald-600' : 'text-slate-700',
      badgeClass: totalReturn > 0 ? 'bg-red-50 border-red-200/70 text-red-600' : totalReturn < 0 ? 'bg-emerald-50 border-emerald-200/70 text-emerald-600' : 'bg-slate-100 border-slate-200/70 text-slate-600',
    },
    {
      label: '年化收益',
      value: `${(annualReturn * 100).toFixed(2)}%`,
      icon: Activity,
      valueColor: annualReturn > 0 ? 'text-red-600' : annualReturn < 0 ? 'text-emerald-600' : 'text-slate-700',
      badgeClass: annualReturn > 0 ? 'bg-red-50 border-red-200/70 text-red-600' : annualReturn < 0 ? 'bg-emerald-50 border-emerald-200/70 text-emerald-600' : 'bg-slate-100 border-slate-200/70 text-slate-600',
    },
    {
      label: '夏普比率',
      value: (backtest.sharpe_ratio || 0).toFixed(2),
      icon: Shield,
      valueColor: 'text-amber-600',
      badgeClass: 'bg-amber-50 border-amber-200/70 text-amber-600',
    },
    {
      label: '最大回撤',
      value: `${((backtest.max_drawdown || 0) * 100).toFixed(2)}%`,
      icon: TrendingDown,
      valueColor: 'text-emerald-600',
      badgeClass: 'bg-emerald-50 border-emerald-200/70 text-emerald-600',
    },
    {
      label: '胜率',
      value: `${((backtest.win_rate || 0) * 100).toFixed(2)}%`,
      icon: Target,
      valueColor: 'text-red-600',
      badgeClass: 'bg-red-50 border-red-200/70 text-red-600',
    },
    {
      label: '盈亏比',
      value: (backtest.profit_factor || 0).toFixed(2),
      icon: DollarSign,
      valueColor: 'text-slate-800',
      badgeClass: 'bg-slate-100 border-slate-200/70 text-slate-600',
    },
  ];

  const sharedChartGrid = {
    left: 78,
    right: 24,
    top: 18,
    bottom: 28,
    containLabel: false,
  };

  const sharedTooltipBase = {
    trigger: 'axis' as const,
    backgroundColor: '#ffffff',
    borderColor: '#e2e8f0',
    borderWidth: 1,
    padding: [8, 12],
    textStyle: { color: '#1e293b', fontSize: 12 },
    axisPointer: {
      type: 'line' as const,
      lineStyle: { color: '#94a3b8', type: 'dashed' as const, width: 1 },
    },
    extraCssText: 'border-radius: 10px; box-shadow: 0 8px 24px -8px rgba(15, 23, 42, 0.18);',
  };

  const equityCurveOption = {
    backgroundColor: 'transparent',
    tooltip: {
      ...sharedTooltipBase,
      valueFormatter: (value: number) => formatMoneyTooltip(Number(value)),
    },
    grid: sharedChartGrid,
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: backtest.equity_curve?.map((d) => d.date) || [],
      axisLabel: { color: '#64748b', fontSize: 11, margin: 12, hideOverlap: true },
      axisLine: { lineStyle: { color: '#e2e8f0' } },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      scale: true,
      axisLabel: {
        color: '#64748b',
        fontSize: 11,
        margin: 12,
        formatter: (value: number) => formatMoneyAxisLabel(value),
      },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } },
    },
    series: [
      {
        name: '权益',
        type: 'line',
        data: equityValues,
        smooth: true,
        showSymbol: false,
        symbol: 'circle',
        symbolSize: 6,
        itemStyle: { color: '#ef4444', borderColor: '#ffffff', borderWidth: 2 },
        lineStyle: { width: 2, color: '#ef4444' },
        areaStyle: { color: 'rgba(239, 68, 68, 0.08)' },
      },
    ],
  };

  const drawdownOption = {
    backgroundColor: 'transparent',
    tooltip: {
      ...sharedTooltipBase,
      valueFormatter: (value: number) => `${(Number(value) * 100).toFixed(2)}%`,
    },
    grid: sharedChartGrid,
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: backtest.drawdown_curve?.map((d) => d.date) || [],
      axisLabel: { color: '#64748b', fontSize: 11, margin: 12, hideOverlap: true },
      axisLine: { lineStyle: { color: '#e2e8f0' } },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      max: maxDrawdownPoint <= 0 ? 0 : undefined,
      axisLabel: {
        color: '#64748b',
        fontSize: 11,
        margin: 12,
        formatter: (value: number) => `${(value * 100).toFixed(2)}%`,
      },
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } },
    },
    series: [
      {
        name: '回撤',
        type: 'line',
        data: drawdownValues,
        smooth: true,
        showSymbol: false,
        symbol: 'circle',
        symbolSize: 6,
        itemStyle: { color: '#10b981', borderColor: '#ffffff', borderWidth: 2 },
        lineStyle: { width: 2, color: '#10b981' },
        areaStyle: { color: 'rgba(16, 185, 129, 0.10)' },
      },
    ],
  };

  const tradeColumns = ['交易日期', '股票代码', '方向', '成交价', '数量', '成交金额', '交易费用'];

  const modalContent = (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.18 }}
      className="fixed inset-0 z-[1200] flex items-center justify-center bg-slate-900/45 backdrop-blur-[3px] px-6 py-12"
      onClick={onClose}
    >
      <motion.div
        role="dialog"
        aria-modal="true"
        aria-label="回测详情"
        initial={{ opacity: 0, scale: 0.96, y: 10 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        exit={{ opacity: 0, scale: 0.96, y: 10 }}
        transition={{ duration: 0.2, ease: 'easeOut' }}
        onClick={(e) => e.stopPropagation()}
        className="flex flex-col w-full max-w-5xl max-h-[min(86vh,calc(100vh-96px))] bg-[#f6f8fa] rounded-[24px] border border-white/90 shadow-[0_24px_64px_-24px_rgba(15,23,42,0.35)] overflow-hidden"
      >
        {/* 固定头部，避免 sticky 破坏弹窗圆角 */}
        <header className="shrink-0 bg-white border-b border-slate-200/70 px-6 py-4 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3.5 min-w-0">
            <div className="w-10 h-10 rounded-xl bg-[#f2f2f7] border border-slate-200/70 flex items-center justify-center shrink-0">
              <BarChart3 className="w-5 h-5 text-[#007aff]" />
            </div>
            <div className="min-w-0">
              <p className="text-[11px] font-semibold text-slate-400 uppercase tracking-[0.18em] leading-none mb-1.5">
                Backtest Detail
              </p>
              <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
                <h2 className="text-lg font-bold text-slate-800 tracking-tight leading-none">
                  回测详情
                </h2>
                <span className="h-3.5 w-px bg-slate-200 hidden sm:inline-block" aria-hidden="true" />
                <p className="text-sm text-slate-500 truncate">
                  {strategyName} | {detailStartDate} ~ {detailEndDate}
                </p>
              </div>
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭回测详情"
            onClick={onClose}
            className="w-9 h-9 shrink-0 flex items-center justify-center rounded-xl border border-slate-200/70 bg-white text-slate-500 hover:bg-slate-50 hover:text-slate-700 hover:border-slate-300 transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </header>

        {/* 可滚动内容区：所有区块严格等宽居中对齐 */}
        <div className="flex-1 min-h-0 overflow-y-auto custom-scrollbar bg-[#f4f6f8] p-6 space-y-5">
          {loading && (
            <div
              role="status"
              className="w-full rounded-xl border border-slate-200/70 bg-[#f2f2f7] px-4 py-3 text-sm text-[#007aff] flex items-center justify-center gap-2"
            >
              <span className="w-2 h-2 rounded-full bg-[#007aff] animate-pulse" aria-hidden="true" />
              正在加载收益曲线和成交记录…
            </div>
          )}
          {error && (
            <div
              role="alert"
              className="w-full rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-center justify-center gap-3"
            >
              <span>{error}</span>
              <button
                type="button"
                onClick={() => setAttempt((n) => n + 1)}
                className="rounded-lg border border-red-200 bg-white px-3 py-1 text-xs font-medium text-red-700 hover:bg-red-50 transition-colors"
              >
                重新加载
              </button>
            </div>
          )}

          {/* 6 项核心指标卡片（3×2 等宽居中） */}
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4 w-full">
            {metrics.map((metric) => (
              <div
                key={metric.label}
                className="w-full bg-white rounded-2xl border border-slate-200/80 shadow-sm px-5 py-4 flex flex-col justify-between transition-colors hover:border-slate-300/80"
              >
                <div className="w-full flex items-center justify-between gap-2 mb-3">
                  <span
                    className={`w-7 h-7 rounded-lg border flex items-center justify-center shrink-0 ${metric.badgeClass}`}
                  >
                    <metric.icon className="w-3.5 h-3.5" />
                  </span>
                  <span className="text-xs font-medium text-slate-500 text-right">{metric.label}</span>
                </div>
                <div className={`w-full text-center text-[26px] font-bold tracking-tight leading-tight tabular-nums ${metric.valueColor}`}>
                  {metric.value}
                </div>
              </div>
            ))}
          </div>

          {detail?.equity_curve && detail.equity_curve.length > 0 && (
            <section className="w-full bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5">
              <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
                <div className="flex items-center gap-2.5">
                  <span className="w-1 h-4 rounded-full bg-red-500" aria-hidden="true" />
                  <h3 className="text-base font-bold text-slate-800 tracking-tight">收益曲线（账户权益）</h3>
                </div>
                <div className="flex items-center gap-2 text-xs">
                  {typeof latestEquity === 'number' && (
                    <span className="rounded-md bg-slate-100 border border-slate-200/70 px-2.5 py-1 text-slate-600 tabular-nums">
                      期末权益 {formatMoneyTooltip(latestEquity)}
                    </span>
                  )}
                  <span className="rounded-md bg-slate-50 border border-slate-200/70 px-2.5 py-1 text-slate-500 tabular-nums">
                    {detail.equity_curve.length} 个交易日
                  </span>
                </div>
              </div>
              <ReactECharts option={equityCurveOption} style={{ height: '270px', width: '100%' }} notMerge />
            </section>
          )}

          {detail?.drawdown_curve && detail.drawdown_curve.length > 0 && (
            <section className="w-full bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5">
              <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
                <div className="flex items-center gap-2.5">
                  <span className="w-1 h-4 rounded-full bg-emerald-500" aria-hidden="true" />
                  <h3 className="text-base font-bold text-slate-800 tracking-tight">回撤曲线</h3>
                </div>
                <span className="rounded-md bg-emerald-50 border border-emerald-200/70 px-2.5 py-1 text-xs font-medium text-emerald-700 tabular-nums">
                  最大回撤 {((backtest.max_drawdown || 0) * 100).toFixed(2)}%
                </span>
              </div>
              <ReactECharts option={drawdownOption} style={{ height: '250px', width: '100%' }} notMerge />
            </section>
          )}

          {detail && (
            <section className="w-full bg-white rounded-2xl border border-slate-200/80 shadow-sm p-5">
              {!detail.equity_curve?.length && (
                <p className="text-center text-sm text-slate-500 mb-4 rounded-xl bg-slate-50 border border-slate-200/70 py-3">
                  此记录未保存权益曲线。
                </p>
              )}
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
                <div className="flex items-center gap-2.5">
                  <span className="w-1 h-4 rounded-full bg-[#007aff]" aria-hidden="true" />
                  <h3 className="text-base font-bold text-slate-800 tracking-tight">
                    成交记录 · {detail.trades?.length || 0} 笔
                  </h3>
                </div>
                <div className="flex items-center gap-2.5 w-full sm:w-auto">
                  <div className="relative flex-1 sm:w-60">
                    <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                    <input
                      aria-label="搜索成交记录"
                      placeholder="股票代码或交易日期"
                      value={query}
                      onChange={(e) => {
                        setQuery(e.target.value);
                        setPage(1);
                      }}
                      className="w-full h-9 rounded-lg border border-slate-200 bg-slate-50/70 pl-9 pr-3 text-sm text-slate-700 placeholder:text-slate-400 focus:bg-white focus:border-[#007aff]/40 focus:outline-none focus:ring-2 focus:ring-[#007aff]/15 transition-colors"
                    />
                  </div>
                  <select
                    aria-label="成交方向"
                    value={side}
                    onChange={(e) => {
                      setSide(e.target.value);
                      setPage(1);
                    }}
                    className="h-9 rounded-lg border border-slate-200 bg-slate-50/70 px-3 text-sm text-slate-700 focus:bg-white focus:border-[#007aff]/40 focus:outline-none focus:ring-2 focus:ring-[#007aff]/15 transition-colors"
                  >
                    <option value="all">全部买卖</option>
                    <option value="buy">买入</option>
                    <option value="sell">卖出</option>
                  </select>
                </div>
              </div>

              <div className="w-full rounded-xl border border-slate-200/80 overflow-x-auto bg-white">
                <table className="w-full table-fixed min-w-[680px] text-sm border-collapse">
                  <colgroup>
                    {tradeColumns.map((label) => (
                      <col key={label} style={{ width: `${100 / tradeColumns.length}%` }} />
                    ))}
                  </colgroup>
                  <thead>
                    <tr className="bg-slate-50/90 border-b border-slate-200/80">
                      {tradeColumns.map((label) => (
                        <th
                          key={label}
                          className="py-3 px-2 text-center text-xs font-semibold text-slate-500 whitespace-nowrap"
                        >
                          {label}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {trades.slice((currentPage - 1) * 20, currentPage * 20).map((trade, index) => (
                      <tr
                        key={`${currentPage}-${index}`}
                        className="hover:bg-slate-50/80 transition-colors"
                      >
                        <td className="py-2.5 px-2 text-center text-slate-600 tabular-nums whitespace-nowrap">
                          {trade.date}
                        </td>
                        <td className="py-2.5 px-2 text-center font-medium text-slate-800 tabular-nums whitespace-nowrap">
                          {normalizeSymbol(trade.symbol)}
                        </td>
                        <td className="py-2.5 px-2 text-center whitespace-nowrap">
                          <span
                            className={`inline-flex items-center justify-center rounded-md border px-2 py-0.5 text-xs font-medium ${
                              trade.action === 'buy'
                                ? 'bg-red-50 text-red-700 border-red-200/70'
                                : trade.action === 'sell'
                                  ? 'bg-emerald-50 text-emerald-700 border-emerald-200/70'
                                  : 'bg-slate-100 text-slate-600 border-slate-200/70'
                            }`}
                          >
                            {trade.action === 'buy' ? '买入' : trade.action === 'sell' ? '卖出' : trade.action}
                          </span>
                        </td>
                        <td className="py-2.5 px-2 text-center text-slate-700 tabular-nums whitespace-nowrap">
                          {number(trade.price, 4)}
                        </td>
                        <td className="py-2.5 px-2 text-center text-slate-700 tabular-nums whitespace-nowrap">
                          {number(trade.quantity)}
                        </td>
                        <td className="py-2.5 px-2 text-center text-slate-700 tabular-nums whitespace-nowrap">
                          {number(trade.amount ?? trade.totalAmount)}
                        </td>
                        <td className="py-2.5 px-2 text-center text-slate-500 tabular-nums whitespace-nowrap">
                          {number(trade.commission)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!trades.length && (
                  <div className="py-10 text-center text-sm text-slate-400">
                    {detail.trades?.length ? '没有符合筛选条件的成交。' : '此记录没有已保存的成交明细。'}
                  </div>
                )}
              </div>

              <div className="mt-4 pt-4 border-t border-slate-100 flex flex-wrap items-center justify-between gap-3">
                <span className="inline-flex items-center gap-1.5 text-xs text-slate-500 tabular-nums">
                  <Calendar className="w-3.5 h-3.5 text-slate-400" />
                  共 {trades.length} 笔 · 第 {currentPage} / {pageCount} 页
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={currentPage <= 1}
                    onClick={() => setPage(currentPage - 1)}
                    className="rounded-lg border border-slate-200 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50 hover:border-slate-300 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                  >
                    上一页
                  </button>
                  <button
                    type="button"
                    disabled={currentPage >= pageCount}
                    onClick={() => setPage(currentPage + 1)}
                    className="rounded-lg border border-slate-200 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-600 hover:bg-slate-50 hover:border-slate-300 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                  >
                    下一页
                  </button>
                </div>
              </div>
            </section>
          )}
        </div>
      </motion.div>
    </motion.div>
  );

  return typeof document !== 'undefined'
    ? createPortal(modalContent, document.body)
    : modalContent;
};
