export const safeNum = (value: unknown, fallback = 0): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : fallback;

/**
 * ROE 统一口径：百分数（如 11.76 表示 11.76%）。
 *
 * QuantDB `fun_roe` 已统一为百分数，直接返回数值，不再按 |v| <= 1.5 乘 100，
 * 避免微利/微亏股（如 1.22% / -0.84%）被错误放大 100 倍。
 */
export const normalizeRoe = (value: unknown): number => safeNum(value, 0);

export const fmt2 = (value: unknown): string => safeNum(value, 0).toFixed(2);
export const fmtPercent2 = (value: unknown): string => `${safeNum(value, 0).toFixed(2)}%`;

export const fmtSignedPercent2 = (value: unknown): string => {
  const v = safeNum(value, 0);
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`;
};

export const fmtNullableSignedPercent2 = (value: unknown): string =>
  value === null || value === undefined ? '-' : fmtSignedPercent2(value);

/**
 * 用于 PE / ROE / RSI / 均线 / 市值这类“0 在现实中不可能”的指标。
 *
 * PG `stock_daily_latest` 在近期交易日未回填这些列，序列化后 NULL 变成了 0，
 * 于是详情页出现 “PE 0.0 / ROE 0.0% / RSI 0.0” 这种看起来像真实数据的假值。
 * 这里把 0 一并显示为 “-”，避免把缺失当成极端估值误导判断。
 */
export const fmtPositiveOrDash = (value: unknown, decimals = 2, suffix = ''): string => {
  if (value === null || value === undefined) return '-';
  const v = safeNum(value, 0);
  if (!Number.isFinite(v) || v === 0) return '-';
  return `${v.toFixed(decimals)}${suffix}`;
};