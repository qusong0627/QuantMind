import React, { useMemo, useState, useEffect, useCallback } from 'react';
import { Button, Card, Tag, Typography, Empty, Spin, Progress, Divider, Input, InputNumber, Modal, Tabs, DatePicker, Table, Drawer, Badge, Tooltip, Collapse, Select, Pagination, message, Space, Alert } from 'antd';
import { clsx } from 'clsx';
import dayjs from 'dayjs';
import {
  Layers, Star, RefreshCw, Search, Code, Calendar,
  History, Archive, Brain, CheckCircle2, Clock, XCircle, Trash2,
  ChevronRight, Play, Cpu, TrendingUp, Download, ChevronDown,
  ChevronUp, Shield, Zap, Activity, ListFilter, BarChart3, Info, AlertCircle,
} from 'lucide-react';
import {
  UserModelRecord,
  ModelTrainingRunStatus,
  RollingRetrainPreview,
  RollingRetrainWindow,
  RollingParamSet,
  InferenceRunRecord,
  InferencePrecheckResult,
  InferenceRankingResult,
  InferenceRankingItem,
  LatestInferenceRunInfo,
  ModelShapSummaryResponse,
  ModelShapSummaryItem, modelTrainingService,
} from '../services/modelTrainingService';
import {
  calcTimeSplitStats,
  extractModelType,
  extractTimePeriods,
  formatTrendLabel,
  getMeta,
  getMetrics,
  getStatusConfig,
  isSystemModel,
  modelDisplayName,
  resolveMetricNumber,
} from './modelRegistryUtils';
import { StockMiniTerminalModal } from '../features/inference-center/components/StockMiniTerminalModal';
import { InferenceBackfillBar } from '../features/inference-center/components/InferenceBackfillBar';
import { MarketRegimePanel } from './MarketRegimePanel';
const { Text } = Typography;

const MARKET_LABELS: Record<string, string> = {
  CN: 'A股',
  HK: '港股',
  US: '美股',
  CRYPTO: '区块链',
  FUTURES: '期货',
};

const formatPanelDateTime = (raw?: string | null, fallback = '—') => {
  const value = String(raw || '').trim();
  if (!value) return fallback;
  const parsed = dayjs(value);
  if (parsed.isValid()) return parsed.format('YYYY-MM-DD HH:mm');
  const native = new Date(value);
  if (!Number.isNaN(native.getTime())) {
    return dayjs(native).format('YYYY-MM-DD HH:mm');
  }
  return fallback;
};

/** WFA 诊断解读：基于 IC 均值/标准差/正窗占比/ICIR 组合判断，输出可读结论 */
export const WfaInterpretation: React.FC<{ wfa: any }> = ({ wfa }) => {
  if (!wfa || !wfa.enabled) return null;
  const icMean = Number(wfa.ic_mean);
  const icStd = Number(wfa.ic_std);
  const positiveRate = Number(wfa.positive_rate);
  const icir = Number(wfa.overall_icir);
  const hasIcir = Number.isFinite(icir) && !Number.isNaN(icir);

  // 逐维度判断
  const checks: Array<{ label: string; ok: boolean; text: string }> = [];
  // 1. IC 方向与强度
  if (icMean >= 0.05) checks.push({ label: 'IC 强度', ok: true, text: `IC均值 ${icMean.toFixed(4)} ≥ 0.05，信号强度良好` });
  else if (icMean >= 0) checks.push({ label: 'IC 强度', ok: true, text: `IC均值 ${icMean.toFixed(4)} 为正，信号有效但偏弱（<0.05）` });
  else checks.push({ label: 'IC 强度', ok: false, text: `IC均值 ${icMean.toFixed(4)} 为负，信号方向可能反了` });

  // 2. IC 稳定性
  if (icStd <= 0.02) checks.push({ label: 'IC 稳定性', ok: true, text: `标准差 ${icStd.toFixed(4)} ≤ 0.02，各窗口波动小` });
  else checks.push({ label: 'IC 稳定性', ok: false, text: `标准差 ${icStd.toFixed(4)} > 0.02，各窗口波动偏大` });

  // 3. 正向窗口占比
  if (positiveRate >= 0.75) checks.push({ label: '正窗占比', ok: true, text: `${Math.round(positiveRate * 100)}% 窗口 IC 为正，跨期一致性好` });
  else if (positiveRate >= 0.5) checks.push({ label: '正窗占比', ok: true, text: `${Math.round(positiveRate * 100)}% 窗口为正，存在少数走弱窗口` });
  else checks.push({ label: '正窗占比', ok: false, text: `仅 ${Math.round(positiveRate * 100)}% 窗口为正，多数窗口失效` });

  // 4. ICIR 综合
  if (hasIcir) {
    if (Math.abs(icir) >= 0.5) checks.push({ label: 'ICIR', ok: true, text: `ICIR ${icir.toFixed(3)}，收益/波动比合理` });
    else checks.push({ label: 'ICIR', ok: false, text: `ICIR ${icir.toFixed(3)} < 0.5，信号相对波动偏弱` });
  }

  const okCount = checks.filter(c => c.ok).length;

  return (
    <div className="mt-3 rounded-xl bg-white/70 border border-slate-100/60 p-3">
      <div className="flex items-center justify-between mb-2">
        <Text className="text-[9px] font-black text-slate-500 uppercase tracking-wider">判断解读</Text>
        <Text className={clsx('text-[9px] font-black', okCount === checks.length ? 'text-emerald-600' : okCount >= 2 ? 'text-amber-600' : 'text-red-500')}>
          {okCount}/{checks.length} 项达标
        </Text>
      </div>
      <div className="space-y-1">
        {checks.map((c, i) => (
          <div key={i} className="flex items-start gap-1.5">
            <span className={clsx('mt-0.5 text-[8px] font-black', c.ok ? 'text-emerald-500' : 'text-red-400')}>{c.ok ? '✓' : '✗'}</span>
            <Text className={clsx('text-[10px] leading-snug', c.ok ? 'text-slate-600' : 'text-red-500/80')}>
              <span className="font-bold text-slate-500">{c.label}：</span>{c.text}
            </Text>
          </div>
        ))}
      </div>
      <Text className="block mt-2 text-[10px] text-slate-400 leading-relaxed">
        {okCount === checks.length
          ? '整体稳定可用，适合作为选股模型。'
          : okCount >= 2
            ? '多数维度达标，个别窗口波动可接受，建议关注 IC 表现最弱的区间。'
            : '多个维度未达标，建议调整特征/参数后重新训练。'}
      </Text>
    </div>
  );
};

// ─── 左侧模型卡片 ────────────────────────────────────────────────────────────
export const ModelCard: React.FC<{
  model: UserModelRecord;
  isSelected: boolean;
  onClick: () => void;
  onSetDefault: () => void;
  canSetDefault: boolean;
}> = ({ model, isSelected, onClick, onSetDefault, canSetDefault }) => {
  const sc = getStatusConfig(model.status);
  const mt = extractModelType(model);
  const fc = getMeta(model).feature_count ?? null;
  return (
    <div
      onClick={onClick}
      className={clsx(
        'p-3.5 rounded-2xl cursor-pointer transition-all duration-200 border select-none',
        isSelected
          ? 'bg-gradient-to-br from-[#fffdfa] via-white to-[#f2f7ff] border-[#007aff]/40 shadow-sm ring-1 ring-[#007aff]/25'
          : 'bg-transparent border-transparent hover:bg-white hover:border-slate-200 hover:shadow-sm'
      )}
    >
      <div className="flex justify-between items-start mb-1.5 gap-2">
        <div className="flex items-center gap-1.5 min-w-0">
          <span className={clsx('px-1.5 py-0.5 rounded-md text-[8px] font-black tracking-wider flex items-center gap-0.5', sc.bg, sc.color)}>
            {sc.icon}{sc.label}
          </span>
          {model.is_default && <Star size={9} fill="#fbbf24" className="text-amber-400" />}
        </div>
        <Text className="text-[8px] text-slate-400 font-mono">{dayjs(model.created_at).format('YY/MM/DD')}</Text>
      </div>
      <div className="flex items-start justify-between gap-2">
        <Text className={clsx('font-black text-[11px] tracking-tight truncate block leading-tight min-w-0', isSelected ? 'text-[#007aff]' : 'text-slate-800')}>
          {modelDisplayName(model)}
        </Text>
        {canSetDefault && (
          <Button
            size="small"
            type="text"
            className="h-5 px-2 text-[9px] font-black rounded-md text-slate-500 hover:text-[#007aff] hover:bg-[#f2f2f7] flex-shrink-0"
            onClick={(e) => {
              e.stopPropagation();
              onSetDefault();
            }}
          >
            设默认
          </Button>
        )}
      </div>
      <div className="flex items-center gap-1.5 mt-1 opacity-70">
        <Text className="text-[9px] text-slate-400 font-mono font-bold">{mt}</Text>
        {getMeta(model).market && (
          <Tag className="m-0 rounded-md border-0 px-1.5 py-0 text-[8px] font-black bg-slate-100 text-slate-500">
            {MARKET_LABELS[getMeta(model).market.toUpperCase()] || getMeta(model).market}
          </Tag>
        )}
        {fc && <><span className="inline-block h-2 w-px bg-slate-300 mx-1" /><Text className="text-[9px] text-slate-400 font-mono font-bold">{fc}维</Text></>}
      </div>
    </div>
  );
};

