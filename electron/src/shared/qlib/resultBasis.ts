import type { BacktestResultBasis } from '../../types/backtest/qlib';

export function describeSignalSource(config?: Record<string, unknown> | null) {
  const meta = config?.signal_meta as Record<string, unknown> | undefined;
  const provenance = meta?.prediction_provenance as Record<string, unknown> | undefined;
  const topk = config?.quantdb_topk as Record<string, unknown> | undefined;
  if (meta?.source === 'quantdb_topk' || topk?.factor) return '历史因子信号';
  if (meta?.pit_verified === false || provenance?.pit_verified === false ||
      meta?.source === 'offline_model_pred' || meta?.source === 'model_pred_file' ||
      topk?.prediction_source === 'offline') {
    return '离线预测，历史可用时点未验证';
  }
  if (meta?.pit_verified === true || provenance?.pit_verified === true) {
    return '模型预测，已核验历史可用时点';
  }
  return undefined;
}

export function describeResultBasis(result: BacktestResultBasis & { config?: BacktestResultBasis }) {
  const engine = result.engine ?? result.config?.engine;
  const priceBasis = result.price_basis ?? result.config?.price_basis;
  return {
    engine: engine === 'pandas' ? 'Pandas' : engine === 'qlib' ? 'Qlib' : undefined,
    priceBasis: priceBasis === 'unadjusted' ? '不复权' : priceBasis === 'qlib_factor' ? '后复权因子' : undefined,
  };
}
