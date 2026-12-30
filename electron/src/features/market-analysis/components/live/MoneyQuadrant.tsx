import React, { useMemo } from 'react';
import ReactECharts from 'echarts-for-react';
import { pctColor } from './heat';
import { upRatioOf, type LiveIndustry, type SizeMetric } from './types';

interface Props {
  data: LiveIndustry[];
  selectedCode?: string | null;
  onSelect?: (code: string) => void;
  sizeMetric?: SizeMetric;
}

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;

/**
 * 资金象限图（ECharts 散点图）：
 * 横轴 = 加权涨跌，纵轴 = 成交额占比（幂次压缩），气泡大小 = 成交额或成分股数。
 */
export const MoneyQuadrant: React.FC<Props> = ({
  data,
  selectedCode,
  onSelect,
  sizeMetric = 'turnover',
}) => {
  const option = useMemo(() => {
    const totalTurnover = data.reduce((s, x) => s + x.turnover_yi, 0) || 1;
    const sizeOf = (x: LiveIndustry) => (sizeMetric === 'members' ? x.members : Math.max(x.turnover_yi, 0.01));
    const maxSize = Math.max(0.01, ...data.map(sizeOf));
    const topNames = new Set(
      [...data]
        .sort((a, b) => sizeOf(b) - sizeOf(a))
        .slice(0, 12)
        .map((x) => x.code),
    );

    const points = data.map((x) => {
      const share = (x.turnover_yi / totalTurnover) * 100;
      const yComp = Math.pow(Math.max(share, 0.01), 0.55);
      const r = 10 + Math.pow(sizeOf(x) / maxSize, 0.5) * 32;
      const selected = selectedCode === x.code;
      return {
        value: [x.pct, yComp, share, x.turnover_yi],
        name: x.name,
        code: x.code,
        raw: x,
        symbolSize: r,
        itemStyle: {
          color: pctColor(x.pct),
          opacity: selected ? 1 : 0.88,
          borderColor: selected ? '#4f46e5' : '#ffffff',
          borderWidth: selected ? 2.5 : 1.2,
        },
        label: {
          show: selected || topNames.has(x.code),
          position: 'top',
          formatter: x.name,
          fontSize: 10,
          fontWeight: selected ? 'bold' : 'normal',
          color: selected ? '#4f46e5' : '#334155',
        },
      };
    });

    return {
      animation: false,
      grid: { left: 48, right: 20, top: 24, bottom: 38 },
      tooltip: {
        trigger: 'item',
        backgroundColor: 'rgba(255,255,255,0.98)',
        borderColor: '#e2e8f0',
        borderWidth: 1,
        textStyle: { color: '#1e293b', fontSize: 12 },
        extraCssText: 'border-radius:12px;box-shadow:0 4px 16px rgba(15,23,42,0.08);',
        formatter: (params: any) => {
          const x: LiveIndustry | undefined = params?.data?.raw;
          if (!x) return '';
          const share = ((x.turnover_yi / totalTurnover) * 100).toFixed(2);
          const color = x.pct >= 0 ? '#dc2626' : '#059669';
          return `
            <div style="font-family:system-ui,sans-serif;line-height:1.55">
              <div style="font-weight:800;font-size:13px">${x.name} <span style="font-family:monospace;font-size:10px;color:#4f46e5">${x.code}</span></div>
              <div>加权涨跌：<b style="color:${color}">${fmtPct(x.pct)}</b></div>
              <div>成交额：<b>${x.turnover_yi.toFixed(2)} 亿</b>（占比 ${share}%）</div>
              <div>上涨占比：<b>${(upRatioOf(x) * 100).toFixed(0)}%</b> · 涨 ${x.up} / 跌 ${x.down}</div>
            </div>`;
        },
      },
      xAxis: {
        name: '加权涨跌幅 (%)',
        nameLocation: 'middle',
        nameGap: 24,
        nameTextStyle: { color: '#64748b', fontSize: 11 },
        type: 'value',
        axisLabel: { color: '#64748b', fontSize: 10 },
        splitLine: { lineStyle: { color: '#f1f5f9' } },
        axisLine: { lineStyle: { color: '#cbd5e1' } },
      },
      yAxis: {
        name: '成交额占比（幂次压缩）',
        nameTextStyle: { color: '#64748b', fontSize: 10 },
        type: 'value',
        axisLabel: { show: false },
        splitLine: { lineStyle: { color: '#f1f5f9' } },
        axisLine: { lineStyle: { color: '#cbd5e1' } },
      },
      series: [
        {
          type: 'scatter',
          data: points,
          markLine: {
            silent: true,
            symbol: 'none',
            lineStyle: { color: '#94a3b8', type: 'dashed', width: 1 },
            data: [{ xAxis: 0 }],
          },
        },
      ],
    };
  }, [data, selectedCode, sizeMetric]);

  const onEvents = onSelect
    ? {
        click: (params: any) => {
          const code = params?.data?.code;
          if (code) onSelect(String(code));
        },
      }
    : undefined;

  return (
    <div className="h-full w-full min-h-[380px]">
      <ReactECharts option={option} style={{ width: '100%', height: '100%' }} notMerge onEvents={onEvents} />
    </div>
  );
};
