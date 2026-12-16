const REBALANCE_DAYS = [1, 3, 5, 10, 20] as const;
export type RebalanceDays = typeof REBALANCE_DAYS[number];

export const DEFAULT_REBALANCE_DAYS = 1;

export const QLIB_REBALANCE_DAY_OPTIONS = REBALANCE_DAYS.map(value => ({
  value,
  label: `每${value}天`,
  labelEn: value === 1 ? '1 Day' : `${value} Days`,
}));

export const QLIB_REBALANCE_DAY_LABEL = Object.fromEntries(
  QLIB_REBALANCE_DAY_OPTIONS.map(({ value, label }) => [value, label]),
) as Record<RebalanceDays, string>;

export const resolveRebalanceDays = (params?: { rebalance_days?: number; rebalance_period?: string }): RebalanceDays => {
  const days = REBALANCE_DAYS.find(value => value === params?.rebalance_days);
  if (days !== undefined) return days;
  if (params?.rebalance_period === 'daily') return 1;
  return DEFAULT_REBALANCE_DAYS;
};

