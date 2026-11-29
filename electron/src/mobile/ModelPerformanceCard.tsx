/** 模型详情「性能指标」：对齐电脑版的 IC 评估柱状图（IC / RankIC × 训练/验证/测试），
 *  纵轴上限固定 0.25（负值/超限自动扩展）、0.05 / 0.10 参考虚线，附 IR 与使用口径。
 *  数据优先取训练 run 的 result.metrics（桌面同源），缺失回落 metadata 的三段指标；
 *  分类模型（AUC 口径）回落 AUC 三柱图。 */

import React from 'react';
import { Card } from './ui';
import { BarChart } from './charts';
import { useTrainingRunEval, type ModelDetail } from './api';

const Stat: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <div className="min-w-0 text-center">
    <div className="truncate text-[10px] text-slate-400">{label}</div>
    <div className="m-num text-[13px] font-bold text-slate-800">{value}</div>
  </div>
);

const num = (v: number | null | undefined, dg = 3): string =>
  v == null || !Number.isFinite(v) ? '—' : v.toFixed(dg);

export const ModelPerformanceCard: React.FC<{ model: ModelDetail }> = ({ model }) => {
  // 训练 run 指标（IC 评估权威来源）；未落 run 时用 metadata 三段值兜底
  const run = useTrainingRunEval(model.sourceRunId, model.scoreDirection);
  const merged = (key: 'train' | 'valid' | 'test') => {
    const fromRun = run.data?.[key];
    const fromMeta = model.splits[key];
    return {
      ic: fromRun?.ic ?? fromMeta.ic,
      rankIc: fromRun?.rankIc ?? fromMeta.rankIc,
      icir: fromRun?.icir ?? fromMeta.icir,
    };
  };
  const rows = [
    { label: '训练集', ...merged('train') },
    { label: '验证集', ...merged('valid') },
    { label: '测试集', ...merged('test') },
  ];
  const hasIc = rows.some((r) => r.ic != null || r.rankIc != null);
  const r = model.ranking;
  const hasAuc = Boolean(r && (r.valAuc != null || r.testAuc != null));

  // 纵轴：上限固定 0.25（跨模型同一把尺），负值向下取到 0.05 整数倍；超 0.25 自动扩展
  const vals = rows.flatMap((x) => [x.ic, x.rankIc]).filter((v): v is number => v != null && Number.isFinite(v));
  const dataMax = vals.length ? Math.max(...vals) : 0;
  const dataMin = vals.length ? Math.min(...vals) : 0;
  const lower = dataMin < 0 ? Math.floor(dataMin / 0.05) * 0.05 : 0;
  const upper = Math.max(0.25, Math.ceil(dataMax / 0.05) * 0.05);

  // 分类模型：AUC 三柱（值从扁平指标里取）
  const aucVal = (split: string): number | null => {
    const hit = model.metrics.find((m) => m.key === `${split} AUC`);
    if (!hit) return null;
    const v = Number(hit.value);
    return Number.isFinite(v) ? v : null;
  };

  return (
    <Card title="性能指标" extra="IC · RankIC · IR">
      {hasIc ? (
        <>
          <div className="mb-1">
            <div className="text-[11px] font-black tracking-wide text-slate-600">IC 评估</div>
            <div className="mt-0.5 text-[9px] leading-snug text-slate-400">
              训练集 / 验证集 / 测试集 · 纵轴上限固定 0.25（负值/超限自动扩展）· 虚线 0.05 / 0.10 参考
            </div>
          </div>
          {model.scoreDirection === 'reversed' ? (
            <div className="mb-1 inline-block rounded bg-amber-50 px-1.5 py-0.5 text-[9px] font-bold text-amber-600">
              反向 · 已翻正（训练 IC 为负，推理分已取反）
            </div>
          ) : null}
          <BarChart
            groups={rows.map((row) => ({
              label: row.label,
              bars: [
                { value: row.ic, color: '#6366f1', name: 'IC' },
                { value: row.rankIc, color: '#38bdf8', name: 'RankIC' },
              ],
            }))}
            height={190}
            format={(v) => v.toFixed(3)}
            signed={false}
            yMin={lower}
            yMax={upper}
            refLines={[
              { value: 0.05, color: '#f59e0b' },
              { value: 0.1, color: '#10b981' },
            ]}
          />
          <div className="mt-2 grid grid-cols-3 gap-2 border-t border-slate-100 pt-2">
            {rows.map((row) => (
              <Stat key={row.label} label={`${row.label.slice(0, 2)} IR`} value={num(row.icir, 2)} />
            ))}
          </div>
        </>
      ) : hasAuc ? (
        <>
          <div className="mb-1">
            <div className="text-[11px] font-black tracking-wide text-slate-600">AUC 评估（分类目标）</div>
            <div className="mt-0.5 text-[9px] leading-snug text-slate-400">
              训练集 / 验证集 / 测试集 · AUC 衡量分类准确度，不是选股排序能力
            </div>
          </div>
          <BarChart
            groups={[
              { label: '训练集', bars: [{ value: aucVal('训练'), color: 'var(--m-muted)' }] },
              { label: '验证集', bars: [{ value: aucVal('验证'), color: 'var(--m-muted)' }] },
              { label: '测试集', bars: [{ value: aucVal('测试'), color: 'var(--m-accent)' }] },
            ]}
            height={150}
            format={(v) => v.toFixed(3)}
            signed={false}
          />
        </>
      ) : (
        <div className="text-[12px] text-slate-500">这个模型没有落训练指标（可能是导入模型）。</div>
      )}

      <div className="mt-2 rounded-lg bg-slate-50 px-3 py-2 text-[10px] leading-relaxed text-slate-500">
        <span className="font-bold text-slate-600">怎么用：</span>
        输出是<b className="text-slate-700">截面排名分</b>（同批可比、越靠前越强），
        {model.period || 'T+—'}；跨模型 / 跨市场不可直接比较。
      </div>
    </Card>
  );
};
