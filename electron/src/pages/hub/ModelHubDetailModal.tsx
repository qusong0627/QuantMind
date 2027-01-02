import React, { useEffect, useId, useMemo, useState } from 'react';
import { Button, Input, Modal, Spin, Tag, Tooltip, message } from 'antd';
import {
  Activity,
  AlertTriangle,
  BarChart3,
  Calendar,
  CheckCircle2,
  Copy,
  Database,
  Download,
  HardDrive,
  Heart,
  Layers,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  TrendingUp,
} from 'lucide-react';
import { clsx } from 'clsx';
import {
  HubDriftFeature,
  HubEvaluationMeta,
  HubExtraMetrics,
  HubModelItem,
  HubTrainMeta,
  modelHubService,
} from '../../services/modelHubService';

interface ModelHubDetailModalProps {
  model: HubModelItem | null;
  open: boolean;
  onClose: () => void;
  onImport: (model: HubModelItem) => void;
  onLike?: (modelId: string) => void;
  importing?: boolean;
}

const fmtNum = (v: unknown, digits = 2): string =>
  typeof v === 'number' && Number.isFinite(v) ? v.toFixed(digits) : '—';

const fmtPct = (v: unknown, digits = 1): string =>
  typeof v === 'number' && Number.isFinite(v) ? `${(v * 100).toFixed(digits)}%` : '—';

const fmtInt = (v: unknown): string =>
  typeof v === 'number' && Number.isFinite(v) ? Math.round(v).toLocaleString() : '—';

const fmtMoney = (v: unknown): string => {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—';
  if (Math.abs(v) >= 1e8) return `${(v / 1e8).toFixed(2)} 亿`;
  if (Math.abs(v) >= 1e4) return `${(v / 1e4).toFixed(2)} 万`;
  return v.toLocaleString(undefined, { maximumFractionDigits: 2 });
};

const fmtSize = (bytes?: number): string => {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
};

const fmtDate = (iso?: string): string => {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
  return d.toLocaleDateString('zh-CN');
};

const fmtMarket = (m?: string): string => {
  switch ((m || '').toUpperCase()) {
    case 'CN':
      return 'A股';
    case 'HK':
      return '港股';
    case 'US':
      return '美股';
    case 'CRYPTO':
      return '加密';
    case 'FUTURES':
      return '期货';
    case 'CUSTOM':
      return '自定义';
    default:
      return m || 'CN';
  }
};

interface InteractiveEquityChartProps {
  curve: Array<{ date: string; value: number; benchmark?: number }>;
  loading?: boolean;
}

