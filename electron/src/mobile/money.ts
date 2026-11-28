/** 移动端金额/涨跌格式化（模拟盘、持仓等共用）。
 *
 * 口径：涨=红 跌=绿（A 股），用 tokens.css 的 `.m-up` / `.m-down`；
 * 缺失一律「—」，绝不把 null 显示成 0。
 */

/** 金额缩写：万 / 亿 */
export function money(v: number | null | undefined, digits = 2): string {
  if (v == null || !Number.isFinite(v)) return '—';
  const abs = Math.abs(v);
  if (abs >= 1e8) return `${(v / 1e8).toFixed(digits)}亿`;
  if (abs >= 1e4) return `${(v / 1e4).toFixed(digits)}万`;
  return v.toLocaleString('zh-CN', { maximumFractionDigits: 2 });
}

/** 带符号数值（用 U+2212 减号，跟界面其它地方一致） */
export function signed(v: number | null | undefined, digits = 2): string {
  if (v == null || !Number.isFinite(v)) return '—';
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}`;
}

/** 小数比例 → 百分比字符串（0.1234 → +12.34%） */
export function pct(v: number | null | undefined, digits = 2): string {
  if (v == null || !Number.isFinite(v)) return '—';
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v * 100).toFixed(digits)}%`;
}

/** 涨跌染色 class：正=红、负=绿、零/缺失=中性 */
export const toneOf = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) || v === 0 ? 'text-slate-500' : v > 0 ? 'm-up' : 'm-down';
