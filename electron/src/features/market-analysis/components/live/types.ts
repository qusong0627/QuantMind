/** 在线版实时市场大屏（数据源：quantmindai.cn Redis DB5）共用数据结构 */

export interface LiveIndexQuote {
  code: string;
  name: string;
  price: number;
  change: number;
  pct: number;
  turnover_yi: number;
}

export interface LiveMarketSummary {
  stocks: number;
  up: number;
  down: number;
  flat: number;
  turnover_yi: number;
}

export interface LiveIndustry {
  code: string;
  name: string;
  members: number;
  covered: number;
  turnover_yi: number;
  pct: number;
  up: number;
  down: number;
  flat: number;
  leader: { symbol: string; name: string; pct: number } | null;
  top: Array<{ symbol: string; name: string; pct: number; amount_yi: number }>;
}

export interface LiveDetailStock {
  symbol: string;
  name: string;
  price: number;
  pct: number;
  amount_yi: number;
  volume: number;
}

export interface LiveIndustriesResponse {
  ok: boolean;
  error?: string;
  source: string;
  trade_ts: number;
  updated_at: number;
  stale: boolean;
  indices: LiveIndexQuote[];
  market: LiveMarketSummary;
  industries: LiveIndustry[];
}

export interface LiveIndustryDetailResponse {
  ok: boolean;
  code: string;
  name: string;
  members: number;
  stocks: LiveDetailStock[];
}

export type SizeMetric = 'turnover' | 'members';
export type ColorMetric = 'pct' | 'breadth';
export type WallSort = 'pct' | SizeMetric;

export const upRatioOf = (x: Pick<LiveIndustry, 'up' | 'covered'>) =>
  x.covered > 0 ? x.up / x.covered : 0.5;