const InteractiveEquityChart: React.FC<InteractiveEquityChartProps> = ({ curve, loading }) => {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const rawUid = useId();
  const uid = rawUid.replace(/:/g, '');

  const stats = useMemo(() => {
    if (!curve || curve.length < 2) return null;
    const values = curve.map((p) => p.value);
    const startVal = values[0];
    const endVal = values[values.length - 1];
    let minVal = values[0];
    let maxVal = values[0];
    let peak = values[0];
    const drawdowns: number[] = [];

    for (const v of values) {
      if (v < minVal) minVal = v;
      if (v > maxVal) maxVal = v;
      if (v > peak) peak = v;
      drawdowns.push(peak > 0 ? (v - peak) / peak : 0);
    }

    const pad = (maxVal - minVal) * 0.08 || Math.abs(startVal) * 0.02 || 1;
    const yMin = minVal - pad;
    const yMax = maxVal + pad;
    const yRange = yMax - yMin || 1;
    const totalRet = startVal > 0 ? (endVal - startVal) / startVal : 0;

    return { startVal, endVal, minVal, maxVal, yMin, yMax, yRange, totalRet, drawdowns };
  }, [curve]);

  if (loading && (!curve || curve.length < 2)) {
    return (
      <div className="h-56 w-full flex flex-col items-center justify-center bg-[#fafbfc] rounded-xl border border-slate-200 gap-2">
        <Spin size="small" />
        <span className="text-xs text-slate-400">正在加载完整净值曲线...</span>
      </div>
    );
  }

  if (!stats || curve.length < 2) {
    return (
      <div className="h-44 w-full flex items-center justify-center bg-[#fafbfc] rounded-xl border border-slate-200 text-xs text-slate-400">
        暂无历史回测净值曲线数据
      </div>
    );
  }

  const width = 820;
  const height = 210;
  const padL = 62;
  const padR = 16;
  const padT = 14;
  const padB = 26;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const toX = (i: number) => padL + (i / (curve.length - 1)) * plotW;
  const toY = (v: number) => padT + plotH - ((v - stats.yMin) / stats.yRange) * plotH;

  const zeroY = toY(stats.startVal);
  const clampedZeroY = Math.max(padT, Math.min(padT + plotH, zeroY));
  const points = curve.map((p, i) => `${toX(i).toFixed(1)},${toY(p.value).toFixed(1)}`).join(' ');
  const firstX = toX(0).toFixed(1);
  const lastX = toX(curve.length - 1).toFixed(1);
  const linePath = curve
    .map((p, i) => `${i === 0 ? 'M' : 'L'}${toX(i).toFixed(1)},${toY(p.value).toFixed(1)}`)
    .join(' ');
  const areaPath = `${linePath} L${lastX},${clampedZeroY.toFixed(1)} L${firstX},${clampedZeroY.toFixed(1)} Z`;

  const aboveGradId = `eq-above-grad-${uid}`;
  const belowGradId = `eq-below-grad-${uid}`;
  const aboveClipId = `eq-above-clip-${uid}`;
  const belowClipId = `eq-below-clip-${uid}`;

  const aboveClipH = Math.max(0, clampedZeroY - (padT - 2));
  const belowClipH = Math.max(0, padT + plotH + 2 - clampedZeroY);
  const aboveColor = '#dc2626';
  const belowColor = '#059669';

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => {
    const val = stats.yMin + t * stats.yRange;
    return { val, y: toY(val) };
  });

  const xTickIndexes = Array.from(
    new Set([
      0,
      Math.floor((curve.length - 1) * 0.25),
      Math.floor((curve.length - 1) * 0.5),
      Math.floor((curve.length - 1) * 0.75),
      curve.length - 1,
    ]),
  );

  const activeIdx = hoverIdx !== null && hoverIdx >= 0 && hoverIdx < curve.length ? hoverIdx : curve.length - 1;
  const activePt = curve[activeIdx];
  const activeRet = stats.startVal > 0 ? (activePt.value - stats.startVal) / stats.startVal : 0;
  const activeDd = stats.drawdowns[activeIdx] || 0;
  const activeStrokeColor = activePt.value >= stats.startVal ? aboveColor : belowColor;

  const handleMouseMove = (e: React.MouseEvent<SVGSVGElement>) => {
    const svg = e.currentTarget;
    const ctm = svg.getScreenCTM();
    let svgX: number;
    if (ctm) {
      const pt = svg.createSVGPoint();
      pt.x = e.clientX;
      pt.y = e.clientY;
      svgX = pt.matrixTransform(ctm.inverse()).x;
    } else {
      const rect = svg.getBoundingClientRect();
      svgX = ((e.clientX - rect.left) / rect.width) * width;
    }
    const ratio = Math.max(0, Math.min(1, (svgX - padL) / plotW));
    setHoverIdx(Math.round(ratio * (curve.length - 1)));
  };

  return (
    <div className="w-full bg-white rounded-xl border border-slate-200 p-4 shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-3 text-xs">
        <div className="flex flex-wrap items-center gap-3">
          <span className="font-bold text-slate-800">{activePt.date}</span>
          <span className="text-slate-500">
            净值 <strong className="text-slate-800 font-mono">{fmtMoney(activePt.value)}</strong>
          </span>
          <span className="text-slate-500">
            区间收益{' '}
            <strong className={clsx('font-mono', activeRet >= 0 ? 'text-red-600' : 'text-emerald-700')}>
              {activeRet >= 0 ? '+' : ''}
              {(activeRet * 100).toFixed(2)}%
            </strong>
          </span>
          <span className="text-slate-500">
            动态回撤 <strong className="text-slate-700 font-mono">{(activeDd * 100).toFixed(2)}%</strong>
          </span>
        </div>
        <div className="flex items-center gap-3 text-[11px] text-slate-400">
          <span>起: {fmtMoney(stats.startVal)}</span>
          <span>高: {fmtMoney(stats.maxVal)}</span>
          <span>低: {fmtMoney(stats.minVal)}</span>
          <span>共 {curve.length} 个交易日</span>
        </div>
      </div>

      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="w-full h-52 select-none cursor-crosshair"
        onMouseMove={handleMouseMove}
        onMouseLeave={() => setHoverIdx(null)}
      >
        <defs>
          {/* 0 轴以上：红色渐变（顶部较深、靠近 0 轴淡出） */}
          <linearGradient
            id={aboveGradId}
            gradientUnits="userSpaceOnUse"
            x1="0"
            y1={padT}
            x2="0"
            y2={Math.max(padT + 1, clampedZeroY)}
          >
            <stop offset="0%" stopColor={aboveColor} stopOpacity="0.24" />
            <stop offset="100%" stopColor={aboveColor} stopOpacity="0.02" />
          </linearGradient>

          {/* 0 轴以下：绿色渐变（靠近 0 轴淡出、底部较深） */}
          <linearGradient
            id={belowGradId}
            gradientUnits="userSpaceOnUse"
            x1="0"
            y1={clampedZeroY}
            x2="0"
            y2={Math.max(clampedZeroY + 1, padT + plotH)}
          >
            <stop offset="0%" stopColor={belowColor} stopOpacity="0.02" />
            <stop offset="100%" stopColor={belowColor} stopOpacity="0.24" />
          </linearGradient>

          <clipPath id={aboveClipId}>
            <rect x={padL - 2} y={padT - 2} width={plotW + 4} height={aboveClipH} />
          </clipPath>
          <clipPath id={belowClipId}>
            <rect x={padL - 2} y={clampedZeroY} width={plotW + 4} height={belowClipH} />
          </clipPath>
        </defs>

        {/* 水平网格线与 Y 轴刻度 */}
        {yTicks.map((tk, i) => (
          <g key={i}>
            <line
              x1={padL}
              y1={tk.y}
              x2={width - padR}
              y2={tk.y}
              stroke="#e2e8f0"
              strokeDasharray="3 3"
              strokeWidth="1"
            />
            <text
              x={padL - 8}
              y={tk.y + 3}
              textAnchor="end"
              fontSize="10"
              fill="#94a3b8"
              fontFamily="monospace"
            >
              {fmtMoney(tk.val)}
            </text>
          </g>
        ))}

        {/* 初始资金参考线（0 轴） */}
        <line
          x1={padL}
          y1={clampedZeroY}
          x2={width - padR}
          y2={clampedZeroY}
          stroke="#94a3b8"
          strokeDasharray="4 4"
          strokeWidth="1"
        />

        {/* 0 轴以上：红色渐变面积 + 红色边缘线条 */}
        {aboveClipH > 0 && (
          <g clipPath={`url(#${aboveClipId})`}>
            <path d={areaPath} fill={`url(#${aboveGradId})`} />
            <polyline
              fill="none"
              stroke={aboveColor}
              strokeWidth="2.2"
              strokeLinecap="round"
              strokeLinejoin="round"
              points={points}
            />
          </g>
        )}

        {/* 0 轴以下：绿色渐变面积 + 绿色边缘线条 */}
        {belowClipH > 0 && (
          <g clipPath={`url(#${belowClipId})`}>
            <path d={areaPath} fill={`url(#${belowGradId})`} />
            <polyline
              fill="none"
              stroke={belowColor}
              strokeWidth="2.2"
              strokeLinecap="round"
              strokeLinejoin="round"
              points={points}
            />
          </g>
        )}

        {/* 悬浮标尺与焦点 */}
        {hoverIdx !== null && (
          <g>
            <line
              x1={toX(activeIdx)}
              y1={padT}
              x2={toX(activeIdx)}
              y2={height - padB}
              stroke="#6366f1"
              strokeDasharray="3 3"
              strokeWidth="1"
            />
            <circle
              cx={toX(activeIdx)}
              cy={toY(activePt.value)}
              r="4"
              fill="#ffffff"
              stroke={activeStrokeColor}
              strokeWidth="2.2"
            />
          </g>
        )}

        {/* X 轴日期刻度 */}
        {xTickIndexes.map((idx) => (
          <text
            key={idx}
            x={toX(idx)}
            y={height - 6}
            textAnchor={idx === 0 ? 'start' : idx === curve.length - 1 ? 'end' : 'middle'}
            fontSize="10"
            fill="#94a3b8"
            fontFamily="monospace"
          >
            {curve[idx]?.date}
          </text>
        ))}
      </svg>
    </div>
  );
};

