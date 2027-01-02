import React from 'react';
import {
  Calendar,
  Download,
  HardDrive,
  Heart,
  Layers,
  ShieldCheck,
} from 'lucide-react';
import { Button, Tag, Tooltip } from 'antd';
import { clsx } from 'clsx';
import { HubExtraMetrics, HubModelItem } from '../../services/modelHubService';

interface ModelHubCardProps {
  model: HubModelItem;
  onViewDetail: (model: HubModelItem) => void;
  onImport: (model: HubModelItem) => void;
  onLike?: (modelId: string) => void;
  importing?: boolean;
}

export const ModelHubCard: React.FC<ModelHubCardProps> = ({
  model,
  onViewDetail,
  onImport,
  onLike,
  importing = false,
}) => {
  const fmtNum = (v: unknown, digits = 2) =>
    typeof v === 'number' && Number.isFinite(v) ? v.toFixed(digits) : '—';
  const fmtPct = (v: unknown, digits = 1) =>
    typeof v === 'number' && Number.isFinite(v) ? `${(v * 100).toFixed(digits)}%` : '—';

  const extraMetrics: HubExtraMetrics =
    model.extra_metrics && typeof model.extra_metrics === 'object'
      ? model.extra_metrics
      : {};
  const evaluation = extraMetrics.evaluation;
  const volatilityRaw = extraMetrics.volatility ?? extraMetrics.annual_volatility;
  const winRateRaw = extraMetrics.win_rate ?? extraMetrics.winRate;
  const totalTradesRaw = extraMetrics.total_trades;
  const excessReturnRaw =
    typeof extraMetrics.excess_return === 'number' && Number.isFinite(extraMetrics.excess_return)
      ? extraMetrics.excess_return
      : typeof extraMetrics.total_return === 'number' &&
          Number.isFinite(extraMetrics.total_return) &&
          typeof extraMetrics.benchmark_return === 'number' &&
          Number.isFinite(extraMetrics.benchmark_return)
        ? extraMetrics.total_return - extraMetrics.benchmark_return
        : undefined;

  const formattedSize = (bytes?: number) => {
    if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return '—';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  const getMarketLabel = (m: string) => {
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

  const factorCount = Array.isArray(model.factors_summary)
    ? model.factors_summary.length
    : model.factors_summary?.count ?? model.factors_summary?.items?.length;

  return (
    <div className="group relative rounded-[22px] border border-slate-200 bg-white p-4 shadow-sm hover:border-[#007aff]/35 transition-colors duration-150 flex flex-col justify-between">
      {/* 顶部标签与标题 */}
      <div>
        <div className="flex items-start justify-between gap-2 mb-2">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-1 mb-1.5">
              <Tag className="!m-0 !text-[10px] !px-1.5 !py-0 !rounded-md !bg-[#f2f2f7] !text-[#007aff] !border-transparent font-bold shrink-0">
                {getMarketLabel(model.market)}
              </Tag>
              <Tag className="!m-0 !text-[10px] !px-1.5 !py-0 !rounded-md !bg-slate-100 !text-slate-700 !border-slate-200 font-bold shrink-0">
                {(model.algorithm || '').toLowerCase()}
              </Tag>
              <Tag className="!m-0 !text-[10px] !px-1.5 !py-0 !rounded-md !bg-slate-50 !text-slate-600 !border-slate-200 shrink-0 font-mono">
                {model.target_horizon || 'T+5'}
              </Tag>
              {model.is_verified && (
                <Tooltip title="官方已验真策略">
                  <span className="inline-flex items-center gap-0.5 text-[10px] text-emerald-700 bg-emerald-50 px-1.5 py-0.5 rounded-md font-semibold shrink-0 border border-emerald-200">
                    <ShieldCheck size={10} /> 验真
                  </span>
                </Tooltip>
              )}
              {evaluation?.batch && (
                <Tooltip
                  title={`统一评估区间：${evaluation.start_date || '—'} ~ ${evaluation.end_date || '—'}`}
                >
                  <span className="inline-flex items-center text-[10px] text-emerald-700 bg-emerald-50 px-1.5 py-0.5 rounded-md font-medium shrink-0 border border-emerald-200 font-mono">
                    {evaluation.batch}
                  </span>
                </Tooltip>
              )}
              {typeof factorCount === 'number' && factorCount > 0 && (
                <span className="text-[10px] text-slate-400 font-medium inline-flex items-center gap-0.5">
                  <Layers size={10} /> {factorCount} 因子
                </span>
              )}
            </div>
            <h4
              onClick={() => onViewDetail(model)}
              className="text-sm font-bold text-slate-800 group-hover:text-[#007aff] transition-colors truncate cursor-pointer !mb-0"
              title={model.name}
            >
              {model.name}
            </h4>
          </div>

          <button
            type="button"
            onClick={() => onLike?.(model.id)}
            className="text-slate-400 hover:text-red-600 hover:bg-red-50 rounded-lg px-1.5 py-1 transition-colors shrink-0 inline-flex items-center gap-1 text-[11px]"
            title="点赞"
          >
            <Heart size={13} />
            {model.likes_count > 0 && <span className="font-mono">{model.likes_count}</span>}
          </button>
        </div>

        {/* 策略描述 */}
        <p className="text-xs text-slate-500 line-clamp-1 leading-relaxed mb-3">
          {model.description ||
            (evaluation?.start_date
              ? `标准回测 ${evaluation.start_date} ~ ${evaluation.end_date || '最新'} · ${
                  evaluation.params?.strategy_type || 'standard_topk'
                }`
              : '创作者暂未填写详细描述。')}
        </p>

        {/* 核心指标 8 宫格（浅底纯色） */}
        <div className="grid grid-cols-2 gap-x-3 gap-y-2 bg-[#f6f8fa] rounded-xl p-3 mb-3 border border-slate-200/70">
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">夏普比率 (Sharpe)</div>
            <div
              className={clsx(
                'text-sm font-black font-mono',
                typeof model.sharpe_ratio === 'number' && model.sharpe_ratio >= 1
                  ? 'text-[#007aff]'
                  : typeof model.sharpe_ratio === 'number' && model.sharpe_ratio < 0
                    ? 'text-emerald-700'
                    : 'text-slate-800',
              )}
            >
              {fmtNum(model.sharpe_ratio, 2)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">测试集 IC / Rank IC</div>
            <div className="text-sm font-black text-slate-800 font-mono">
              {fmtNum(model.test_ic, 3)} / {fmtNum(model.rank_ic, 3)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">年化收益率</div>
            <div
              className={clsx(
                'text-xs font-black font-mono',
                typeof model.annual_return === 'number' && model.annual_return > 0
                  ? 'text-red-600'
                  : typeof model.annual_return === 'number' && model.annual_return < 0
                    ? 'text-emerald-700'
                    : 'text-slate-700',
              )}
            >
              {fmtPct(model.annual_return, 1)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">最大回撤</div>
            <div className="text-xs font-black text-slate-700 font-mono">
              {fmtPct(model.max_drawdown, 1)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">卡玛比率 (Calmar)</div>
            <div className="text-xs font-black text-slate-800 font-mono">
              {fmtNum(model.calmar_ratio, 2)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">胜率 / 波动率</div>
            <div className="text-xs font-bold text-slate-700 font-mono">
              {fmtPct(winRateRaw, 1)} / {fmtPct(volatilityRaw, 1)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">超额收益</div>
            <div
              className={clsx(
                'text-xs font-bold font-mono',
                typeof excessReturnRaw === 'number' && excessReturnRaw > 0
                  ? 'text-red-600'
                  : typeof excessReturnRaw === 'number' && excessReturnRaw < 0
                    ? 'text-emerald-700'
                    : 'text-slate-700',
              )}
            >
              {fmtPct(excessReturnRaw, 1)}
            </div>
          </div>
          <div>
            <div className="text-[10px] text-slate-400 font-semibold">
              {evaluation?.inference_max_date ? '推理最新日' : '成交笔数'}
            </div>
            <div className="text-xs font-bold text-slate-700 font-mono">
              {evaluation?.inference_max_date
                ? evaluation.inference_max_date
                : typeof totalTradesRaw === 'number'
                  ? `${totalTradesRaw} 笔`
                  : '—'}
            </div>
          </div>
        </div>
      </div>

      {/* 底部作者与操作 */}
      <div>
        <div className="flex items-center justify-between text-[11px] text-slate-400 border-t border-slate-100 pt-2.5 mb-3">
          <div className="flex items-center gap-1.5 truncate max-w-[130px]" title={model.author_username}>
            <div className="w-4 h-4 rounded-full bg-[#f2f2f7] text-[#007aff] border border-slate-200/70 flex items-center justify-center text-[9px] font-black shrink-0">
              {model.author_username?.charAt(0)?.toUpperCase() || 'U'}
            </div>
            <span className="truncate font-medium text-slate-600">{model.author_username}</span>
          </div>

          <div className="flex items-center gap-2.5 text-[10px]">
            <span className="inline-flex items-center gap-0.5 font-mono">
              <Download size={11} /> {model.downloads_count || 0}
            </span>
            <span className="inline-flex items-center gap-0.5 font-mono">
              <HardDrive size={11} /> {formattedSize(model.file_size_bytes)}
            </span>
            {model.updated_at && (
              <span className="hidden sm:inline-flex items-center gap-0.5 font-mono" title="最近更新时间">
                <Calendar size={10} /> {String(model.updated_at).slice(5, 10)}
              </span>
            )}
          </div>
        </div>

        <div className="flex gap-2">
          <Button
            size="small"
            shape="round"
            className="flex-1 !rounded-full border-slate-200 text-slate-700 hover:text-[#007aff] hover:border-[#007aff]/30 font-bold text-xs h-8"
            onClick={() => onViewDetail(model)}
          >
            查看完整详情
          </Button>
          <Button
            type="primary"
            size="small"
            shape="round"
            icon={<Download size={12} />}
            loading={importing}
            className="flex-1 !rounded-full !border-transparent !bg-[#f2f2f7] hover:!bg-[#e5e5ea] !text-[#007aff] hover:!text-[#0066d6] !font-bold text-xs h-8 !shadow-none"
            onClick={() => onImport(model)}
          >
            一键导入
          </Button>
        </div>
      </div>
    </div>
  );
};
