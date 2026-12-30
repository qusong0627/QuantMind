import React, { useEffect, useRef } from 'react';
import * as echarts from 'echarts';
import { breadthColor, breadthTextColor, pctColor, pctTextColor } from './heat';
import { upRatioOf, type ColorMetric, type LiveIndustry, type SizeMetric } from './types';

interface Props {
  data: LiveIndustry[];
  selectedCode?: string | null;
  onSelect?: (code: string) => void;
  height?: number | string;
  sizeMetric?: SizeMetric;
  colorMetric?: ColorMetric;
}

const fmtPct = (v: number) => `${v >= 0 ? '+' : ''}${Number(v).toFixed(2)}%`;

/**
 * 行业热力矩形树图：面积 = 成交额（或成分股数），颜色 = 加权涨跌（或上涨占比）。
 * 使用纯色数据语义色块（无渐变），点击色块触发 onSelect 下钻成分股。
 */
export const IndustryTreemap: React.FC<Props> = ({
  data,
  selectedCode,
  onSelect,
  height = '100%',
  sizeMetric = 'turnover',
  colorMetric = 'pct',
}) => {
  const chartRef = useRef<HTMLDivElement>(null);
  const instanceRef = useRef<echarts.ECharts | null>(null);
  const onSelectRef = useRef(onSelect);
  onSelectRef.current = onSelect;

  useEffect(() => {
    if (!chartRef.current) return;
    if (!instanceRef.current) {
      instanceRef.current = echarts.init(chartRef.current);
      instanceRef.current.on('click', (params: any) => {
        const code = params?.data?.code;
        if (code) onSelectRef.current?.(String(code));
      });
    }
    const chart = instanceRef.current;

    const totalTurnover = data.reduce((s, x) => s + x.turnover_yi, 0);
    const sizes = data.map((item) =>
      Math.pow(sizeMetric === 'members' ? item.members : Math.max(item.turnover_yi, 0.01), 0.5),
    );
    const totalSize = sizes.reduce((s, v) => s + v, 0) || 1;

    const nodes = data.map((item, i) => {
      const ratio = upRatioOf(item);
      const fill = colorMetric === 'breadth' ? breadthColor(ratio) : pctColor(item.pct);
      const textColor = colorMetric === 'breadth' ? breadthTextColor(ratio) : pctTextColor(item.pct);
      const areaShare = sizes[i] / totalSize;
      const fontSize = areaShare >= 0.05 ? 13 : areaShare >= 0.02 ? 12 : areaShare >= 0.009 ? 11 : 10;
      return {
        name: item.name,
        code: item.code,
        value: sizes[i],
        areaShare,
        raw_turnover: item.turnover_yi,
        share: totalTurnover > 0 ? (item.turnover_yi / totalTurnover) * 100 : 0,
        members: item.members,
        covered: item.covered,
        pct: item.pct,
        ratio,
        up: item.up,
        down: item.down,
        flat: item.flat,
        leader: item.leader,
        label: { color: textColor, fontSize, fontWeight: 'bold', lineHeight: fontSize + 4 },
        itemStyle: {
          color: fill,
          borderColor: selectedCode === item.code ? '#4f46e5' : '#ffffff',
          borderWidth: selectedCode === item.code ? 2.5 : 1.5,
        },
      };
    });

    chart.setOption(
      {
        animationDurationUpdate: 400,
        tooltip: {
          trigger: 'item',
          backgroundColor: 'rgba(255,255,255,0.98)',
          borderColor: '#e2e8f0',
          borderWidth: 1,
          padding: [8, 10],
          textStyle: { color: '#1e293b', fontSize: 12 },
          extraCssText: 'border-radius:12px;box-shadow:0 4px 16px rgba(15,23,42,0.08);',
          formatter: (info: any) => {
            const d = info.data || {};
            const pct = Number(d.pct ?? 0);
            const color = pct >= 0 ? '#dc2626' : '#059669';
            const leader = d.leader
              ? `<div style="margin-top:3px;color:#64748b">领涨 <b style="color:#1e293b">${d.leader.name}</b> <span style="color:${d.leader.pct >= 0 ? '#dc2626' : '#059669'}">${fmtPct(d.leader.pct)}</span></div>`
              : '';
            return `
              <div style="font-family:system-ui,sans-serif;min-width:168px;line-height:1.55">
                <div style="font-weight:800;font-size:13px;display:flex;align-items:center;gap:6px">
                  <span>${info.name}</span>
                  <span style="font-family:monospace;font-size:10px;color:#4f46e5;background:#eef2ff;border-radius:4px;padding:0 4px">${d.code ?? ''}</span>
                </div>
                <div style="color:#64748b">加权涨跌 <b style="color:${color}">${fmtPct(pct)}</b></div>
                <div style="color:#64748b">成交额 <b style="color:#1e293b">${Number(d.raw_turnover ?? 0).toFixed(2)} 亿</b> · 占比 ${Number(d.share ?? 0).toFixed(2)}%</div>
                <div style="color:#64748b">上涨占比 <b style="color:#1e293b">${(Number(d.ratio ?? 0) * 100).toFixed(0)}%</b> · 涨 ${d.up} / 平 ${d.flat} / 跌 ${d.down}</div>
                <div style="color:#94a3b8">成分 ${d.covered}/${d.members} 只</div>
                ${leader}
              </div>`;
          },
        },
        series: [
          {
            type: 'treemap',
            top: 2,
            bottom: 2,
            left: 2,
            right: 2,
            roam: false,
            nodeClick: false,
            breadcrumb: { show: false },
            label: {
              show: true,
              position: 'inside',
              align: 'center',
              verticalAlign: 'middle',
              formatter: (params: any) => {
                const d = params.data || {};
                const share = Number(d.areaShare ?? 0);
                if (share < 0.004) return '';
                if (colorMetric === 'breadth') {
                  return `${params.name}\n${(Number(d.ratio ?? 0) * 100).toFixed(0)}%`;
                }
                return `${params.name}\n${fmtPct(Number(d.pct ?? 0))}`;
              },
            },
            itemStyle: { borderColor: '#ffffff', gapWidth: 1.5 },
            data: nodes,
          },
        ],
      },
      true,
    );

    const onResize = () => chart.resize();
    const ro = new ResizeObserver(onResize);
    ro.observe(chartRef.current);
    return () => ro.disconnect();
  }, [data, selectedCode, sizeMetric, colorMetric]);

  useEffect(() => {
    return () => {
      instanceRef.current?.dispose();
      instanceRef.current = null;
    };
  }, []);

  return <div ref={chartRef} style={{ width: '100%', height }} className="w-full" />;
};