export const ModelHubDetailModal: React.FC<ModelHubDetailModalProps> = ({
  model,
  open,
  onClose,
  onImport,
  onLike,
  importing = false,
}) => {
  const [detail, setDetail] = useState<HubModelItem | null>(model);
  const [detailLoading, setDetailLoading] = useState(false);
  const [factorFilter, setFactorFilter] = useState('');

  useEffect(() => {
    if (!open || !model) {
      setDetail(model);
      setFactorFilter('');
      return;
    }
    setDetail(model);
    let cancelled = false;
    setDetailLoading(true);
    modelHubService
      .getModelDetail(model.id)
      .then((full) => {
        if (!cancelled && full) {
          setDetail(full);
        }
      })
      .catch((err) => {
        console.warn('拉取模型完整详情失败，回退列表快照:', err);
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, model]);

  const activeModel = detail || model;
  if (!activeModel) return null;

  const extra: HubExtraMetrics =
    activeModel.extra_metrics && typeof activeModel.extra_metrics === 'object'
      ? activeModel.extra_metrics
      : {};
  const evaluation: HubEvaluationMeta | undefined = extra.evaluation;
  const evalParams = evaluation?.params || {};
  const trainMeta: HubTrainMeta | undefined = extra.train_meta;
  const drift = trainMeta?.drift;

  const factorList: string[] = Array.isArray(activeModel.factors_summary)
    ? activeModel.factors_summary
    : (activeModel.factors_summary as { items?: string[] } | undefined)?.items || [];

  const filteredFactors = factorFilter.trim()
    ? factorList.filter((f) => f.toLowerCase().includes(factorFilter.trim().toLowerCase()))
    : factorList;

  const winRate = extra.win_rate ?? extra.winRate;
  const volatility = extra.volatility ?? extra.annual_volatility;
  const excessReturn =
    typeof extra.excess_return === 'number' && Number.isFinite(extra.excess_return)
      ? extra.excess_return
      : typeof extra.total_return === 'number' &&
          Number.isFinite(extra.total_return) &&
          typeof extra.benchmark_return === 'number' &&
          Number.isFinite(extra.benchmark_return)
        ? extra.total_return - extra.benchmark_return
        : undefined;
  const curve = Array.isArray(activeModel.equity_curve) ? activeModel.equity_curve : [];

  // 汇总 train / val / test 分段指标
  const segmentKeys = ['train', 'val', 'test'] as const;
  const segmentMetricNames = Array.from(
    new Set(
      segmentKeys.flatMap((seg) => {
        const obj = extra[seg] || (trainMeta?.metrics as Record<string, Record<string, unknown>> | undefined)?.[seg];
        return obj && typeof obj === 'object' ? Object.keys(obj) : [];
      }),
    ),
  );

  const copyText = (txt: string, label: string) => {
    navigator.clipboard?.writeText(txt).then(() => message.success(`已复制${label}`));
  };

  const driftStatusStyle = (overall?: string) => {
    const s = (overall || '').toLowerCase();
    if (s === 'severe' || s === 'high') {
      return 'bg-red-50 text-red-700 border-red-200';
    }
    if (s === 'warning' || s === 'medium') {
      return 'bg-amber-50 text-amber-700 border-amber-200';
    }
    return 'bg-emerald-50 text-emerald-700 border-emerald-200';
  };

  const primaryKpis = [
    {
      label: '夏普比率 (Sharpe)',
      value: fmtNum(activeModel.sharpe_ratio, 2),
      tone:
        typeof activeModel.sharpe_ratio === 'number' && activeModel.sharpe_ratio >= 1
          ? 'text-[#007aff]'
          : typeof activeModel.sharpe_ratio === 'number' && activeModel.sharpe_ratio < 0
            ? 'text-emerald-700'
            : 'text-slate-800',
    },
    {
      label: '年化收益率',
      value: fmtPct(activeModel.annual_return, 1),
      tone:
        typeof activeModel.annual_return === 'number' && activeModel.annual_return > 0
          ? 'text-red-600'
          : typeof activeModel.annual_return === 'number' && activeModel.annual_return < 0
            ? 'text-emerald-700'
            : 'text-slate-800',
    },
    {
      label: '区间总收益',
      value: fmtPct(extra.total_return, 1),
      tone:
        typeof extra.total_return === 'number' && extra.total_return > 0
          ? 'text-red-600'
          : typeof extra.total_return === 'number' && extra.total_return < 0
            ? 'text-emerald-700'
            : 'text-slate-800',
    },
    {
      label: '最大回撤',
      value: fmtPct(activeModel.max_drawdown, 1),
      tone: 'text-slate-800',
    },
    {
      label: '卡玛比率 (Calmar)',
      value: fmtNum(activeModel.calmar_ratio, 2),
      tone: 'text-slate-800',
    },
    {
      label: '测试集 IC / Rank IC',
      value: `${fmtNum(activeModel.test_ic, 3)} / ${fmtNum(activeModel.rank_ic, 3)}`,
      tone: 'text-slate-800',
    },
  ];

  const secondaryKpis = [
    { label: '胜率', fullLabel: '胜率 (Win Rate)', value: fmtPct(winRate, 1) },
    { label: '盈亏比', fullLabel: '盈亏比 (Profit Factor)', value: fmtNum(extra.profit_factor, 2) },
    { label: '年化波动率', fullLabel: '年化波动率', value: fmtPct(volatility, 1) },
    { label: '总成交笔数', fullLabel: '总成交笔数', value: fmtInt(extra.total_trades) },
    { label: '超额收益', fullLabel: '超额收益', value: fmtPct(excessReturn, 1) },
    { label: 'CAPM Alpha', fullLabel: 'CAPM Alpha', value: fmtPct(extra.alpha, 1) },
    { label: 'Beta 系数', fullLabel: 'Beta 系数', value: fmtNum(extra.beta, 2) },
    { label: '信息比率', fullLabel: '信息比率 (IR)', value: fmtNum(extra.information_ratio, 2) },
    { label: '基准收益', fullLabel: '同期基准收益', value: fmtPct(extra.benchmark_return, 1) },
    { label: 'PSI 漂移', fullLabel: 'PSI 漂移', value: fmtNum(drift?.max_psi ?? activeModel.psi, 3) },
  ];

  return (
    <Modal
      open={open}
      onCancel={onClose}
      centered
      width={980}
      destroyOnHidden
      styles={{
        content: {
          borderRadius: 22,
          padding: 0,
          overflow: 'hidden',
          backgroundColor: '#f6f8fa',
        },
        header: {
          marginBottom: 0,
          padding: '18px 24px',
          backgroundColor: '#ffffff',
          borderBottom: '1px solid #e2e8f0',
        },
        body: {
          padding: '20px 24px',
          maxHeight: '72vh',
          overflowY: 'auto',
          backgroundColor: '#f4f6f8',
        },
        footer: {
          marginTop: 0,
          padding: '14px 24px',
          backgroundColor: '#ffffff',
          borderTop: '1px solid #e2e8f0',
        },
      }}
      title={
        <div className="pr-8">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-base font-black text-slate-800">{activeModel.name}</span>
            <Tag className="!m-0 !rounded-md !bg-[#f2f2f7] !text-[#007aff] !border-transparent font-bold text-[11px]">
              {fmtMarket(activeModel.market)}
            </Tag>
            <Tag className="!m-0 !rounded-md !bg-slate-100 !text-slate-700 !border-slate-200 font-bold text-[11px]">
              {activeModel.algorithm}
            </Tag>
            <Tag className="!m-0 !rounded-md !bg-slate-100 !text-slate-700 !border-slate-200 font-mono text-[11px]">
              {activeModel.target_horizon || 'T+5'}
            </Tag>
            <Tag className="!m-0 !rounded-md !bg-slate-100 !text-slate-600 !border-slate-200 text-[11px]">
              {activeModel.target_mode || '—'}
            </Tag>
            {evaluation?.batch && (
              <Tag className="!m-0 !rounded-md !bg-emerald-50 !text-emerald-700 !border-emerald-200 font-semibold text-[11px]">
                标准评估 {evaluation.batch}
              </Tag>
            )}
            {activeModel.is_verified && (
              <Tag className="!m-0 !rounded-md !bg-emerald-50 !text-emerald-700 !border-emerald-200 font-bold text-[11px] inline-flex items-center gap-1">
                <ShieldCheck size={12} /> 官方验真
              </Tag>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-2 text-xs text-slate-500 font-normal">
            <span className="inline-flex items-center gap-1.5">
              <span className="w-5 h-5 rounded-full bg-[#f2f2f7] text-[#007aff] border border-slate-200/70 font-black flex items-center justify-center text-[10px]">
                {activeModel.author_username?.charAt(0)?.toUpperCase() || 'U'}
              </span>
              <span className="font-semibold text-slate-700">{activeModel.author_username}</span>
            </span>
            <button
              type="button"
              onClick={() => copyText(activeModel.id, '模型 ID')}
              className="inline-flex items-center gap-1 font-mono text-[11px] text-slate-400 hover:text-[#007aff] transition-colors"
              title="点击复制模型 ID"
            >
              {activeModel.id}
              <Copy size={11} />
            </button>
            <span className="inline-flex items-center gap-1">
              <Calendar size={12} className="text-slate-400" />
              发布 {fmtDate(activeModel.created_at)} · 更新 {fmtDate(activeModel.updated_at)}
            </span>
            <span className="inline-flex items-center gap-1">
              <HardDrive size={12} className="text-slate-400" />
              {fmtSize(activeModel.file_size_bytes)}
            </span>
            <span className="inline-flex items-center gap-1">
              <Download size={12} className="text-slate-400" />
              {activeModel.downloads_count || 0} 次导入
            </span>
          </div>
        </div>
      }
      footer={
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 text-xs text-slate-500">
            <Button
              shape="round"
              icon={<Heart size={14} />}
              className="!rounded-full border-slate-200 text-slate-600 hover:text-red-600 hover:border-red-200 font-semibold"
              onClick={() => onLike?.(activeModel.id)}
            >
              点赞 ({activeModel.likes_count || 0})
            </Button>
            {evaluation?.inference_max_date && (
              <span className="text-[11px] text-slate-500 bg-slate-100 px-2.5 py-1 rounded-md border border-slate-200">
                推理已补全至 <strong className="text-slate-700 font-mono">{evaluation.inference_max_date}</strong>
                {evaluation.inference_days ? `（共 ${evaluation.inference_days} 日）` : ''}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button shape="round" onClick={onClose} className="!rounded-full border-slate-200 text-slate-600 font-semibold px-4">
              关闭
            </Button>
            <Button
              type="primary"
              shape="round"
              icon={<Download size={14} />}
              loading={importing}
              className="!rounded-full !border-transparent !bg-[#f2f2f7] hover:!bg-[#e5e5ea] !text-[#007aff] hover:!text-[#0066d6] !font-bold px-5 !shadow-none"
              onClick={() => onImport(activeModel)}
            >
              一键导入为本地模型
            </Button>
          </div>
        </div>
      }
    >
      <div className="space-y-5">
        {/* 策略描述 */}
        {activeModel.description && (
          <div className="bg-white rounded-xl border border-slate-200 p-4 shadow-sm">
            <div className="text-[11px] font-bold uppercase tracking-[0.14em] text-slate-400 mb-1.5">
              策略逻辑与说明
            </div>
            <p className="text-xs text-slate-600 leading-relaxed whitespace-pre-wrap !mb-0">
              {activeModel.description}
            </p>
          </div>
        )}

        {/* 一、核心回测绩效 */}
        <section>
          <div className="flex items-center justify-between mb-2.5">
            <h4 className="text-xs font-bold uppercase tracking-[0.14em] text-slate-400 flex items-center gap-1.5 !mb-0">
              <BarChart3 size={13} className="text-[#007aff]" />
              核心回测绩效与风险指标
            </h4>
            {evaluation?.start_date && evaluation?.end_date && (
              <span className="text-[11px] font-mono text-slate-500">
                回测区间：{evaluation.start_date} ~ {evaluation.end_date}
              </span>
            )}
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5 mb-3">
            {primaryKpis.map((item) => (
              <div
                key={item.label}
                className="bg-white rounded-xl border border-slate-200 px-3 py-3 text-center shadow-sm"
              >
                <div className="text-[11px] text-slate-500 font-medium truncate">{item.label}</div>
                <div className={clsx('text-base font-black mt-1 font-mono', item.tone)}>{item.value}</div>
              </div>
            ))}
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-5 lg:grid-cols-10 gap-1 bg-white rounded-xl border border-slate-200 px-2 py-2.5 shadow-sm">
            {secondaryKpis.map((item) => (
              <div key={item.label} className="text-center px-0.5 min-w-0">
                <div className="text-[10px] text-slate-400 truncate" title={item.fullLabel}>
                  {item.label}
                </div>
                <div className="text-xs font-bold text-slate-700 mt-0.5 font-mono">{item.value}</div>
              </div>
            ))}
          </div>
        </section>

        {/* 二、回测净值曲线 */}
        <section>
          <div className="flex items-center justify-between mb-2.5">
            <h4 className="text-xs font-bold uppercase tracking-[0.14em] text-slate-400 flex items-center gap-1.5 !mb-0">
              <TrendingUp size={13} className="text-[#007aff]" />
              历史回测净值曲线（悬停查看每日明细）
            </h4>
            {detailLoading && (
              <span className="text-[11px] text-slate-400 inline-flex items-center gap-1">
                <Spin size="small" /> 同步最新详情中...
              </span>
            )}
          </div>
          <InteractiveEquityChart curve={curve} loading={detailLoading} />
        </section>

        {/* 三、标准评估参数口径 & 推理覆盖 */}
        {evaluation && (
          <section>
            <h4 className="text-xs font-bold uppercase tracking-[0.14em] text-slate-400 flex items-center gap-1.5 mb-2.5">
              <SlidersHorizontal size={13} className="text-[#007aff]" />
              标准评估口径与策略参数
            </h4>
            <div className="bg-white rounded-xl border border-slate-200 p-4 shadow-sm grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
              <div>
                <div className="text-[11px] text-slate-400">评估批次 / 时间</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  {evaluation.batch || '—'} · {fmtDate(evaluation.evaluated_at)}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">策略 / 持仓数</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  {evalParams.strategy_type || 'standard_topk'} · TopK={evalParams.topk ?? '—'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">调仓与换手控制</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  每 {evalParams.rebalance_days ?? '—'} 日 · n_drop={evalParams.n_drop ?? 0}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">基准指数</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  {String(evalParams.benchmark || 'SH000300').toUpperCase()}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">初始资金 / 股票池</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  {fmtMoney(evalParams.initial_capital)} · {evalParams.universe || 'all'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">佣金 / 印花税</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  {evalParams.commission !== undefined ? `${(Number(evalParams.commission) * 10000).toFixed(1)}‱` : '—'}{' '}
                  / {evalParams.stamp_duty !== undefined ? `${(Number(evalParams.stamp_duty) * 10000).toFixed(1)}‱` : '—'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">滑点冲击 / 过户费</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  {evalParams.impact_cost_coefficient !== undefined
                    ? `${(Number(evalParams.impact_cost_coefficient) * 10000).toFixed(1)}‱`
                    : '—'}{' '}
                  /{' '}
                  {evalParams.transfer_fee !== undefined
                    ? `${(Number(evalParams.transfer_fee) * 10000).toFixed(2)}‱`
                    : '—'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">推理覆盖区间</div>
                <div className="font-semibold text-slate-800 mt-0.5 font-mono">
                  最新 {evaluation.inference_max_date || '—'}（{evaluation.inference_days || 0} 日）
                </div>
              </div>
            </div>
          </section>
        )}

        {/* 四、训练元数据、分段指标与特征漂移诊断 */}
        {(trainMeta || segmentMetricNames.length > 0) && (
          <section className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {/* 训练配置与分段表现 */}
            <div className="bg-white rounded-xl border border-slate-200 p-4 shadow-sm space-y-3">
              <div className="text-xs font-bold uppercase tracking-[0.14em] text-slate-400 flex items-center gap-1.5">
                <Database size={13} className="text-[#007aff]" />
                训练配置与分段指标
              </div>

              {trainMeta && (
                <div className="grid grid-cols-2 gap-2.5 text-xs bg-[#fafbfc] p-3 rounded-lg border border-slate-200/70">
                  {trainMeta.train_start && (
                    <div>
                      <span className="text-[10px] text-slate-400 block">训练集区间</span>
                      <span className="font-mono text-slate-700 font-semibold">
                        {trainMeta.train_start} ~ {trainMeta.train_end || '—'}
                      </span>
                    </div>
                  )}
                  {trainMeta.val_start && (
                    <div>
                      <span className="text-[10px] text-slate-400 block">验证集区间</span>
                      <span className="font-mono text-slate-700 font-semibold">
                        {trainMeta.val_start} ~ {trainMeta.val_end || '—'}
                      </span>
                    </div>
                  )}
                  {trainMeta.test_start && (
                    <div>
                      <span className="text-[10px] text-slate-400 block">测试集区间</span>
                      <span className="font-mono text-slate-700 font-semibold">
                        {trainMeta.test_start} ~ {trainMeta.test_end || '—'}
                      </span>
                    </div>
                  )}
                  <div>
                    <span className="text-[10px] text-slate-400 block">数据源 / 特征数</span>
                    <span className="font-mono text-slate-700 font-semibold">
                      {trainMeta.data_source || trainMeta.factor_source || 'quantdb'} ·{' '}
                      {trainMeta.feature_count ?? factorList.length} 维
                    </span>
                  </div>
                  {trainMeta.best_iteration !== undefined && (
                    <div>
                      <span className="text-[10px] text-slate-400 block">最佳迭代轮次</span>
                      <span className="font-mono text-slate-700 font-semibold">{trainMeta.best_iteration}</span>
                    </div>
                  )}
                  {trainMeta.pool_id && (
                    <div>
                      <span className="text-[10px] text-slate-400 block">训练股票池</span>
                      <span className="font-mono text-slate-700 font-semibold">
                        {trainMeta.pool_id}
                        {trainMeta.pool_symbol_count ? ` (${trainMeta.pool_symbol_count})` : ''}
                      </span>
                    </div>
                  )}
                  {trainMeta.label_formula && (
                    <div className="col-span-2">
                      <span className="text-[10px] text-slate-400 block">目标标签公式</span>
                      <span className="font-mono text-[11px] text-slate-700 break-all">
                        {trainMeta.label_formula}
                      </span>
                    </div>
                  )}
                </div>
              )}

              {segmentMetricNames.length > 0 && (
                <div className="overflow-x-auto">
                  <table className="w-full text-xs border-collapse">
                    <thead>
                      <tr className="border-b border-slate-200 text-slate-400 text-[11px]">
                        <th className="text-left py-1.5 font-semibold">指标</th>
                        <th className="text-right py-1.5 font-semibold">Train</th>
                        <th className="text-right py-1.5 font-semibold">Val</th>
                        <th className="text-right py-1.5 font-semibold">Test</th>
                      </tr>
                    </thead>
                    <tbody>
                      {segmentMetricNames.map((metricKey) => (
                        <tr key={metricKey} className="border-b border-slate-100 last:border-none">
                          <td className="py-1.5 font-mono text-slate-600">{metricKey}</td>
                          {segmentKeys.map((seg) => {
                            const src =
                              extra[seg] ||
                              (trainMeta?.metrics as Record<string, Record<string, unknown>> | undefined)?.[seg];
                            const val = src && typeof src === 'object' ? src[metricKey] : undefined;
                            return (
                              <td key={seg} className="py-1.5 text-right font-mono text-slate-800">
                                {typeof val === 'number' ? fmtNum(val, 4) : '—'}
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            {/* 特征漂移诊断（PSI） */}
            <div className="bg-white rounded-xl border border-slate-200 p-4 shadow-sm space-y-3">
              <div className="flex items-center justify-between">
                <div className="text-xs font-bold uppercase tracking-[0.14em] text-slate-400 flex items-center gap-1.5">
                  <Activity size={13} className="text-[#007aff]" />
                  特征分布漂移诊断 (PSI)
                </div>
                {drift?.overall && (
                  <span
                    className={clsx(
                      'text-[11px] px-2 py-0.5 rounded-md border font-semibold',
                      driftStatusStyle(drift.overall),
                    )}
                  >
                    {drift.overall}
                  </span>
                )}
              </div>

              {drift ? (
                <>
                  <div className="grid grid-cols-3 gap-2 text-center text-xs">
                    <div className="bg-emerald-50 border border-emerald-200 rounded-lg py-2">
                      <div className="text-[10px] text-emerald-700">稳定特征</div>
                      <div className="font-black text-emerald-700 font-mono text-sm">
                        {drift.drift?.stable ?? '—'}
                      </div>
                    </div>
                    <div className="bg-amber-50 border border-amber-200 rounded-lg py-2">
                      <div className="text-[10px] text-amber-700">中度漂移</div>
                      <div className="font-black text-amber-700 font-mono text-sm">
                        {drift.drift?.medium ?? '—'}
                      </div>
                    </div>
                    <div className="bg-red-50 border border-red-200 rounded-lg py-2">
                      <div className="text-[10px] text-red-700">重度漂移</div>
                      <div className="font-black text-red-700 font-mono text-sm">
                        {drift.drift?.severe ?? '—'}
                      </div>
                    </div>
                  </div>

                  <div className="text-[11px] text-slate-500 flex flex-wrap gap-x-4 gap-y-1">
                    <span>
                      最大 PSI: <strong className="font-mono text-slate-800">{fmtNum(drift.max_psi, 4)}</strong>
                    </span>
                    {drift.baseline_start && (
                      <span>
                        基线窗: <span className="font-mono">{drift.baseline_start}~{drift.baseline_end}</span>
                      </span>
                    )}
                    {drift.recent_start && (
                      <span>
                        近期窗: <span className="font-mono">{drift.recent_start}~{drift.recent_end}</span>
                      </span>
                    )}
                  </div>

                  {Array.isArray(drift.top_drift_features) && drift.top_drift_features.length > 0 && (
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs border-collapse">
                        <thead>
                          <tr className="border-b border-slate-200 text-slate-400 text-[11px]">
                            <th className="text-left py-1 font-semibold">Top 漂移特征</th>
                            <th className="text-right py-1 font-semibold">PSI</th>
                            <th className="text-right py-1 font-semibold">级别</th>
                          </tr>
                        </thead>
                        <tbody>
                          {drift.top_drift_features.slice(0, 6).map((f: HubDriftFeature, idx: number) => (
                            <tr key={idx} className="border-b border-slate-100 last:border-none">
                              <td className="py-1 font-mono text-slate-700 truncate max-w-[200px]" title={f.feature}>
                                {f.feature || '—'}
                              </td>
                              <td className="py-1 text-right font-mono text-slate-800">{fmtNum(f.psi, 4)}</td>
                              <td className="py-1 text-right">
                                <span
                                  className={clsx(
                                    'text-[10px] px-1.5 py-0.5 rounded border',
                                    driftStatusStyle(f.level),
                                  )}
                                >
                                  {f.level || 'stable'}
                                </span>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </>
              ) : (
                <div className="h-32 flex flex-col items-center justify-center text-xs text-slate-400 bg-[#fafbfc] rounded-lg border border-slate-200/70 gap-1">
                  <AlertTriangle size={16} className="text-slate-300" />
                  <span>该模型暂未上报特征漂移诊断数据</span>
                </div>
              )}
            </div>
          </section>
        )}

        {/* 五、依赖特征与因子库清单 */}
        <section className="bg-white rounded-xl border border-slate-200 p-4 shadow-sm">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <div className="flex items-center gap-2">
              <h4 className="text-xs font-bold uppercase tracking-[0.14em] text-slate-400 flex items-center gap-1.5 !mb-0">
                <Layers size={13} className="text-[#007aff]" />
                依赖特征库 ({factorList.length > 0 ? `${factorList.length} 个因子` : '通用因子'})
              </h4>
              <span className="text-[11px] text-emerald-700 bg-emerald-50 border border-emerald-200 px-2 py-0.5 rounded-md inline-flex items-center gap-1 font-medium">
                <CheckCircle2 size={11} /> 兼容本地 QuantDB 因子库
              </span>
            </div>

            {factorList.length > 0 && (
              <div className="flex items-center gap-2">
                <Input
                  size="small"
                  allowClear
                  prefix={<Search size={12} className="text-slate-400" />}
                  placeholder="过滤因子名称..."
                  value={factorFilter}
                  onChange={(e) => setFactorFilter(e.target.value)}
                  className="w-44 rounded-lg text-xs"
                />
                <Tooltip title="复制全部因子清单">
                  <Button
                    size="small"
                    shape="round"
                    icon={<Copy size={12} />}
                    className="!rounded-full border-slate-200 text-slate-600"
                    onClick={() => copyText(factorList.join('\n'), `全部 ${factorList.length} 个因子`)}
                  >
                    复制
                  </Button>
                </Tooltip>
              </div>
            )}
          </div>

          {filteredFactors.length > 0 ? (
            <div className="flex flex-wrap gap-1.5 max-h-48 overflow-y-auto p-3 bg-[#fafbfc] rounded-lg border border-slate-200/70 custom-scrollbar">
              {filteredFactors.map((factor, idx) => (
                <Tag
                  key={`${factor}-${idx}`}
                  className="!m-0 !text-[11px] !px-2 !py-0.5 !rounded-md !bg-white !border-slate-200 !text-slate-700 font-mono"
                >
                  {factor}
                </Tag>
              ))}
            </div>
          ) : (
            <div className="text-xs text-slate-400 bg-[#fafbfc] p-4 rounded-lg text-center border border-slate-200/70">
              {factorList.length > 0 ? '未匹配到符合过滤条件的因子' : '使用默认量化核心因子集（量价、动量与微观结构）'}
            </div>
          )}
        </section>
      </div>
    </Modal>
  );
};

export default ModelHubDetailModal;
