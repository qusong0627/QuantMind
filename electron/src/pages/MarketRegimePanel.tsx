import React, { useEffect, useMemo, useState } from 'react';
import { Spin, Collapse, Empty } from 'antd';
import { TrendingUp, Info, Calendar, ChevronDown, ChevronUp } from 'lucide-react';
import { clsx } from 'clsx';
import ReactECharts from 'echarts-for-react';
import { modelTrainingService } from '../services/modelTrainingService';

interface MarketRegimePoint {
  trade_date: string;
  avg_score: number;
  median_score: number;
  count: number;
}

interface MarketRegimeResponse {
  series?: MarketRegimePoint[];
  current?: MarketRegimePoint | null;
}

export interface MarketRegimePanelProps {
  modelId: string;
  /** 紧凑模式（用于推理中心排行榜上方：仅展示曲线卡，避免与顶部指标卡重复） */
  compact?: boolean;
  /** 外部刷新触发键（例如推理完成后传入新的 run_id 自动重新拉取） */
  refreshKey?: string | number | null;
}

export const MarketRegimePanel: React.FC<MarketRegimePanelProps> = ({
  modelId,
  compact = false,
  refreshKey,
}) => {
  const [loading, setLoading] = useState(true);
  const [data, setData] = useState<MarketRegimeResponse | null>(null);
  const [collapsed, setCollapsed] = useState(false);

  useEffect(() => {
    if (!modelId) return;
    let cancelled = false;
    setLoading(true);
    modelTrainingService
      .getMarketRegime(modelId, 90)
      .then((res) => {
        if (!cancelled) setData(res as MarketRegimeResponse);
      })
      .catch(() => {
        if (!cancelled) setData({ series: [] });
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [modelId, refreshKey]);

  const series: MarketRegimePoint[] = data?.series ?? [];
  const current = data?.current ?? null;
  const currentScore = Number(current?.avg_score ?? 0);

  const option = useMemo(() => {
    if (!series.length) return null;
    const dates = series.map((s) => s.trade_date);
    const vals = series.map((s) => Number(s.avg_score));
    const dataMax = Math.max(...vals);
    const dataMin = Math.min(...vals);

    // 动态计算 0 轴位置：0 轴最浅（0%），正值柔和红 / 负值柔和绿，最高透明度 9%
    let areaColorStops: Array<{ offset: number; color: string }>;
    let lineColorStops: Array<{ offset: number; color: string }>;
    if (dataMax > 0 && dataMin < 0) {
      const zeroOffset = Math.max(0.05, Math.min(0.95, dataMax / (dataMax - dataMin)));
      const upperMid = Math.max(0.02, zeroOffset * 0.55);
      const lowerMid = Math.min(0.98, zeroOffset + (1 - zeroOffset) * 0.45);
      const blendUp = Math.max(0.02, zeroOffset - 0.06);
      const blendDown = Math.min(0.98, zeroOffset + 0.06);
      areaColorStops = [
        { offset: 0, color: 'rgba(239, 68, 68, 0.09)' },
        { offset: upperMid, color: 'rgba(239, 68, 68, 0.03)' },
        { offset: zeroOffset, color: 'rgba(239, 68, 68, 0.00)' },
        { offset: zeroOffset, color: 'rgba(16, 185, 129, 0.00)' },
        { offset: lowerMid, color: 'rgba(16, 185, 129, 0.03)' },
        { offset: 1, color: 'rgba(16, 185, 129, 0.09)' },
      ];
      lineColorStops = [
        { offset: 0, color: '#ef4444' },
        { offset: blendUp, color: '#f87171' },
        { offset: zeroOffset, color: '#94a3b8' },
        { offset: blendDown, color: '#34d399' },
        { offset: 1, color: '#10b981' },
      ];
    } else if (dataMin >= 0) {
      areaColorStops = [
        { offset: 0, color: 'rgba(239, 68, 68, 0.09)' },
        { offset: 0.55, color: 'rgba(239, 68, 68, 0.03)' },
        { offset: 1, color: 'rgba(239, 68, 68, 0.00)' },
      ];
      lineColorStops = [
        { offset: 0, color: '#ef4444' },
        { offset: 1, color: '#f87171' },
      ];
    } else {
      areaColorStops = [
        { offset: 0, color: 'rgba(16, 185, 129, 0.00)' },
        { offset: 0.45, color: 'rgba(16, 185, 129, 0.03)' },
        { offset: 1, color: 'rgba(16, 185, 129, 0.09)' },
      ];
      lineColorStops = [
        { offset: 0, color: '#34d399' },
        { offset: 1, color: '#10b981' },
      ];
    }

    return {
      tooltip: {
        trigger: 'axis',
        backgroundColor: 'rgba(255, 255, 255, 0.96)',
        borderColor: '#e2e8f0',
        borderWidth: 1,
        padding: [10, 14],
        extraCssText:
          'border-radius: 12px; box-shadow: 0 8px 24px -8px rgba(15, 23, 42, 0.12);',
        textStyle: { color: '#334155', fontSize: 12 },
        axisPointer: {
          lineStyle: { color: '#cbd5e1', type: 'dashed', width: 1 },
        },
        formatter: (ps: Array<{ dataIndex: number }>) => {
          const p = ps[0];
          const row = series[p.dataIndex];
          const val = Number(row.avg_score);
          const dotColor = val >= 0 ? '#ef4444' : '#10b981';
          return `<div style="display:flex;align-items:center;gap:6px;font-weight:700;color:#1e293b;margin-bottom:4px;"><span style="display:inline-block;width:8px;height:8px;border-radius:9999px;background:${dotColor};"></span>${row.trade_date}</div><div style="font-family:ui-monospace,monospace;font-size:12px;color:#475569;">均值 <b style="color:${dotColor}">${val.toFixed(4)}</b> · 中位数 ${Number(row.median_score).toFixed(4)} · 样本 ${row.count}</div>`;
        },
      },
      grid: { left: 52, right: 18, top: 24, bottom: 28 },
      xAxis: {
        type: 'category',
        data: dates,
        boundaryGap: false,
        axisLine: { lineStyle: { color: '#e2e8f0' } },
        axisLabel: { fontSize: 10, color: '#64748b' },
      },
      yAxis: {
        type: 'value',
        axisLabel: { fontSize: 10, color: '#64748b', formatter: (v: number) => v.toFixed(3) },
        splitLine: { lineStyle: { color: '#f1f5f9' } },
      },
      series: [
        {
          type: 'line',
          data: vals,
          smooth: true,
          showSymbol: false,
          symbol: 'circle',
          symbolSize: 5,
          itemStyle: {
            color: (params: { value?: number }) =>
              Number(params.value ?? 0) >= 0 ? '#ef4444' : '#10b981',
          },
          lineStyle: {
            width: 1.5,
            color: {
              type: 'linear',
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: lineColorStops,
            },
          },
          emphasis: {
            scale: true,
            itemStyle: {
              borderColor: '#ffffff',
              borderWidth: 1.5,
            },
          },
          markLine: {
            silent: true,
            symbol: ['none', 'none'],
            label: { show: false },
            lineStyle: { color: '#cbd5e1', type: 'dashed', width: 1 },
            data: [{ yAxis: 0 }],
          },
          areaStyle: {
            origin: 'auto',
            color: {
              type: 'linear',
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: areaColorStops,
            },
          },
        },
      ],
    };
  }, [series]);

  if (compact) {
    return (
      <section className="shrink-0 rounded-[22px] border border-slate-200/80 bg-white px-5 py-4 shadow-sm">
        <div
          className={clsx(
            'flex flex-wrap items-center justify-between gap-2',
            !collapsed && 'mb-3 border-b border-slate-100 pb-3'
          )}
        >
          <div className="flex flex-wrap items-center gap-2.5">
            <div>
              <div className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-slate-400">
                Market regime
              </div>
              <div className="flex flex-wrap items-center gap-2 text-sm font-black tracking-tight text-slate-800">
                <span>大盘分析 · 全市场均分时序</span>
                {current && (
                  <span
                    className={clsx(
                      'rounded-md border px-2 py-0.5 font-mono text-[11px] font-bold',
                      currentScore >= 0
                        ? 'border-red-200 bg-red-50 text-red-700'
                        : 'border-emerald-200 bg-emerald-50 text-emerald-700'
                    )}
                  >
                    最新 {currentScore.toFixed(4)}
                  </span>
                )}
                {current?.trade_date && (
                  <span className="hidden font-mono text-[11px] font-medium text-slate-400 sm:inline">
                    {current.trade_date} · {current.count} 只
                  </span>
                )}
              </div>
              <div className="mt-0.5 flex items-center gap-1 text-[11px] font-medium text-slate-400">
                <Info size={11} className="shrink-0 text-slate-400" />
                <span>不同模型算法不同，分数仅供参考</span>
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2.5">
            <div className="hidden items-center gap-2 text-[10px] font-bold text-slate-400 sm:flex">
              <span className="inline-flex items-center gap-1 text-emerald-700">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                负分
              </span>
              <span className="inline-flex items-center gap-1 text-red-700">
                <span className="h-1.5 w-1.5 rounded-full bg-red-500" />
                正分
              </span>
            </div>
            <span className="rounded-md border border-indigo-100 bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-bold text-indigo-600">
              近 90 交易日
            </span>
            <button
              type="button"
              onClick={() => setCollapsed((v) => !v)}
              className="flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1 text-[11px] font-semibold text-slate-600 transition-colors hover:border-indigo-200 hover:bg-indigo-50 hover:text-indigo-600"
            >
              {collapsed ? (
                <>
                  展开 <ChevronDown size={13} />
                </>
              ) : (
                <>
                  收起 <ChevronUp size={13} />
                </>
              )}
            </button>
          </div>
        </div>

        {!collapsed &&
          (loading ? (
            <div className="flex h-[200px] items-center justify-center">
              <Spin size="small" />
            </div>
          ) : !series.length ? (
            <div className="flex h-[160px] items-center justify-center">
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={<span className="text-xs text-slate-400">暂无推理均分时序</span>}
              />
            </div>
          ) : (
            option && <ReactECharts option={option} notMerge style={{ height: 210 }} />
          ))}
      </section>
    );
  }

  if (loading) {
    return (
      <div className="flex justify-center rounded-[22px] border border-slate-200/80 bg-white py-16 shadow-sm">
        <Spin />
      </div>
    );
  }
  if (!series.length) {
    return (
      <div className="rounded-[22px] border border-slate-200/80 bg-white py-14 shadow-sm">
        <Empty description={<span className="text-xs text-slate-400">暂无推理均分时序</span>} />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* 口径说明 */}
      <section className="rounded-[22px] border border-slate-200/80 bg-white px-4 py-1 shadow-sm">
        <Collapse
          ghost
          items={[
            {
              key: 'explain',
              label: (
                <span className="flex items-center gap-1.5 text-xs font-black text-slate-800">
                  <Info size={13} className="text-indigo-600" />
                  口径说明
                </span>
              ),
              children: (
                <div className="space-y-1 text-xs leading-relaxed text-slate-500">
                  <div>均分 = 当日全市场 `pred / fusion_score` 均值（与个股终端一致，回退读 `pred.parquet`）。</div>
                  <div>仅展示最近 90 交易日，曲线反映模型对全市场整体的平均打分走势。</div>
                </div>
              ),
            },
          ]}
        />
      </section>

      {/* 二联指标卡 */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div className="rounded-[20px] border border-slate-200/80 bg-white px-5 py-4 shadow-sm">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-bold text-slate-500">最新全市场均分</span>
            <TrendingUp size={14} className="text-indigo-600" />
          </div>
          <div
            className={clsx(
              'mt-2 text-center font-mono text-2xl font-black tracking-tight',
              currentScore >= 0 ? 'text-red-600' : 'text-emerald-600'
            )}
          >
            {currentScore.toFixed(4)}
          </div>
          <div className="mt-1.5 text-center font-mono text-[11px] text-slate-400">
            {current?.trade_date || '—'} · 全市场 {current?.count ?? 0} 只
          </div>
        </div>

        <div className="rounded-[20px] border border-slate-200/80 bg-white px-5 py-4 shadow-sm">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-bold text-slate-500">覆盖样本周期</span>
            <Calendar size={14} className="text-indigo-600" />
          </div>
          <div className="mt-2 text-center font-mono text-2xl font-black tracking-tight text-slate-800">
            {series.length} 日
          </div>
          <div className="mt-1.5 text-center font-mono text-[11px] text-slate-400">
            {series[0]?.trade_date} ~ {series[series.length - 1]?.trade_date}
          </div>
        </div>
      </div>

      {/* 时序曲线卡 */}
      <section className="rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
        <div className="mb-3 flex items-center justify-between border-b border-slate-100 pb-3">
          <div>
            <div className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-slate-400">
              Market regime
            </div>
            <div className="text-sm font-black tracking-tight text-slate-800">全市场均分时序</div>
            <div className="mt-0.5 flex items-center gap-1 text-[11px] font-medium text-slate-400">
              <Info size={11} className="shrink-0 text-slate-400" />
              <span>不同模型算法不同，分数仅供参考</span>
            </div>
          </div>
          <div className="flex items-center gap-3">
            <div className="hidden items-center gap-2 text-[10px] font-bold text-slate-400 sm:flex">
              <span className="inline-flex items-center gap-1 text-emerald-700">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                负分
              </span>
              <span className="inline-flex items-center gap-1 text-red-700">
                <span className="h-1.5 w-1.5 rounded-full bg-red-500" />
                正分
              </span>
            </div>
            <span className="rounded-md border border-indigo-100 bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-bold text-indigo-600">
              近 90 交易日
            </span>
          </div>
        </div>
        {option && <ReactECharts option={option} notMerge style={{ height: 320 }} />}
      </section>
    </div>
  );
};

export default MarketRegimePanel;
