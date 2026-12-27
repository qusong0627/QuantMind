import type { BacktestResult } from '../../services/backtestService';
import { modelIdToDisplayName } from '../../pages/modelRegistryUtils';

type BacktestWithModel = BacktestResult & {
  model_name?: string | null;
  model_display_name?: string | null;
  config?: Record<string, any>;
};

/** 是否为内部模型 ID（mdl_... / sys_...），而不是人类可读名称 */
export function isRawModelId(value?: string | null): boolean {
  const raw = String(value || '').trim();
  return /^(mdl_|sys[-_])/i.test(raw) && !/\s/.test(raw);
}

/** 模型 ID 的短展示形式：取末两段 hash，避免整串内部 ID 铺满表格 */
export function shortenModelId(value: string): string {
  const raw = String(value || '').trim();
  const parts = raw.split('_').filter(Boolean);
  if (parts.length >= 4) return parts.slice(-2).join('_');
  return raw.length > 16 ? raw.slice(-12) : raw;
}

/**
 * 回测模型名称统一解析（历史列表 / 详情 / 对比 / 高级分析共用）。
 *
 * 1. 优先使用后端返回的展示名（model_display_name / 已解析的 model_name）；
 * 2. 任何来源若仍是 mdl_... 原始 ID，则先尝试映射表，再退化为短 ID，
 *    绝不把完整内部 ID 直接渲染到界面上。
 */
export function resolveBacktestModelName(backtest: BacktestResult | null | undefined): string {
  if (!backtest) return '-';
  const ext = backtest as BacktestWithModel;
  const config = ext.config || {};
  const params = config.strategy_params || {};
  const candidates = [
    ext.model_display_name,
    config.model_display_name,
    ext.model_name,
    config.model_name,
    config.display_name,
    params.model_display_name,
    params.model_name,
    params.signal_name,
    config.model_id,
    params.model_id,
  ]
    .map((value) => String(value || '').trim())
    .filter(Boolean);

  if (candidates.length === 0) return '-';

  const display = candidates.find((value) => !isRawModelId(value));
  if (display) {
    const mapped = modelIdToDisplayName(display);
    return mapped && mapped !== display ? mapped : display;
  }

  const rawId = candidates[0];
  const mapped = modelIdToDisplayName(rawId);
  if (mapped && mapped !== rawId) return mapped;
  return shortenModelId(rawId);
}