// ─── 模型详情面板 ────────────────────────────────────────────────────────────
export const ModelDetailPanel: React.FC<{ model: UserModelRecord }> = ({ model }) => {
  const meta = getMeta(model);
  const metrics = getMetrics(model);
  const timePeriods = extractTimePeriods(meta);
  const [featExpanded, setFeatExpanded] = useState(false);
  const splitPerformance = meta.performance_metrics && typeof meta.performance_metrics === 'object'
    ? meta.performance_metrics as Record<string, any>
    : null;
  const metadataMetrics = meta.metrics && typeof meta.metrics === 'object'
    ? meta.metrics as Record<string, any>
    : null;
  const resolveSplitSource = (key: 'train' | 'valid' | 'test') => {
    if (!splitPerformance) return null;
    const aliases = key === 'valid' ? ['valid', 'val'] : [key];
    for (const alias of aliases) {
      const source = splitPerformance[alias];
      if (source && typeof source === 'object') return source as Record<string, any>;
    }
    return null;
  };
  const splitMetrics: Array<{
    key: 'train' | 'valid' | 'test';
    label: string;
    color: 'blue' | 'indigo' | 'emerald';
    ic: number | null;
    icir: number | null;
    trendLabel: string;
  }> = [];
  let previousIc: number | null = null;
  for (const key of ['train', 'valid', 'test'] as const) {
    const source = resolveSplitSource(key);
    const aliases = key === 'valid' ? ['valid', 'val'] : [key];
    const fallbackIc = resolveMetricNumber(
      metadataMetrics,
      aliases.flatMap((alias) => [`${alias}_ic`, `${alias}_rank_ic`]),
    );
    const fallbackIcir = resolveMetricNumber(
      metadataMetrics,
      aliases.flatMap((alias) => [`${alias}_icir`, `${alias}_rank_icir`]),
    );
    const ic = resolveMetricNumber(source, ['ic', 'test_ic', 'val_ic', 'IC', 'mean_ic', 'rank_ic', 'train_ic']) ?? fallbackIc;
    const icir = resolveMetricNumber(source, ['icir', 'test_rank_icir', 'val_rank_icir', 'test_icir', 'val_icir', 'ICIR', 'IC_IR', 'rank_icir', 'train_rank_icir']) ?? fallbackIcir;
    if (ic === null && icir === null) continue;
    splitMetrics.push({
      key,
      label: key === 'train' ? '训练集' : key === 'valid' ? '验证集' : '测试集',
      color: key === 'train' ? 'blue' : key === 'valid' ? 'indigo' : 'emerald',
      ic,
      icir,
      trendLabel: formatTrendLabel(ic, previousIc, 2),
    });
    previousIc = ic ?? previousIc;
  }
  const hasSplitIC = splitMetrics.length > 0;
  const ic = metrics.ic ?? metrics.IC ?? metrics.mean_ic ?? resolveMetricNumber(metadataMetrics, ['test_ic', 'val_ic', 'train_ic']) ?? null;
  const icir = metrics.icir ?? metrics.ICIR ?? metrics.IC_IR ?? resolveMetricNumber(metadataMetrics, ['test_rank_icir', 'val_rank_icir', 'test_icir', 'val_icir', 'train_rank_icir', 'train_icir']) ?? null;
  const hasIC = [ic, icir].some(v => v !== null);

  const horizonDays = meta.target_horizon_days ?? meta.horizon_days;
  const targetMode = String(meta.target_mode ?? '').toLowerCase();
  const labelFormula = meta.label_formula ?? meta.labelFormula;
  const targetModeLabel = targetMode ? (targetMode === 'classification' ? '分类' : (targetMode === 'regression' || targetMode === 'return' ? '回归' : targetMode)) : '';
  const features: string[] = Array.isArray(meta.features) ? meta.features : [];
  const modelParams = meta.model_params && typeof meta.model_params === 'object' ? meta.model_params as Record<string, any> : null;
  const KEY_PARAMS = ['num_leaves', 'learning_rate', 'max_depth', 'n_estimators', 'num_boost_round', 'subsample', 'colsample_bytree', 'reg_alpha', 'reg_lambda'];
  const importantParams = modelParams ? KEY_PARAMS.filter(k => modelParams[k] !== undefined) : [];
  
  if (!hasSplitIC && !hasIC && !timePeriods) {
    return (
      <div className="pt-10">
        <Empty description={<span className="text-xs text-slate-400 font-medium tracking-wider">该模型暂无详细训练指标或时间轴数据</span>} />
      </div>
    );
  }

  return (
    <div className="pt-2">
      <div className="grid grid-cols-12 gap-6 items-start">
        <div className="col-span-7 space-y-5">
          <div className="grid grid-cols-3 gap-4">
            {splitMetrics.map((item) => (
              <div 
                key={item.key} 
                className={clsx(
                  "rounded-2xl p-5 border relative group transition-all duration-300 shadow-sm",
                  item.color === 'blue' ? 'bg-[#f2f7ff]/70 border-[#007aff]/20' :
                  item.color === 'indigo' ? 'bg-amber-50/60 border-amber-200/70' :
                  'bg-emerald-50/60 border-emerald-200/70'
                )}
              >
                <div className="flex items-center justify-between mb-3">
                  <Text className="text-[10px] font-black text-slate-500 uppercase tracking-widest opacity-80">{item.label}</Text>
                  <div className={clsx(
                    "h-2 w-2 rounded-full",
                    item.color === 'blue' && 'bg-[#007aff]',
                    item.color === 'indigo' && 'bg-amber-500',
                    item.color === 'emerald' && 'bg-emerald-500',
                  )} />
                </div>
                
                <div className="flex flex-col items-center py-1">
                  <Text className="text-3xl font-black text-slate-800 font-mono tracking-tighter mb-3">
                    {item.ic === null ? '—' : item.ic.toFixed(4)}
                  </Text>
                  
                  <div className="flex flex-col items-center gap-1.5 w-full">
                    <div className={clsx(
                      "px-2.5 py-0.5 rounded-md border text-[10px] font-black tracking-wider uppercase whitespace-nowrap",
                      item.color === 'blue' ? 'bg-[#f2f2f7] text-[#007aff] border-slate-200/70' :
                      item.color === 'indigo' ? 'bg-amber-100/80 text-amber-700 border-amber-200' :
                      'bg-emerald-100/80 text-emerald-700 border-emerald-200'
                    )}>
                      IR {item.icir?.toFixed(3) || '—'}
                    </div>

                    <div className={clsx(
                      "text-[9px] font-bold flex items-center justify-center gap-1 px-2 py-0.5 rounded-full border whitespace-nowrap bg-white/60 shadow-inner",
                      item.trendLabel === '基线' ? 'border-slate-100 text-slate-400' :
                      item.trendLabel.includes('+') ? 'border-red-100 text-red-600 bg-red-50/50' : 'border-emerald-100 text-emerald-600 bg-emerald-50/50'
                    )}>
                      {item.trendLabel === '基线' ? <Activity size={8} /> : item.trendLabel.includes('+') ? <ChevronUp size={8} /> : <ChevronDown size={8} />}
                      <span className="opacity-70">较上段</span>
                      <span className="font-black">
                        {item.trendLabel === '基线'
                          ? '基线'
                          : `${item.trendLabel.replace(/^较上段\s*/, '').replace('%', '')}%`}
                      </span>
                    </div>
                  </div>
                </div>
                <BarChart3 size={40} className="absolute -bottom-1 -right-1 text-slate-400/5 group-hover:text-slate-400/10 transition-colors pointer-events-none" />
              </div>
            ))}
          </div>

          <div className="bg-slate-50/50 rounded-2xl p-4 border border-slate-100 flex gap-3 items-start">
            <Info size={14} className="text-slate-400 mt-1" />
            <Text className="text-[11px] text-slate-500 leading-relaxed">
              <span className="font-bold text-slate-700">指标解读：</span>
              训练集反映拟合能力，验证集用于参数选择，测试集代表模拟泛化。IC 衰减控制在 10% 以内视为模型鲁棒性良好。
            </Text>
          </div>

          {features.length > 0 && (
            <div className="glass-panel rounded-3xl p-6 border border-slate-100/50">
              <div className="flex items-center justify-between mb-4">
                <div className="flex items-center gap-2">
                  <div className="h-4 w-1 bg-[#007aff] rounded-full" />
                  <Text className="text-xs font-black text-slate-800 uppercase">特征工程资产 ({features.length})</Text>
                </div>
              </div>
              <div className="flex flex-wrap gap-1.5 max-h-[300px] overflow-y-auto custom-scrollbar">
                {features.map((f, i) => (
                  <Tag key={i} className="m-0 px-2 py-0.5 rounded-md border-0 bg-slate-100/80 text-slate-600 text-[10px] font-mono hover:bg-[#f2f2f7] hover:text-[#007aff] transition-colors cursor-default">
                    {f}
                  </Tag>
                ))}
              </div>
            </div>
          )}
        </div>

        <div className="col-span-5 space-y-5">
          <div className="glass-panel rounded-3xl p-5 border border-slate-100/50">
            <Text className="text-[10px] font-black text-slate-400 uppercase tracking-widest block mb-4">模型配置 Profile</Text>
            <div className="space-y-4">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2 text-slate-500"><Calendar size={13} /><Text className="text-xs font-medium">预测周期</Text></div>
                <Text className="text-sm font-black text-slate-800">T + {horizonDays || '—'}</Text>
              </div>
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2 text-slate-500"><Zap size={13} /><Text className="text-xs font-medium">任务类型</Text></div>
                <Tag className="m-0 bg-slate-100 border-0 text-slate-600 font-bold rounded-md px-2 py-0.5">{targetModeLabel || '未知'}</Tag>
              </div>
              <div className="pt-2 border-t border-dashed border-slate-100">
                <div className="flex items-center gap-2 text-slate-500 mb-2"><Code size={13} /><Text className="text-xs font-medium">标签公式</Text></div>
                <div className="bg-slate-50 rounded-xl p-3 border border-slate-100/50">
                  <Text className="text-[10px] font-mono text-slate-500 break-all leading-relaxed block">{String(labelFormula || '—')}</Text>
                </div>
              </div>
            </div>
          </div>

          {timePeriods && (() => {
            const splitStats = calcTimeSplitStats(timePeriods);
            const segments = [
              { label: '训练集', range: timePeriods.train, days: splitStats.train.days, color: 'bg-[#007aff]' },
              ...(splitStats.val ? [{ label: '验证集', range: timePeriods.val, days: splitStats.val.days, color: 'bg-[#007aff]' }] : []),
              ...(splitStats.test ? [{ label: '测试集', range: timePeriods.test, days: splitStats.test.days, color: 'bg-emerald-500' }] : []),
            ];
            return (
              <div className="glass-panel rounded-3xl p-5 border border-slate-100/50">
                <div className="flex items-center justify-between mb-6">
                  <Text className="text-[10px] font-black text-slate-400 uppercase tracking-widest">样本时间轴</Text>
                  <Text className="text-[10px] font-black text-slate-800">{splitStats.totalDays}D Total</Text>
                </div>
                <div className="relative pl-6 space-y-8 before:absolute before:left-[11px] before:top-2 before:bottom-2 before:w-0.5 before:bg-slate-100">
                  {segments.map((s, idx) => (
                    <div key={idx} className="relative">
                      <div className={clsx("absolute -left-[16px] top-1.5 h-2 w-2 rounded-full ring-4 ring-white", s.color)} />
                      <div className="flex flex-col">
                        <div className="flex items-center justify-between mb-1">
                          <Text className="text-xs font-black text-slate-800">{s.label}</Text>
                          <Text className="text-[10px] font-mono font-bold text-slate-400">{s.days} 天</Text>
                        </div>
                        <Text className="text-[10px] text-slate-400 font-mono mb-1">{s.range[0]} → {s.range[1]}</Text>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            );
          })()}

          {modelParams && importantParams.length > 0 && (
            <div className="glass-panel rounded-3xl p-5 border border-slate-100/50">
              <div className="flex items-center gap-2 mb-4">
                <Text className="text-[10px] font-black text-slate-400 uppercase tracking-widest">核心超参 PARAMS</Text>
              </div>
              <div className="grid grid-cols-2 gap-3">
                {importantParams.map(k => (
                  <div key={k} className="flex flex-col gap-0.5 p-2 bg-slate-50/50 rounded-xl border border-slate-100/50">
                    <Text className="text-[8px] text-slate-400 uppercase truncate">{k.replace(/_/g, ' ')}</Text>
                    <Text className="text-[11px] font-black text-slate-700">{String(modelParams[k])}</Text>
                  </div>
                ))}
              </div>
            </div>
          )}

          {meta.wfa?.enabled && meta.wfa.windows?.length > 0 && (
            <div className="glass-panel rounded-3xl p-5 border border-slate-200/70 bg-gradient-to-br from-[#fffdfa] via-white to-[#f9fcff]">
              <div className="flex items-center justify-between mb-4">
                <div className="flex items-center gap-2">
                  <Activity size={13} className="text-[#007aff]" />
                  <Text className="text-[10px] font-black text-slate-400 uppercase tracking-widest">WFA 稳定性诊断</Text>
                </div>
                <Tag className={clsx('m-0 rounded-full border-0 px-2 py-0.5 text-[9px] font-black', meta.wfa.stability === 'stable' ? 'bg-emerald-50 text-emerald-600' : 'bg-amber-50 text-amber-600')}>
                  {meta.wfa.stability === 'stable' ? '稳定' : '不稳定'}
                </Tag>
              </div>

              <div className="grid grid-cols-2 gap-2 mb-4">
                <div className="flex flex-col items-center gap-0.5 p-2 bg-white/70 rounded-xl border border-slate-100/60">
                  <Text className="text-[8px] text-slate-400 uppercase tracking-wider">IC 均值</Text>
                  <Text className={clsx('text-base font-black font-mono', Number(meta.wfa.ic_mean) >= 0.05 ? 'text-emerald-600' : Number(meta.wfa.ic_mean) >= 0 ? 'text-amber-600' : 'text-red-500')}>
                    {Number(meta.wfa.ic_mean).toFixed(4)}
                  </Text>
                </div>
                <div className="flex flex-col items-center gap-0.5 p-2 bg-white/70 rounded-xl border border-slate-100/60">
                  <Text className="text-[8px] text-slate-400 uppercase tracking-wider">IC 标准差</Text>
                  <Text className={clsx('text-base font-black font-mono', Number(meta.wfa.ic_std) <= 0.02 ? 'text-emerald-600' : 'text-amber-600')}>
                    {Number(meta.wfa.ic_std).toFixed(4)}
                  </Text>
                </div>
                <div className="flex flex-col items-center gap-0.5 p-2 bg-white/70 rounded-xl border border-slate-100/60">
                  <Text className="text-[8px] text-slate-400 uppercase tracking-wider">ICIR</Text>
                  <Text className="text-base font-black font-mono text-slate-700">
                    {Number.isFinite(Number(meta.wfa.overall_icir)) ? Number(meta.wfa.overall_icir).toFixed(3) : '—'}
                  </Text>
                </div>
                <div className="flex flex-col items-center gap-0.5 p-2 bg-white/70 rounded-xl border border-slate-100/60">
                  <Text className="text-[8px] text-slate-400 uppercase tracking-wider">正窗占比</Text>
                  <Text className="text-base font-black font-mono text-slate-700">{Math.round(Number(meta.wfa.positive_rate) * 100)}%</Text>
                </div>
              </div>

              <div className="space-y-1.5 max-h-[240px] overflow-y-auto custom-scrollbar pr-1">
                {meta.wfa.windows.map((w: any) => {
                  const ic = Number(w.ic);
                  return (
                    <div key={w.window_idx} className="flex items-center gap-2 px-2 py-1.5 bg-white/60 rounded-lg border border-slate-100/50">
                      <Text className="text-[9px] font-black text-slate-500 font-mono w-7">W{w.window_idx + 1}</Text>
                      <div className="flex-1 min-w-0">
                        <Text className="text-[9px] text-slate-400 font-mono block truncate">{w.val_start} → {w.val_end}</Text>
                      </div>
                      <Text className={clsx('text-[10px] font-black font-mono', ic >= 0.05 ? 'text-emerald-600' : ic >= 0 ? 'text-amber-600' : 'text-red-500')}>
                        {ic.toFixed(4)}
                      </Text>
                    </div>
                  );
                })}
              </div>

              <div className="mt-3 flex flex-wrap gap-1.5 text-[9px] text-slate-400">
                <span className="px-1.5 py-0.5 rounded bg-white/60 border border-slate-100/50 font-mono">{meta.wfa.windows.length} 窗</span>
                <span className="px-1.5 py-0.5 rounded bg-white/60 border border-slate-100/50">{meta.wfa.strategy === 'rolling' ? '滚动窗口' : '扩张窗口'}</span>
                <span className="px-1.5 py-0.5 rounded bg-white/60 border border-slate-100/50">模型 {meta.wfa.model_type}</span>
              </div>

              {/* 判断解读 */}
              <WfaInterpretation wfa={meta.wfa} />
            </div>
          )}


        </div>
      </div>
    </div>
  );
};


export const TrainingSourcePanel: React.FC<{
  model: UserModelRecord;
  trainingRun?: ModelTrainingRunStatus | null;
  loading?: boolean;
}> = ({ model, trainingRun, loading: externalLoading = false }) => {
  const [runData, setRunData] = useState<ModelTrainingRunStatus | null>(null);
  const [localLoading, setLocalLoading] = useState(false);
  const runId = model.source_run_id || '—';
  const useExternalRun = trainingRun !== undefined;

  useEffect(() => {
    if (useExternalRun) {
      return;
    }
    let isMounted = true;
    if (model.source_run_id && model.source_run_id !== '—') {
      setLocalLoading(true);
      modelTrainingService.getTrainingRun(model.source_run_id)
        .then(data => {
          if (isMounted) {
            setRunData(data);
            setLocalLoading(false);
          }
        })
        .catch(err => {
          console.error("Failed to fetch logs:", err);
          if (isMounted) setLocalLoading(false);
        });
    }
    return () => { isMounted = false; };
  }, [model.source_run_id, useExternalRun]);

  const effectiveRunData = useExternalRun ? trainingRun : runData;
  const isLoading = useExternalRun ? externalLoading : localLoading;
  const logs = effectiveRunData?.logs || 'No logs available for this training run.';
  const status = effectiveRunData?.status || model.status || 'unknown';

  return (
    <div className="h-[calc(var(--app-h)-360px)] flex flex-col space-y-4 pt-6 pb-2 overflow-hidden">
      {/* 顶部任务概览 */}
      <div className="flex gap-4 shrink-0 px-1">
        <div className="glass-panel flex-1 rounded-2xl p-4 border border-slate-100/50 flex items-center justify-between">
          <div className="flex items-center gap-4">
            <div className="bg-slate-500/10 p-2.5 rounded-xl text-slate-400">
              <History size={20} />
            </div>
            <div>
              <Text className="text-[10px] text-slate-400 font-black uppercase tracking-widest block mb-1">训练任务 ID</Text>
              <Text className="text-sm font-mono font-bold text-slate-700">{runId}</Text>
            </div>
          </div>
          <ChevronRight size={16} className="text-slate-300" />
        </div>

        <div className="glass-panel w-56 rounded-2xl p-4 border border-slate-100/50 flex items-center gap-3">
          <div className={clsx(
            "w-10 h-10 rounded-xl flex items-center justify-center",
            status === 'completed' ? "bg-emerald-500/10 text-emerald-500" : "bg-[#f2f2f7] text-[#007aff]"
          )}>
            {isLoading ? <Spin size="small" /> : (status === 'completed' ? <CheckCircle2 size={22} /> : <Clock size={22} />)}
          </div>
          <div>
            <Text className="text-[10px] text-slate-400 font-black uppercase tracking-widest block mb-0.5">任务状态</Text>
            <Text className="text-sm font-black text-slate-800 uppercase">{status}</Text>
          </div>
        </div>
      </div>

      {/* 核心日志区 - 终端模拟器风格 */}
      <div className="glass-panel flex-1 rounded-3xl border border-slate-100/50 flex flex-col overflow-hidden mx-1">
        <div className="bg-slate-900/90 px-5 py-3 flex items-center justify-between border-b border-white/5 shrink-0">
          <div className="flex items-center gap-2">
            <div className="flex gap-1.5 mr-2">
              <div className="w-2.5 h-2.5 rounded-full bg-red-500/80" />
              <div className="w-2.5 h-2.5 rounded-full bg-amber-500/80" />
              <div className="w-2.5 h-2.5 rounded-full bg-emerald-500/80" />
            </div>
            <Code size={14} className="text-slate-400 ml-2" />
            <Text className="text-[10px] font-black text-slate-400 uppercase tracking-widest">Training Execution Logs</Text>
          </div>
          <div className="flex items-center gap-4">
             <Text className="text-[9px] text-slate-500 font-mono">UTF-8 · Python 3.9</Text>
             {status === 'running' && <div className="bg-emerald-500/20 px-2 py-0.5 rounded text-[9px] text-emerald-400 font-bold animate-pulse">LIVE</div>}
          </div>
        </div>
        
        <div className="flex-1 bg-slate-950/95 p-6 overflow-y-auto font-mono custom-scrollbar">
          {isLoading ? (
            <div className="h-full flex items-center justify-center">
              <Spin />
            </div>
          ) : (
            <pre className="text-[11px] leading-relaxed text-slate-300 whitespace-pre-wrap break-all">
              {logs.split('\n').map((line, i) => {
                const isNotice = line.includes('[NOTICE]');
                const isError = line.includes('[ERROR]') || line.includes('Error');
                return (
                  <div key={i} className="mb-0.5 flex gap-4 hover:bg-white/5 transition-colors group">
                    <span className="w-8 shrink-0 text-slate-600 text-right select-none text-[9px]">{i + 1}</span>
                    <span className={clsx(
                      "flex-1",
                      isNotice && "text-emerald-400",
                      isError && "text-red-400 font-bold",
                      !isNotice && !isError && "text-slate-300"
                    )}>
                      {line}
                    </span>
                  </div>
                );
              })}
              <div className="h-4" />
            </pre>
          )}
        </div>
      </div>
    </div>
  );
};


export const AttributionAnalysisPanel: React.FC<{
  model: UserModelRecord;
  shapSummary: ModelShapSummaryResponse | null;
  loading: boolean;
  error?: string;
  featureLabelMap?: Record<string, string>;
  onRefresh: () => void;
}> = ({ model, shapSummary, loading, error, featureLabelMap = {}, onRefresh }) => {
  const meta = getMeta(model);
  const shapMeta = meta.shap && typeof meta.shap === 'object' ? meta.shap as Record<string, any> : {};
  
  const rows = (shapSummary?.items || shapMeta.items || []) as ModelShapSummaryItem[];
  const resolveFeatureLabel = (row: ModelShapSummaryItem): string => {
    const dictName = String(row.feature_name || '').trim();
    if (dictName && dictName !== row.feature) return dictName;
    return featureLabelMap[row.feature] || row.feature;
  };
  const status = String(shapSummary?.status || shapMeta.status || 'missing').toLowerCase();
  const split = String(shapSummary?.split || shapMeta.split || '—');
  const rowsUsed = Number(shapSummary?.rows_used ?? shapMeta.rows_used ?? 0);

  const handleExport = () => {
    if (!rows || rows.length === 0) {
      message.warning('暂无数据可导出');
      return;
    }
    try {
      const headers = ['因子名称', '原始代码', '平均绝对贡献(SHAP)', '平均贡献(方向)', '正向比'];
      const csvRows = rows.map(r => [
        `"${resolveFeatureLabel(r)}"`,
        `"${r.feature}"`,
        r.mean_abs_shap?.toFixed(8) || '0',
        r.mean_shap?.toFixed(8) || '0',
        ((r.positive_ratio || 0) * 100).toFixed(2) + '%'
      ]);
      const csvContent = [headers.join(','), ...csvRows.map(row => row.join(','))].join('\n');
      const blob = new Blob(['\uFEFF' + csvContent], { type: 'text/csv;charset=utf-8;' });
      const link = document.createElement('a');
      const url = URL.createObjectURL(blob);
      link.setAttribute('href', url);
      link.setAttribute('download', `attribution_${modelDisplayName(model)}_${dayjs().format('YYYYMMDD')}.csv`);
      link.style.visibility = 'hidden';
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      message.success('导出成功');
    } catch (err) {
      message.error('导出失败');
    }
  };

  const [searchText, setSearchText] = useState('');
  const [currentPage, setCurrentPage] = useState(1);
  const pageSize = 10;

  const filteredRows = rows.filter(r =>
    r.feature.toLowerCase().includes(searchText.toLowerCase()) ||
    resolveFeatureLabel(r).toLowerCase().includes(searchText.toLowerCase())
  );

  const maxAbsShap = Math.max(...rows.map(r => r.mean_abs_shap || 0), 0.0001);

  return (
    <div className="h-[calc(var(--app-h)-340px)] flex flex-col space-y-4 overflow-hidden pt-4">
      {/* 头部统计 */}
      <div className="glass-panel rounded-2xl p-5 border border-slate-200 bg-white shadow-sm flex items-center justify-between shrink-0">
        <div className="flex items-center gap-4">
          <div className="flex flex-col">
            <Text className="text-sm font-black text-slate-800 uppercase tracking-tight">归因分析报告</Text>
            <Text className="text-[11px] text-slate-400 font-medium">{split} 数据集 · {rowsUsed} 个训练样本</Text>
          </div>
          <Tag color={status === 'completed' ? 'green' : 'blue'} className="m-0 border-0 text-[9px] font-black uppercase rounded-md h-5 leading-5 px-3">
            {status === 'completed' ? '分析就绪' : status}
          </Tag>
        </div>
        <Space>
          <Button onClick={onRefresh} loading={loading} size="small" className="rounded-full h-8 text-[11px] font-bold border-slate-300 px-6 hover:border-[#007aff]/40 hover:text-[#007aff] transition-all">刷新数据</Button>
          <Button onClick={handleExport} icon={<Download size={14} />} size="small" className="rounded-full h-8 text-[11px] font-bold border-slate-300 px-6 hover:border-[#007aff]/40 hover:text-[#007aff] transition-all">数据导出</Button>
        </Space>
      </div>

      {/* 核心内容区 */}
      <div className="glass-panel rounded-2xl p-5 border border-slate-200 bg-white shadow-sm flex flex-col flex-1 overflow-hidden">
        <div className="flex items-center justify-between mb-5 shrink-0">
          <div className="flex items-center gap-2">
            <div className="h-4 w-1 bg-slate-300 rounded-full" />
            <Text className="text-[11px] font-black text-slate-400 uppercase tracking-widest">影响力排行 (SHAP FEATURE IMPORTANCE)</Text>
          </div>
          <Input
            size="small"
            placeholder="按因子名搜索..."
            prefix={<Search size={12} className="text-slate-400" />}
            className="w-56 h-8 rounded-xl border-slate-200 bg-slate-50/80 text-[11px]"
            value={searchText}
            onChange={e => setSearchText(e.target.value)}
          />
        </div>

        <div className="flex-1 overflow-hidden">
          <div className="grid grid-cols-12 gap-6 h-full">
            {/* 左侧：纯数据展示区 */}
            <div className="col-span-8 flex flex-col overflow-hidden h-full">
              <Table
                size="small"
                dataSource={filteredRows.slice((currentPage - 1) * pageSize, currentPage * pageSize)}
                loading={loading}
                tableLayout="fixed"
                pagination={false}
                rowKey="feature"
                className="research-table border border-slate-100 rounded-xl overflow-hidden flex-1"
                columns={[
                  {
                    title: <span className="text-[9px] font-black text-slate-400 uppercase tracking-widest text-center block">因子名称</span>,
                    key: 'feature',
                    width: 140,
                    align: 'center',
                    ellipsis: true,
                    render: (_, r) => (
                      <div className="text-center px-1">
                        <Text className="text-[11px] font-black text-slate-800 block truncate leading-tight mb-0.5">{resolveFeatureLabel(r)}</Text>
                        <Text className="text-[8px] text-slate-400 font-mono font-bold block truncate leading-none opacity-80">{r.feature}</Text>
                      </div>
                    ),
                  },
                  {
                    title: <span className="text-[9px] font-black text-slate-400 uppercase tracking-widest block text-center">平均绝对贡献</span>,
                    dataIndex: 'mean_abs_shap',
                    key: 'mean_abs_shap',
                    width: 180,
                    align: 'center',
                    sorter: (a, b) => (a.mean_abs_shap || 0) - (b.mean_abs_shap || 0),
                    render: (v) => {
                      const percent = Math.min((v / maxAbsShap) * 100, 100);
                      return (
                        <div className="flex items-center w-full px-2 gap-3">
                          <BarChart3 size={14} className="text-[#007aff] shrink-0" />
                          <div className="flex-1 h-1.5 bg-slate-100 rounded-full overflow-hidden relative">
                            <div className="h-full bg-[#007aff] rounded-full" style={{ width: `${percent}%` }} />
                          </div>
                          <Text className="text-[10px] font-mono font-black text-[#007aff] shrink-0 w-[60px] text-right">
                            {Number(v || 0).toFixed(6)}
                          </Text>
                        </div>
                      );
                    },
                  },
                  {
                    title: <span className="text-[9px] font-black text-slate-400 uppercase tracking-widest text-center block">方向</span>,
                    dataIndex: 'mean_shap',
                    key: 'mean_shap',
                    width: 90,
                    align: 'center',
                    sorter: (a, b) => (a.mean_shap || 0) - (b.mean_shap || 0),
                    render: (v) => (
                      <div className="flex flex-col items-center leading-none">
                        <Text className={clsx("text-[10px] font-mono font-black px-2 py-0.5 rounded", v >= 0 ? "text-red-600 bg-red-50" : "text-emerald-600 bg-emerald-50")}>
                          {v >= 0 ? '+' : ''}{Number(v || 0).toFixed(6)}
                        </Text>
                      </div>
                    ),
                  },
                  {
                    title: <span className="text-[9px] font-black text-slate-400 uppercase tracking-widest text-right block pr-3">正向比</span>,
                    dataIndex: 'positive_ratio',
                    key: 'positive_ratio',
                    width: 80,
                    align: 'right',
                    render: (v) => (
                      <div className="pr-3 text-right">
                        <Text className="text-[11px] font-black text-slate-700">{(Number(v || 0) * 100).toFixed(1)}%</Text>
                      </div>
                    ),
                  },
                ]}
              />
            </div>

            {/* 右侧：说明 + 操作区 */}
            <div className="col-span-4 flex flex-col gap-4">
              <div className="bg-slate-50 rounded-2xl p-5 border border-slate-200 flex flex-col shadow-inner">
                <div className="flex items-center gap-2 mb-4 text-[#007aff]">
                  <Info size={16} />
                  <Text className="text-xs font-black uppercase tracking-widest">说明</Text>
                </div>

                <div className="space-y-4 mb-4">
                  <div className="relative pl-3 border-l-2 border-[#007aff]">
                    <Text className="text-[11px] font-black text-slate-700 block mb-1">平均绝对贡献 (影响力)</Text>
                    <Text className="text-[10px] text-slate-500 leading-tight block">
                      代表因子的“话语权”。数值越高，说明该因子在模型判断中说话分量越重。
                    </Text>
                  </div>
                  <div className="relative pl-3 border-l-2 border-red-400">
                    <Text className="text-[11px] font-black text-slate-700 block mb-1">方向 (因子脾气)</Text>
                    <Text className="text-[10px] text-slate-500 leading-tight block">
                      <span className="text-red-600 font-bold">正向</span> 表示因子越大模型越看好；<span className="text-emerald-600 font-bold">负向</span> 则相反。
                    </Text>
                  </div>
                  <div className="relative pl-3 border-l-2 border-emerald-400">
                    <Text className="text-[11px] font-black text-slate-700 block mb-1">正向比 (靠谱度)</Text>
                    <Text className="text-[10px] text-slate-500 leading-tight block">
                      反映逻辑一致性。越高说明因子在不同样本下表现越稳健，不容易失效。
                    </Text>
                  </div>
                </div>


                <div className="p-3 bg-white rounded-xl border border-slate-200 shadow-sm">
                  <div className="flex items-start gap-2">
                    <Zap size={12} className="text-amber-500 mt-0.5 shrink-0" />
                    <Text className="text-[10px] text-slate-600 leading-normal italic">
                      选股建议仅供参考，模拟盘请结合市场环境判断。
                    </Text>
                  </div>
                </div>
              </div>

              {/* 翻页操作 */}
              <div className="mt-auto py-3 bg-slate-50/50 rounded-2xl border border-dashed border-slate-200 flex justify-center items-center shadow-inner">
                <Pagination
                  current={currentPage}
                  pageSize={pageSize}
                  total={filteredRows.length}
                  onChange={setCurrentPage}
                  size="small"
                  showSizeChanger={false}
                  className="research-pagination"
                />
              </div>
            </div>
          </div>

        </div>
      </div>
    </div>
  );
};


export const InferenceCenterPanel: React.FC<{
  model: UserModelRecord;
  registeredModels?: UserModelRecord[];
  modelsLoading?: boolean;
  onSelectModel?: (modelId: string) => void;
  marketLabel?: string;
  inferenceDate: dayjs.Dayjs | null;
  onDateChange: (d: dayjs.Dayjs | null) => void;
  targetDate: string;
  targetDateLoading: boolean;
  horizonDays: number;
  running: boolean;
  onRun: () => void;
  onRunAsDefault?: () => void;
  isDefault?: boolean;
  /** 全局默认模型（自动推理只跑它），与当前查看的 model 可能不是同一个 */
  defaultModel?: UserModelRecord | null;
  lastRun: InferenceRunRecord | null;
  history: InferenceRunRecord[];
  historyLoading: boolean;
  latestInferenceRun: LatestInferenceRunInfo | null;
  latestInferenceRunLoading: boolean;
  precheck: InferencePrecheckResult | null;
  precheckLoading: boolean;
  onRefreshPrecheck: () => void;
  historyRunIdFilter: string;
  onHistoryRunIdFilterChange: (value: string) => void;
  historyStatusFilter: 'all' | 'running' | 'completed' | 'failed';
  onHistoryStatusFilterChange: (value: 'all' | 'running' | 'completed' | 'failed') => void;
  historyDateFilter: dayjs.Dayjs | null;
  onHistoryDateFilterChange: (value: dayjs.Dayjs | null) => void;
  onDeleteHistory?: (runId: string) => void;
  inferPoolRef?: string | null;
  inferPoolName?: string;
  onOpenPoolPicker?: () => void;
  onClearPool?: () => void;
  backfilling?: boolean;
  backfillProgress?: number;
  coverageRefreshSeq?: number;
}> = ({
  model, registeredModels = [], modelsLoading = false, onSelectModel, marketLabel = 'A股',
  inferenceDate, onDateChange, targetDate, targetDateLoading, horizonDays,
  running, onRun, onRunAsDefault, isDefault, defaultModel, lastRun,
  latestInferenceRun, latestInferenceRunLoading, precheck, precheckLoading, onRefreshPrecheck,
  inferPoolRef, inferPoolName, onOpenPoolPicker, onClearPool,
  backfilling = false, backfillProgress = 0, coverageRefreshSeq = 0,
}) => {
  const currentModelName = modelDisplayName(model);
  const [rankingResult, setRankingResult] = useState<InferenceRankingResult | null>(null);
  const [rankingLoading, setRankingLoading] = useState(false);
  const [miniStock, setMiniStock] = useState<InferenceRankingItem | null>(null);
  const [rankingKeyword, setRankingKeyword] = useState('');
  const [regimeRefreshSeq, setRegimeRefreshSeq] = useState(0);
  const [precheckExpanded, setPrecheckExpanded] = useState(false);

  useEffect(() => {
    setMiniStock(null);
    setRankingKeyword('');
    const runId = lastRun?.run_id;
    const fallbackDate =
      (lastRun?.status === 'completed'
        ? lastRun?.data_trade_date || lastRun?.inference_date
        : undefined) ||
      precheck?.latest_available_data_date ||
      precheck?.data_trade_date;
    const loadFromPredParquet = async (): Promise<InferenceRankingResult | null> => {
      if (!fallbackDate || !model.model_id) return null;
      const resp = await modelTrainingService.getDailyInferenceSignals(
        fallbackDate,
        model.model_id,
      );
      const items = resp?.items ?? [];
      if (!items.length) return null;
      const rankings: InferenceRankingItem[] = items.map((item, index) => ({
        rank: item.score_rank ?? index + 1,
        code: item.symbol ?? '',
        name: item.stock_name || item.symbol || '—',
        score: Number(item.fusion_score ?? 0),
        signal:
          (item.signal_side || '').toUpperCase() === 'BUY'
            ? 'buy'
            : (item.signal_side || '').toUpperCase() === 'SELL'
              ? 'sell'
              : 'hold',
        board: item.board || undefined,
        industry: item.industry || undefined,
        trend: item.trend || undefined,
        prev_score: item.prev_score != null ? Number(item.prev_score) : null,
        prev2_score: item.prev2_score != null ? Number(item.prev2_score) : null,
        next_score: item.next_score != null ? Number(item.next_score) : null,
        market_cap_yi: item.market_cap_yi != null ? Number(item.market_cap_yi) : null,
        market_cap_tier: item.market_cap_tier || undefined,
        negative_tag: item.negative_tag || undefined,
      }));
      return {
        run_id: resp?.run_id || `pred_parquet_${model.model_id}`,
        inference_date: resp?.data_trade_date || resp?.date || fallbackDate,
        target_date: resp?.prediction_trade_date || fallbackDate,
        model_id: resp?.model_id || model.model_id,
        rankings,
      };
    };
    if (!runId || lastRun?.status !== 'completed') {
      // 没有可用的推理批次时，直接按模型目录 pred.parquet 读取最新有效数据日截面
      let cancelled = false;
      setRankingLoading(true);
      loadFromPredParquet()
        .then((r) => {
          if (!cancelled) setRankingResult(r);
        })
        .catch(() => {
          if (!cancelled) setRankingResult(null);
        })
        .finally(() => {
          if (!cancelled) setRankingLoading(false);
        });
      return () => {
        cancelled = true;
      };
    }
    let cancelled = false;
    setRankingLoading(true);
    modelTrainingService
      .getInferenceResult(runId)
      .then(async (r) => {
        if (cancelled) return;
        // 批次明细为空时同样回退 pred.parquet，避免截面排行榜空白
        if (r?.rankings?.length) {
          setRankingResult(r);
          return;
        }
        const fallback = await loadFromPredParquet();
        if (!cancelled) setRankingResult(fallback);
      })
      .catch(async () => {
        try {
          const fallback = await loadFromPredParquet();
          if (!cancelled) setRankingResult(fallback);
        } catch {
          if (!cancelled) setRankingResult(null);
        }
      })
      .finally(() => {
        if (!cancelled) setRankingLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [
    lastRun?.run_id,
    lastRun?.status,
    lastRun?.data_trade_date,
    lastRun?.inference_date,
    model.model_id,
    precheck?.latest_available_data_date,
    precheck?.data_trade_date,
  ]);

  const topRankings = useMemo(() => {
    const base = rankingResult?.rankings?.slice(0, 200) ?? [];
    const kw = rankingKeyword.trim().toLowerCase();
    if (!kw) return base;
    return base.filter((r) =>
      r.code.toLowerCase().includes(kw) ||
      (r.name || '').toLowerCase().includes(kw) ||
      (r.industry || '').toLowerCase().includes(kw)
    );
  }, [rankingResult, rankingKeyword]);

  const todayStr = dayjs().format('YYYY-MM-DD');
  // 日期选择上限以后端检测到的数据为准（而非系统当前日期），
  // 避免选中尚未同步数据的未来日期。
  const latestAvailableDate = dayjs(
    precheck?.latest_available_data_date || precheck?.data_trade_date || todayStr
  );
  const isEffective = Boolean(
    latestInferenceRun?.run_id &&
    latestInferenceRun.prediction_trade_date &&
    latestInferenceRun.prediction_trade_date >= todayStr
  );
  const precheckItems = (precheck?.items || []).filter(
    (item) => item.key !== 'calendar_trade_date' && item.key !== 'data_fallback'
  ).slice(0, 8);
  const passedCount = precheckItems.filter((item) => item.passed).length;
  const showPrecheckDetails = precheckExpanded || Boolean(precheck && !precheck.passed);
  const runDisabled = running || !precheck?.passed;

  const dist = lastRun?.score_distribution;
  const scoreMean = dist?.mean != null ? Number(dist.mean) : null;

  return (
    <div className="flex h-full min-h-0 flex-col gap-4 xl:flex-row">
      {/* 左栏：推理指挥舱（定宽 408px，独立滚动，预检默认收起摘要、阻断自动展开） */}
      <div className="custom-scrollbar flex shrink-0 flex-col gap-3.5 pb-2 xl:w-[408px] xl:overflow-y-auto xl:pr-1">
        {/* 1. 推理发射台（Launchpad） */}
        <section className="rounded-[22px] border border-slate-200/80 bg-white p-5 text-slate-800 shadow-sm">
          <div className="flex flex-col gap-3.5">
            {/* 眉标 + 默认模型按钮 */}
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Activity size={14} className="text-[#007aff]" />
                <span className="text-[11px] font-bold uppercase tracking-[0.18em] text-slate-400">
                  Launchpad · 推理发射台
                </span>
              </div>
              <Tooltip title={isDefault ? '已是模拟盘默认模型（模拟交易将直接消费其最新批次）' : '设为模拟盘默认模型'}>
                <button
                  type="button"
                  onClick={isDefault ? undefined : onRunAsDefault}
                  disabled={isDefault}
                  className={clsx(
                    'inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-bold transition-colors',
                    isDefault
                      ? 'cursor-default border-transparent bg-[#f2f2f7] text-[#007aff]'
                      : 'border-slate-200 bg-white text-slate-600 hover:border-[#007aff]/35 hover:text-[#007aff]'
                  )}
                >
                  <Star size={11} fill={isDefault ? 'currentColor' : 'none'} />
                  {isDefault ? '默认生效' : '设为默认'}
                </button>
              </Tooltip>
            </div>

            {/* 模型选择 + 元信息 */}
            <div className="space-y-2">
              {onSelectModel && registeredModels.length > 0 ? (
                <div className="rounded-xl border border-slate-200 bg-[#f6f8fa] px-2.5 py-1 transition-colors hover:border-[#007aff]/35">
                  <Select
                    value={model.model_id}
                    placeholder={modelsLoading ? '加载中…' : `暂无${marketLabel}模型`}
                    onChange={onSelectModel}
                    loading={modelsLoading}
                    allowClear={false}
                    variant="borderless"
                    optionLabelProp="title"
                    className="w-full [&_.ant-select-arrow]:!text-slate-400 [&_.ant-select-selection-item]:!text-[14px] [&_.ant-select-selection-item]:!font-extrabold [&_.ant-select-selection-item]:!text-slate-800"
                    options={registeredModels.map((m) => ({
                      value: m.model_id,
                      title: modelDisplayName(m),
                      label: (
                        <div className="flex items-center justify-between gap-2 text-[13px]">
                          <span className="truncate font-semibold">{modelDisplayName(m)}</span>
                          {m.is_default && (
                            <span className="rounded-md border border-slate-200/70 bg-[#f2f2f7] px-1.5 py-0.5 text-[10px] font-bold text-[#007aff]">默认</span>
                          )}
                        </div>
                      ),
                    }))}
                  />
                </div>
              ) : (
                <div className="truncate text-base font-extrabold text-slate-800">{currentModelName}</div>
              )}
              <div className="flex flex-wrap items-center gap-2 text-[11px]">
                <span className="rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-slate-600">
                  {extractModelType(model)}
                </span>
                <span className="rounded-md border border-slate-200/70 bg-[#f2f2f7] px-2 py-0.5 font-mono font-bold text-[#007aff]">
                  周期 T+{horizonDays}
                </span>
                <span className="rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 text-slate-500">
                  {marketLabel}市场
                </span>
              </div>
            </div>

            {/* 行情基准日 & 目标日双联格 */}
            <div className="grid grid-cols-2 gap-2.5">
              <div className="rounded-xl border border-slate-200/80 bg-[#f6f8fa] px-3 py-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">行情基准日</span>
                  <Calendar size={12} className="text-slate-400" />
                </div>
                <div className="mt-1 flex justify-center">
                  <DatePicker
                    value={inferenceDate}
                    onChange={onDateChange}
                    disabledDate={(d) => d.isAfter(latestAvailableDate, 'day')}
                    variant="borderless"
                    allowClear={false}
                    suffixIcon={null}
                    className="w-full !p-0 [&_.ant-picker-input>input]:!text-center [&_.ant-picker-input>input]:!font-mono [&_.ant-picker-input>input]:!text-[13px] [&_.ant-picker-input>input]:!font-bold [&_.ant-picker-input>input]:!text-slate-800"
                  />
                </div>
              </div>
              <div className="rounded-xl border border-slate-200/80 bg-[#f6f8fa] px-3 py-2.5">
                <div className="flex items-center justify-between">
                  <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
                    目标日 T+{horizonDays}
                  </span>
                  <Clock size={12} className="text-slate-400" />
                </div>
                <div className="mt-1.5 text-center font-mono text-[13px] font-bold text-slate-800">
                  {targetDateLoading ? '...' : targetDate || '—'}
                </div>
              </div>
            </div>

            {/* 推理股票池 */}
            {onOpenPoolPicker && (
              <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-200/80 bg-[#f6f8fa] px-3 py-2.5">
                <div className="flex min-w-0 items-center gap-2">
                  <Layers size={13} className={inferPoolRef ? 'text-[#007aff] shrink-0' : 'text-slate-400 shrink-0'} />
                  <div className="min-w-0">
                    <div className="text-[10px] font-bold uppercase tracking-wider text-slate-400">信号范围</div>
                    <div className="truncate text-xs font-bold text-slate-800">
                      {inferPoolRef ? (inferPoolName || inferPoolRef) : '全市场截面'}
                    </div>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  {inferPoolRef && onClearPool && (
                    <button
                      type="button"
                      onClick={onClearPool}
                      className="rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-semibold text-slate-600 transition-colors hover:border-[#007aff]/35 hover:text-[#007aff]"
                    >
                      全市场
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={onOpenPoolPicker}
                    className="rounded-lg border border-transparent bg-[#f2f2f7] px-2.5 py-1 text-[11px] font-bold text-[#007aff] transition-colors hover:bg-[#e5e5ea]"
                  >
                    {inferPoolRef ? '更换' : '选股票池'}
                  </button>
                </div>
              </div>
            )}

            {/* 历史覆盖状态与补全进度（由下方主按钮统一触发一键补全） */}
            <InferenceBackfillBar
              modelId={model.model_id}
              isSystemModel={Boolean(model.model_id.startsWith('sys-'))}
              externalBackfilling={backfilling}
              externalProgress={backfillProgress}
              refreshKey={coverageRefreshSeq}
              onCompleted={() => setRegimeRefreshSeq((s) => s + 1)}
            />

            {/* 主执行按钮 */}
            <div className="flex items-center gap-2 pt-0.5">
              <button
                type="button"
                onClick={onRun}
                disabled={runDisabled}
                className={clsx(
                  'flex h-11 flex-1 items-center justify-center gap-2 rounded-xl text-[13px] font-extrabold transition-colors',
                  runDisabled
                    ? 'cursor-not-allowed bg-slate-200 text-slate-400'
                    : 'rounded-full bg-[#f2f2f7] text-[#007aff] hover:bg-[#e5e5ea] hover:text-[#0066d6]'
                )}
              >
                {running ? (
                  <RefreshCw size={15} className="animate-spin" />
                ) : (
                  <Play size={15} fill="currentColor" />
                )}
                {running
                  ? backfilling
                    ? `推理补全中 ${backfillProgress}%`
                    : '推理执行中…'
                  : '立即执行截面推理'}
              </button>
            </div>
          </div>
        </section>

        {/* 2. 前置预检健康卡（默认折叠摘要，FAIL 自动展开） */}
        <section className="rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <div className={clsx(
                'flex h-8 w-8 items-center justify-center rounded-xl border',
                precheck?.passed
                  ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                  : 'border-red-200 bg-red-50 text-red-700'
              )}>
                <Shield size={15} />
              </div>
              <div>
                <div className="text-[10px] font-extrabold uppercase tracking-[0.18em] text-slate-400">Precheck</div>
                <div className="text-[13px] font-black tracking-tight text-slate-800">
                  前置预检
                  {precheck && (
                    <span className="ml-2 font-mono text-xs font-bold text-slate-400">
                      {passedCount}/{precheckItems.length}
                    </span>
                  )}
                </div>
              </div>
            </div>
            <div className="flex items-center gap-1.5">
              {precheck && (
                <span className={clsx(
                  'rounded-md border px-2 py-0.5 font-mono text-[11px] font-bold',
                  precheck.passed
                    ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                    : 'border-red-200 bg-red-50 text-red-700'
                )}>
                  {precheck.passed ? 'PASS' : 'FAIL'}
                </span>
              )}
              <button
                type="button"
                onClick={onRefreshPrecheck}
                disabled={precheckLoading}
                title="刷新预检"
                className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-500 transition-colors hover:border-[#007aff]/35 hover:text-[#007aff] disabled:opacity-50"
              >
                <RefreshCw size={12} className={precheckLoading ? 'animate-spin' : ''} />
              </button>
              {precheck && (
                <button
                  type="button"
                  onClick={() => setPrecheckExpanded((prev) => !prev)}
                  title={showPrecheckDetails ? '收起明细' : '展开明细'}
                  className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-500 transition-colors hover:border-[#007aff]/35 hover:text-[#007aff]"
                >
                  {showPrecheckDetails ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
                </button>
              )}
            </div>
          </div>

          <Spin spinning={precheckLoading}>
            {precheck ? (
              <div className="mt-3 space-y-2.5">
                <div className="flex items-center justify-between rounded-xl bg-slate-50 px-3 py-2 text-[11px]">
                  <span className="font-semibold text-slate-500">行情数据截止日</span>
                  <span className="font-mono font-bold text-slate-800">{precheck.data_trade_date || '—'}</span>
                </div>
                {showPrecheckDetails && (
                  <div className="grid grid-cols-2 gap-1.5">
                    {precheckItems.map((item) => {
                      const displayLabel = item.label.replace(/^QuantDB\s+/i, '');
                      return (
                        <div
                          key={item.key}
                          className="flex items-center justify-between rounded-xl border border-slate-200/70 bg-slate-50/70 px-2.5 py-1.5"
                        >
                          <div className="flex min-w-0 items-center gap-1.5">
                            <span className={clsx('h-1.5 w-1.5 shrink-0 rounded-full', item.passed ? 'bg-emerald-500' : 'bg-red-500')} />
                            <span className="truncate text-[11px] font-semibold text-slate-700" title={displayLabel}>
                              {displayLabel}
                            </span>
                          </div>
                          {item.passed ? (
                            <CheckCircle2 size={12} className="shrink-0 text-emerald-600" />
                          ) : (
                            <AlertCircle size={12} className="shrink-0 text-red-600" />
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            ) : (
              <div className="mt-3 flex justify-center py-3">
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={<span className="text-xs">暂无预检</span>} />
              </div>
            )}
          </Spin>
        </section>

        {/* 3. 当前模拟生效批次（独立卡片，不显示模型长别名） */}
        <section className="rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm">
          <div className="mb-2.5 flex items-center justify-between">
            <span className="text-xs font-black tracking-tight text-slate-800">当前模拟生效批次</span>
            <span className={clsx(
              'inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-[10px] font-bold uppercase',
              isEffective
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-slate-200 bg-slate-50 text-slate-400'
            )}>
              <span className={clsx('h-1.5 w-1.5 rounded-full', isEffective ? 'bg-emerald-500' : 'bg-slate-300')} />
              {isEffective ? 'Active' : 'Inactive'}
            </span>
          </div>
          <Spin spinning={latestInferenceRunLoading}>
            {isEffective && latestInferenceRun ? (
              <div className="rounded-xl border border-slate-200/80 bg-[#f6f8fa] px-3 py-2.5">
                <div className="flex items-center justify-between gap-2 text-[11px]">
                  <span className="truncate font-mono font-bold text-slate-800" title={latestInferenceRun.run_id}>
                    {latestInferenceRun.run_id}
                  </span>
                  <span className="shrink-0 rounded-md border border-slate-200/70 bg-[#f2f2f7] px-1.5 py-0.5 font-mono text-[10px] font-bold text-[#007aff]">
                    {latestInferenceRun.prediction_trade_date}
                  </span>
                </div>
                <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px] text-slate-400">
                  <span>更新时间</span>
                  <span className="shrink-0 font-mono text-slate-500">{formatPanelDateTime(latestInferenceRun.updated_at)}</span>
                </div>
              </div>
            ) : (
              <div className="flex items-center justify-center gap-2 rounded-xl border border-dashed border-slate-200 bg-slate-50/70 px-3 py-2.5 text-xs text-slate-400">
                <Clock size={14} className="shrink-0 text-slate-300" />
                <span>暂无当日生效推理批次</span>
              </div>
            )}
          </Spin>
        </section>

        {/* 4. 自动生产补齐（独立卡片） */}
        <section className="rounded-[22px] border border-slate-200/80 bg-white p-4 shadow-sm">
          <div className="flex items-center justify-between gap-3">
            <div className="flex min-w-0 items-center gap-2.5">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border border-slate-200/70 bg-[#f2f2f7] text-[#007aff]">
                <RefreshCw size={14} />
              </div>
              <div className="min-w-0">
                <div className="text-xs font-black text-slate-800">自动生产补齐</div>
                <div className="truncate text-[11px] text-slate-400">工作日 06:00–16:30 每 30 分钟补齐默认模型缺口</div>
              </div>
            </div>
            <span className={clsx(
              'shrink-0 rounded-md border px-2 py-0.5 text-[10px] font-bold',
              isDefault
                ? 'border-slate-200/70 bg-[#f2f2f7] text-[#007aff]'
                : 'border-slate-200 bg-slate-50 text-slate-500'
            )}>
              {isDefault ? '已纳入' : '非默认'}
            </span>
          </div>
        </section>
      </div>

      {/* 右栏：信号结果主舞台（4 联居中指标卡 + 大盘分析曲线 + 5 列等宽居中排行榜） */}
      <div className="custom-scrollbar flex min-h-0 min-w-0 flex-1 flex-col gap-4 xl:overflow-y-auto xl:pr-1">
        {/* 顶部 4 联指标卡 */}
        <div className="grid shrink-0 grid-cols-2 gap-3 lg:grid-cols-4">
          <div className="rounded-[20px] border border-slate-200/80 bg-white px-4 py-3.5 shadow-sm">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-bold text-slate-500">本次信号数</span>
              <BarChart3 size={14} className="text-[#007aff]" />
            </div>
            <div className="mt-2 text-center font-mono text-2xl font-black tracking-tight text-slate-800">
              {lastRun?.signals_count != null ? lastRun.signals_count.toLocaleString('zh-CN') : '—'}
            </div>
          </div>

          <div className="rounded-[20px] border border-slate-200/80 bg-white px-4 py-3.5 shadow-sm">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-bold text-slate-500">正分标的</span>
              <span className="h-2 w-2 rounded-full bg-red-500" />
            </div>
            <div className="mt-2 text-center font-mono text-2xl font-black tracking-tight text-red-600">
              {dist?.positive_count != null ? dist.positive_count.toLocaleString('zh-CN') : '—'}
            </div>
          </div>

          <div className="rounded-[20px] border border-slate-200/80 bg-white px-4 py-3.5 shadow-sm">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-bold text-slate-500">负分标的</span>
              <span className="h-2 w-2 rounded-full bg-emerald-500" />
            </div>
            <div className="mt-2 text-center font-mono text-2xl font-black tracking-tight text-emerald-600">
              {dist?.negative_count != null ? dist.negative_count.toLocaleString('zh-CN') : '—'}
            </div>
          </div>

          <div className="rounded-[20px] border border-slate-200/80 bg-white px-4 py-3.5 shadow-sm">
            <div className="flex items-center justify-between">
              <span className="text-[11px] font-bold text-slate-500">截面均分</span>
              <TrendingUp size={14} className="text-[#007aff]" />
            </div>
            <div
              className={clsx(
                'mt-2 text-center font-mono text-2xl font-black tracking-tight',
                scoreMean == null ? 'text-slate-400' : scoreMean >= 0 ? 'text-red-600' : 'text-emerald-600'
              )}
            >
              {scoreMean != null ? scoreMean.toFixed(4) : '—'}
            </div>
          </div>
        </div>

        {/* 大盘分析曲线（近 90 交易日全市场均分时序） */}
        <MarketRegimePanel
          modelId={model.model_id}
          compact
          refreshKey={`${regimeRefreshSeq}:${coverageRefreshSeq}`}
        />

        {/* 核心大卡：5 列等宽居中截面信号排行榜 */}
        <section className="flex min-h-[380px] flex-1 flex-col overflow-hidden rounded-[22px] border border-slate-200/80 bg-white p-5 shadow-sm">
          <div className="mb-3 flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-3.5">
            <div>
              <div className="flex items-center gap-2">
                <span className="text-[11px] font-extrabold uppercase tracking-[0.2em] text-slate-400">
                  Signal ranking
                </span>
                {rankingResult && (
                  <span className="rounded-md border border-slate-200/70 bg-[#f2f2f7] px-2 py-0.5 font-mono text-[11px] font-bold text-[#007aff]">
                    {rankingResult.target_date} · 共 {rankingResult.rankings.length} 只
                  </span>
                )}
              </div>
              <h2 className="m-0 mt-1 text-base font-black tracking-tight text-slate-800">
                截面信号排行榜
                <span className="ml-2 text-xs font-medium text-slate-400">展示前 200 · 点击查看 K 线与模型打分</span>
              </h2>
            </div>

            <div className="flex items-center gap-2">
              <div className="flex items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 transition-colors focus-within:border-[#007aff]/40 focus-within:bg-white">
                <Search size={13} className="shrink-0 text-slate-400" />
                <input
                  type="text"
                  value={rankingKeyword}
                  onChange={(e) => setRankingKeyword(e.target.value)}
                  placeholder="筛选代码 / 名称 / 行业"
                  className="w-40 !border-0 !bg-transparent !p-0 !shadow-none !ring-0 text-xs font-semibold text-slate-700 placeholder:text-slate-400 focus:outline-none"
                />
              </div>
            </div>
          </div>

          {rankingLoading ? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2">
              <Spin />
              <span className="text-xs text-slate-400">正在加载推理排名…</span>
            </div>
          ) : topRankings.length > 0 ? (
            <div className="custom-scrollbar flex-1 min-h-0 overflow-y-auto overscroll-contain">
              {/* 5 列等宽居中吸顶表头 */}
              <div className="sticky top-0 z-10 mb-2 grid grid-cols-5 items-center gap-2 border-b border-slate-100 bg-white/95 px-3 py-2 text-center text-[11px] font-bold uppercase tracking-wider text-slate-400 backdrop-blur-xs">
                <span>排名</span>
                <span>代码</span>
                <span>名称</span>
                <span>行业</span>
                <span>模型得分</span>
              </div>
              <div className="flex flex-col gap-1.5">
                {topRankings.map((r) => (
                  <div
                    key={r.code}
                    role="button"
                    tabIndex={0}
                    onClick={() => setMiniStock(r)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        setMiniStock(r);
                      }
                    }}
                    title="点击查看 K 线与模型分数"
                    className={clsx(
                      'grid cursor-pointer grid-cols-5 items-center gap-2 overflow-hidden whitespace-nowrap rounded-2xl border px-3 py-2.5 text-center transition-all focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#007aff]',
                      r.rank <= 3
                        ? 'border-slate-200/90 bg-white shadow-sm hover:border-[#007aff]/25 hover:bg-[#f2f7ff]/40'
                        : 'border-slate-100 bg-white hover:border-slate-200 hover:bg-slate-50/80'
                    )}
                  >
                    <div className="flex justify-center">
                      {r.rank === 1 ? (
                        <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-red-500 font-mono text-[11px] font-black text-white shadow-sm">
                          1
                        </span>
                      ) : r.rank === 2 ? (
                        <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-red-400 font-mono text-[11px] font-black text-white shadow-sm">
                          2
                        </span>
                      ) : r.rank === 3 ? (
                        <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-red-50 font-mono text-[11px] font-black text-red-600 ring-1 ring-red-200">
                          3
                        </span>
                      ) : r.rank <= 10 ? (
                        <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-[#f2f2f7] font-mono text-[11px] font-bold text-[#007aff] ring-1 ring-slate-200/70">
                          {r.rank}
                        </span>
                      ) : (
                        <span className="inline-flex h-6 min-w-6 items-center justify-center font-mono text-xs font-semibold tabular-nums text-slate-400">
                          {r.rank}
                        </span>
                      )}
                    </div>
                    <span className="truncate font-mono text-xs font-bold text-slate-800">{r.code}</span>
                    <span className="truncate text-xs font-semibold text-slate-700">
                      {r.name || '—'}
                    </span>
                    <div className="flex justify-center overflow-hidden">
                      <span className="inline-block max-w-full truncate rounded-full bg-slate-100 px-2.5 py-0.5 text-[11px] font-medium text-slate-600">
                        {r.industry || '—'}
                      </span>
                    </div>
                    <div className="flex items-center justify-center gap-1.5">
                      <span
                        className={clsx(
                          'font-mono text-sm font-bold tabular-nums',
                          r.score >= 0 ? 'text-red-500' : 'text-emerald-600'
                        )}
                      >
                        {r.score.toFixed(4)}
                      </span>
                      {r.signal === 'buy' ? (
                        <span className="inline-flex h-4 w-4 items-center justify-center rounded-full bg-red-50 text-[10px] font-black text-red-500">↑</span>
                      ) : r.signal === 'sell' ? (
                        <span className="inline-flex h-4 w-4 items-center justify-center rounded-full bg-emerald-50 text-[10px] font-black text-emerald-600">↓</span>
                      ) : null}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <div className="flex flex-1 flex-col items-center justify-center rounded-2xl border border-dashed border-slate-200 bg-slate-50/70 py-10">
              <TrendingUp size={22} className="mb-2 text-slate-300" />
              <div className="text-xs font-bold text-slate-500">
                {rankingKeyword.trim() ? '没有匹配的标的' : '在左侧发射台执行单日推理后，这里将实时呈现截面排行榜'}
              </div>
              <div className="mt-1 text-[11px] text-slate-400">支持点击任意标的查看 K 线与历史模型打分</div>
            </div>
          )}
        </section>
      </div>

      {/* 点排名行 → 精简版个股终端弹窗 */}
      <StockMiniTerminalModal
        open={!!miniStock}
        onClose={() => setMiniStock(null)}
        symbol={miniStock?.code ?? ''}
        name={miniStock?.name}
        modelId={rankingResult?.model_id}
        asOfDate={rankingResult?.inference_date}
      />
    </div>
  );
};


export const MetricCard: React.FC<{ label: string; value: any; digits?: number; color?: string; isLarge?: boolean }> = ({
  label, value, digits = 3, color = 'text-slate-800', isLarge = false,
}) => (
  <div className="bg-white border border-slate-100 rounded-2xl p-4 shadow-sm hover:shadow-md transition-shadow flex min-h-[112px] flex-col items-center justify-center text-center">
    <Text className="text-xs text-slate-500 font-bold uppercase tracking-widest block mb-1 w-full text-center">{label}</Text>
    <Text className={clsx('font-black tracking-tighter block w-full', isLarge ? 'text-2xl' : 'text-xl', color)}>
      {value === null || value === undefined ? '—' : typeof value === 'number' ? value.toFixed(digits) : value}
    </Text>
  </div>
);

export const TimeItem: React.FC<{
  label: string;
  range: [string, string];
  color: string;
  percent: number;
  days: number;
  note: string;
  surface: string;
  border: string;
  text: string;
}> = ({
  label, range, color, percent, days, note, surface, border, text,
}) => (
  <div className={clsx('relative overflow-hidden rounded-2xl border p-4 shadow-sm transition-shadow hover:shadow-md', surface, border)}>
    <div className={clsx('absolute inset-x-0 top-0 h-1', color)} />
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <div className={clsx('h-2.5 w-2.5 rounded-full flex-shrink-0', color)} />
          <Text className={clsx('text-[10px] font-black uppercase tracking-[0.22em] truncate', text)}>{label}</Text>
        </div>
        <div className="mt-2 text-xs text-slate-500 leading-relaxed">{note}</div>
      </div>
      <Tag className="m-0 rounded-full border-0 bg-white text-slate-700 font-bold">{percent}%</Tag>
    </div>

    <div className="mt-4 grid grid-cols-2 gap-2">
      <InfoCell label="FROM" value={range[0]} />
      <InfoCell label="TO" value={range[1]} />
    </div>

    <div className="mt-3 flex items-center justify-between">
      <span className="text-[10px] font-black uppercase tracking-[0.22em] text-slate-400">区间长度</span>
      <span className="text-xs font-black text-slate-800">{days} 天</span>
    </div>
  </div>
);

export const InfoCell: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <div className="rounded-xl border border-slate-200 bg-white px-3 py-2">
    <Text className="block text-[9px] font-black uppercase tracking-[0.22em] text-slate-400">{label}</Text>
    <Text className="mt-1 block text-[11px] font-black text-slate-800 font-mono">{value}</Text>
  </div>
);

// ── 生产监控：滚动 IC + 漂移告警 ──────────────────────────────────────────────
function MiniSparkline({ values, color }: { values: number[]; color: string }) {
  if (values.length < 2) {
    return <Text type="secondary" className="text-xs">暂无数据</Text>;
  }
  const w = 280, h = 56, pad = 4;
  const min = Math.min(...values), max = Math.max(...values);
  const range = max - min || 1;
  const pts = values.map((v, i) => {
    const x = pad + (i / (values.length - 1)) * (w - pad * 2);
    const y = h - pad - ((v - min) / range) * (h - pad * 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  return (
    <svg width={w} height={h} className="overflow-visible">
      <polyline points={pts} fill="none" stroke={color} strokeWidth={1.8} strokeLinejoin="round" />
      <circle cx={pad + (w - pad * 2)} cy={h - pad - ((values[values.length - 1] - min) / range) * (h - pad * 2)} r={2.5} fill={color} />
    </svg>
  );
}

export const ProductionMonitorPanel: React.FC<{ model: UserModelRecord }> = ({ model }) => {
  const [loading, setLoading] = useState(true);
  const [quality, setQuality] = useState<any>(null);
  const [error, setError] = useState<string>('');

  const load = useCallback(() => {
    if (!model?.model_id) return;
    setLoading(true);
    setError('');
    modelTrainingService.getModelQuality(model.model_id, 60)
      .then((d) => setQuality(d))
      .catch((e: any) => setError(e?.message ?? '加载失败'))
      .finally(() => setLoading(false));
  }, [model?.model_id]);

  useEffect(() => { load(); }, [load]);

  const items: any[] = quality?.items ?? [];
  const summary: any = quality?.summary ?? {};
  const rankIcs = items.map((it: any) => it.rank_ic).filter((v: any) => v !== null && v !== undefined) as number[];
  const coverages = items.map((it: any) => it.coverage).filter((v: any) => v !== null && v !== undefined) as number[];
  const dates = items.map((it: any) => it.trade_date);

  const driftColor = summary.drift_status === 'healthy' ? 'emerald'
    : summary.drift_status === 'data_issue' ? 'orange' : 'red';

  return (
    <div className="space-y-4">
      {error && <Alert type="warning" showIcon message="生产数据加载失败" description={error} className="rounded-xl" />}
      {!error && loading && <div className="py-8 text-center"><Spin /></div>}
      {!error && !loading && items.length === 0 && (
        <Empty description="暂无生产数据。默认模型每日补全后，次日回填真实 IC（滞后 5 个交易日）" />
      )}
      {!error && !loading && items.length > 0 && (
        <>
          {/* 漂移告警横幅 */}
          {summary.drift_status !== 'healthy' && (
            <Alert
              type="error"
              showIcon
              message={`漂移告警：${summary.drift_status === 'degraded' ? '信号可能失效' : summary.drift_status === 'drifted' ? '信号衰减' : '数据问题'}`}
              description={summary.drift_reasons?.join('；') ?? ''}
              className="rounded-xl border-red-200"
            />
          )}
          {summary.drift_status === 'healthy' && (
            <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-2.5 text-xs font-bold text-emerald-700">
              ✓ 模型运行健康：近{Math.min(rankIcs.length, 20)}日 Rank IC 正常
            </div>
          )}

          {/* 指标卡 */}
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
            <MetricCard label="生产天数" value={`${summary.days ?? 0} 天`} />
            <MetricCard label="Rank IC 均值" value={summary.rank_ic_mean !== null && summary.rank_ic_mean !== undefined ? summary.rank_ic_mean.toFixed(4) : '—'} color={summary.rank_ic_mean != null && summary.rank_ic_mean > 0 ? 'text-emerald-600' : 'text-red-500'} />
            <MetricCard label="30日 ICIR" value={summary.rank_icir_30d != null ? summary.rank_icir_30d.toFixed(3) : '—'} />
            <MetricCard label="覆盖率" value={summary.coverage_mean != null ? `${(summary.coverage_mean * 100).toFixed(0)}%` : '—'} />
          </div>

          {/* 滚动 IC 曲线 */}
          <div className="rounded-2xl border border-slate-200 bg-white p-4">
            <div className="flex items-center justify-between mb-3">
              <Text className="text-[10px] font-black uppercase tracking-[0.22em] text-slate-400">滚动 Rank IC 曲线</Text>
              <Text type="secondary" className="text-[10px] font-mono">{dates[0]} ~ {dates[dates.length - 1]}</Text>
            </div>
            <MiniSparkline values={rankIcs} color={summary.rank_ic_mean != null && summary.rank_ic_mean >= 0 ? '#10b981' : '#ef4444'} />
            <div className="mt-3 flex gap-4 text-[10px] text-slate-400">
              <span>数据截至 {dates[dates.length - 1]}（真实 IC 滞后 5 交易日）</span>
              {coverages.length > 0 && <span>覆盖率 {Math.min(...coverages).toFixed(2)}~{Math.max(...coverages).toFixed(2)}</span>}
            </div>
          </div>
        </>
      )}
    </div>
  );
};


const ROLLING_LIVE_STATUSES = ['pending', 'provisioning', 'running', 'waiting_callback'];

/** 参数值短格式：对象只显示摘要（完整值进 Tooltip title）。 */
const fmtParamValue = (v: unknown): string => {
  if (v === null || v === undefined || v === '') return '—';
  if (typeof v === 'boolean') return v ? '开' : '关';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : String(Math.round(v * 10000) / 10000);
  if (typeof v === 'object') {
    const keys = Object.keys(v as Record<string, unknown>);
    if (Array.isArray(v)) return `${(v as unknown[]).length} 项`;
    return keys.length > 0 ? `${keys.length} 项` : '—';
  }
  return String(v);
};

/** 参数值完整格式（Tooltip 用）。 */
const fmtParamFull = (v: unknown): string => {
  if (v === null || v === undefined || v === '') return '—';
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
};

const sameParamValue = (a: unknown, b: unknown): boolean =>
  JSON.stringify(a ?? null) === JSON.stringify(b ?? null);

interface CompareRow {
  group: string;
  label: string;
  original: unknown;
  target: unknown;
  changed: boolean;
}

const WINDOW_LABELS: Record<string, string> = {
  train_start: '训练开始', train_end: '训练结束',
  valid_start: '验证开始', valid_end: '验证结束',
  test_start: '测试开始', test_end: '测试结束',
};

/** 原/目标扁平对照行：窗口六边界 + 名称 + 其余标量；对象型（超参包/预处理/context）只比摘要。 */
const buildCompareRows = (original: RollingParamSet, target: RollingParamSet): CompareRow[] => {
  const rows: CompareRow[] = [];
  const w0 = original.window ?? {};
  const w1 = target.window ?? {};
  (Object.keys(WINDOW_LABELS) as Array<keyof RollingRetrainWindow>).forEach((k) => {
    const a = w0[k] ?? '';
    const b = w1[k] ?? '';
    rows.push({ group: '时间切分', label: WINDOW_LABELS[k], original: a, target: b, changed: !sameParamValue(a, b) });
  });
  const push = (group: string, label: string, a: unknown, b: unknown) => {
    rows.push({ group, label, original: a, target: b, changed: !sameParamValue(a, b) });
  };
  push('模型', '展示名', original.display_name, target.display_name);
  push('模型', '模型类型', original.model_type, target.model_type);
  const h0 = original.hyperparams ?? {};
  const h1 = target.hyperparams ?? {};
  Object.keys(h1).forEach((k) => {
    const a = (h0 as Record<string, unknown>)[k];
    const b = (h1 as Record<string, unknown>)[k];
    if (typeof b === 'object' && b !== null) return; // 超参包（xgb/catboost/dl）太长，只在摘要说明
    push('模型', k, a, b);
  });
  const t0 = (original.target ?? {}) as Record<string, unknown>;
  const t1 = (target.target ?? {}) as Record<string, unknown>;
  push('目标', '预测跨度(天)', t0.target_horizon_days, t1.target_horizon_days);
  push('目标', '目标模式', t0.target_mode, t1.target_mode);
  push('目标', '标签公式', t0.label_formula, t1.label_formula);
  const tr0 = (original.training ?? {}) as Record<string, unknown>;
  const tr1 = (target.training ?? {}) as Record<string, unknown>;
  push('训练', '特征数', original.feature_count, target.feature_count);
  push('训练', '自动特征过滤', tr0.auto_feature_filter, tr1.auto_feature_filter);
  push('训练', '训练节点', tr0.node_id, tr1.node_id);
  push('训练', '最长耗时(分)', tr0.max_time_minutes, tr1.max_time_minutes);
  const f0 = (original.factor ?? { source: '', catalog_version: '' });
  const f1 = (target.factor ?? { source: '', catalog_version: '' });
  push('因子', '因子源', f0.source, f1.source);
  push('因子', '目录版本', f0.catalog_version, f1.catalog_version);
  return rows;
};

/** 对照表：参数 / 原值 / 新值；默认只看差异，可展开全部。 */
const RollingCompareTable: React.FC<{
  original: RollingParamSet;
  target: RollingParamSet;
  shiftMonths: number;
  latestDate: string;
}> = ({ original, target, shiftMonths, latestDate }) => {
  const [showAll, setShowAll] = useState(false);
  const rows = buildCompareRows(original, target);
  const changed = rows.filter((r) => r.changed);
  const visible = showAll ? rows : changed;
  const columns = [
    { title: '参数', dataIndex: 'label', key: 'label', width: 150, align: 'center' as const,
      render: (_: unknown, r: CompareRow) => (
        <span>{r.label}</span>
      ) },
    { title: '原值', dataIndex: 'original', key: 'original', width: 260, align: 'center' as const,
      ellipsis: true,
      render: (_: unknown, r: CompareRow) => (
        <Tooltip title={fmtParamFull(r.original)}>
          <span className="font-mono text-slate-600">{fmtParamValue(r.original)}</span>
        </Tooltip>
      ) },
    { title: `新值（+${shiftMonths}月，截至${latestDate}）`, dataIndex: 'target', key: 'target', align: 'center' as const,
      ellipsis: true,
      render: (_: unknown, r: CompareRow) => (
        <Tooltip title={fmtParamFull(r.target)}>
          <span className={clsx('font-mono', r.changed ? 'text-slate-800 font-bold' : 'text-slate-600')}>
            {fmtParamValue(r.target)}
          </span>
        </Tooltip>
      ) },
  ];
  return (
    <div className="rounded-2xl border border-slate-100/60 bg-white/70 p-4">
      <div className="flex items-center gap-2 mb-3">
        <Text className="text-xs font-black text-slate-700">参数对照</Text>
        <Tag color={changed.length > 0 ? 'blue' : undefined} className="text-[10px]">
          {changed.length > 0 ? `${changed.length} 项变化` : '与原始一致'}
        </Tag>
        <span className="flex-1" />
        <Button type="link" size="small" className="text-[11px] p-0 h-auto" onClick={() => setShowAll(!showAll)}>
          {showAll ? '只看差异' : `查看全部 ${rows.length} 项`}
        </Button>
      </div>
      <Table
        size="small"
        tableLayout="fixed"
        rowKey={(r: CompareRow) => `${r.group}.${r.label}`}
        columns={columns as any}
        dataSource={visible}
        pagination={false}
        locale={{ emptyText: '无差异（参数与原始完全一致）' }}
        rowClassName={(r: CompareRow) => (r.changed ? 'rolling-row-changed' : '')}
      />
      <div className="mt-2 text-[11px] text-slate-400">
        超参包（xgb/catboost/dl）、截面预处理、context 等长文本未逐项列出——提交时与原任务完全一致；特征清单
        <span className="font-mono font-bold text-slate-500"> {target.feature_count} 项</span>复用原目录，
        详见原模型「模型详情」。
      </div>
    </div>
  );
};

/** 滚动重训：读原任务全部参数整体平移窗口，以最新数据为基准重训并自动注册新模型 */
export const RollingRetrainPanel: React.FC<{
  model: UserModelRecord;
  onModelRegistered: (modelId: string) => void;
}> = ({ model, onModelRegistered }) => {
  const [preview, setPreview] = useState<RollingRetrainPreview | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState('');
  const [shiftMonths, setShiftMonths] = useState<number | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [runId, setRunId] = useState<string | null>(null);
  const [runStatus, setRunStatus] = useState<ModelTrainingRunStatus | null>(null);

  const hasSource = Boolean(model.source_run_id);

  const loadPreview = useCallback(async (shift?: number | null) => {
    if (!model.model_id || !model.source_run_id) return;
    setPreviewLoading(true);
    setPreviewError('');
    try {
      const data = await modelTrainingService.getRollingRetrainPreview(
        model.model_id,
        typeof shift === 'number' ? shift : undefined,
      );
      setPreview(data);
    } catch (err: any) {
      setPreview(null);
      const detail = err?.response?.data?.detail;
      setPreviewError(String(detail || err?.message || '加载滚动预览失败'));
    } finally {
      setPreviewLoading(false);
    }
  }, [model.model_id, model.source_run_id]);

  useEffect(() => {
    setPreview(null);
    setPreviewError('');
    setRunId(null);
    setRunStatus(null);
    void loadPreview();
  }, [model.model_id, loadPreview]);

  const handleRegistered = useCallback(async (rid: string) => {
    try {
      const resp = await modelTrainingService.listUserModels(true);
      const fresh = (resp.items ?? []).find((m) => m.source_run_id === rid);
      if (fresh) {
        message.success(`滚动重训完成，新模型 ${fresh.model_id} 已自动注册`);
        onModelRegistered(fresh.model_id);
      } else {
        message.warning('训练完成，但未在模型列表中找到新模型，请手动刷新');
      }
    } catch {
      message.warning('训练完成，刷新模型列表失败，请手动刷新');
    }
  }, [onModelRegistered]);

  useEffect(() => {
    if (!runId) return;
    let alive = true;
    const tick = async () => {
      try {
        const s = await modelTrainingService.getTrainingRun(runId);
        if (!alive) return false;
        setRunStatus(s);
        if (s.isCompleted || !ROLLING_LIVE_STATUSES.includes(s.status)) {
          if (s.status === 'completed') void handleRegistered(runId);
          else if (s.status) message.error(`滚动重训${s.status}，详见日志`);
          return false;
        }
      } catch { /* 下次 tick 重试 */ }
      return true;
    };
    void tick();
    const timer = window.setInterval(() => {
      void tick().then((cont) => { if (!cont) window.clearInterval(timer); });
    }, 3000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [runId, handleRegistered]);

  const handleSubmit = async () => {
    if (submitting) return;
    setSubmitting(true);
    try {
      const resp = await modelTrainingService.submitRollingRetrain(model.model_id, {
        shift_months: shiftMonths,
      });
      setRunId(resp.runId);
      setRunStatus(null);
      message.success(`滚动重训已提交：${resp.runId}`);
    } catch (err: any) {
      const detail = err?.response?.data?.detail;
      message.error(`提交失败：${String(detail || err?.message || '未知错误')}`);
    } finally {
      setSubmitting(false);
    }
  };

  if (!hasSource) {
    return <Empty description="该模型没有训练溯源 run，无法滚动重训（只能重训经本平台训练入库的模型）" />;
  }

  const running = runId != null && runStatus != null && ROLLING_LIVE_STATUSES.includes(runStatus.status);

  return (
    <div className="space-y-4 pt-6 pb-2">
      <div className="flex gap-4 px-1">
        <div className="glass-panel flex-1 rounded-2xl p-4 border border-slate-100/50 flex items-center gap-3">
          <div className="bg-[#f2f2f7] p-2.5 rounded-xl text-[#007aff]">
            <RefreshCw size={20} />
          </div>
          <div>
            <Text className="text-[10px] text-slate-400 font-black uppercase tracking-widest block mb-0.5">基准模型</Text>
            <Text className="text-sm font-mono font-bold text-slate-700">{modelDisplayName(model)}</Text>
            <Text className="text-[10px] text-slate-400 font-mono block">源任务 {model.source_run_id}</Text>
            {preview && preview.param_source === 'dir' && (
              <Tag color="orange" className="text-[10px] mt-1">参数来自模型目录重建</Tag>
            )}
          </div>
        </div>
        <div className="glass-panel rounded-2xl p-4 border border-slate-100/50 shrink-0">
          <Text className="text-[10px] text-slate-400 font-black uppercase tracking-widest block text-center mb-1.5">前移月数（空 = 按最新数据 auto）</Text>
          <div className="flex items-center gap-2">
            <div className="flex items-center gap-1">
              <InputNumber
                min={1}
                max={120}
                value={shiftMonths}
                placeholder="auto"
                onChange={(v) => setShiftMonths(typeof v === 'number' ? v : null)}
                disabled={previewLoading || submitting || running}
                className="w-20"
              />
              <span className="text-[11px] text-slate-400">月</span>
            </div>
            <Button size="small" onClick={() => void loadPreview(shiftMonths)} loading={previewLoading}>
              刷新预览
            </Button>
          </div>
        </div>
      </div>

      {previewError && (() => {
        // 人话与技术细节分离：括号内的 ssh/rsync 原文进 Tooltip，主行只留结论
        const cut = previewError.indexOf('（');
        const headline = cut > 0 ? previewError.slice(0, cut).trim() : previewError;
        const tech = cut > 0 ? previewError.slice(cut).trim() : '';
        return (
          <div className="mx-1 rounded-xl border border-slate-200/70 bg-slate-50/60 px-3.5 py-2.5 flex items-start gap-2">
            <AlertCircle size={14} className="text-slate-400 shrink-0 mt-0.5" />
            <div className="min-w-0">
              <Text className="text-xs font-bold text-slate-600 block">无法滚动</Text>
              <Tooltip title={tech || undefined}>
                <Text className="text-[11px] text-slate-500 leading-relaxed block">
                  {headline}{tech ? '（详情悬停查看）' : ''}
                </Text>
              </Tooltip>
            </div>
          </div>
        );
      })()}
      {previewLoading && <div className="py-8 text-center"><Spin /></div>}
      {preview && preview.original && preview.target && (
        <div className="px-1">
          <RollingCompareTable
            original={preview.original}
            target={preview.target}
            shiftMonths={preview.shift_months}
            latestDate={preview.latest_date}
          />
        </div>
      )}
      {(preview?.warnings ?? []).length > 0 && (
        <div className="mx-1 rounded-xl border border-slate-200/70 bg-slate-50/60 px-3.5 py-2.5 flex items-start gap-2">
          <AlertCircle size={14} className="text-slate-400 shrink-0 mt-0.5" />
          <div className="min-w-0 space-y-1">
            {(preview?.warnings ?? []).map((w, i) => (
              <Text key={i} className="text-[11px] text-slate-500 leading-relaxed block">{w}</Text>
            ))}
          </div>
        </div>
      )}

      <div className="px-1">
        <Button
          type="primary"
          icon={<Play size={14} />}
          loading={submitting}
          disabled={!preview || previewLoading || running}
          onClick={() => void handleSubmit()}
        >
          {running ? '训练中…' : '提交滚动重训'}
        </Button>
      </div>

      {runId && (
        <div className="glass-panel rounded-2xl border border-slate-100/50 p-4 mx-1">
          <div className="flex items-center gap-3 mb-2">
            {runStatus && ROLLING_LIVE_STATUSES.includes(runStatus.status)
              ? <Spin size="small" />
              : runStatus?.status === 'completed'
                ? <CheckCircle2 size={16} className="text-emerald-500" />
                : <Clock size={16} className="text-slate-400" />}
            <Text className="text-xs font-mono text-slate-500">{runId}</Text>
            <Text className="text-xs font-black text-slate-700 uppercase">{runStatus?.status ?? 'pending'}</Text>
            {runStatus && (
              <div className="flex-1 min-w-0">
                <Progress percent={runStatus.progress ?? 0} size="small" showInfo={false} />
              </div>
            )}
          </div>
          {runStatus?.logs && (
            <pre className="max-h-48 overflow-y-auto custom-scrollbar text-[10px] font-mono bg-slate-900/90 text-slate-200 rounded-xl p-3 whitespace-pre-wrap">
              {String(runStatus.logs).slice(-3000)}
            </pre>
          )}
        </div>
      )}
    </div>
  );
};
