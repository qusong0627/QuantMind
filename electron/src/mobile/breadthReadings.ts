/** 广度分项的短名与「当前读数白话结论」——词表与桌面端
 *  features/market-analysis/components/breadthReadings.ts 同源（手机窄版只保留 short + reading）。
 *  说明文案不再各写一份，避免两边漂移。 */

export interface BreadthReading {
  short: string;
  reading: (v: number | null) => string;
}

export const BREADTH_READINGS: Record<string, BreadthReading> = {
  trin_ema10: {
    short: '成交量偏向',
    reading: (v) => (v === null ? '—' : v < 0.9 ? '资金偏向上涨股' : v > 1.1 ? '资金偏向下跌股' : '多空资金大致均衡'),
  },
  adr: {
    short: '涨跌家数比',
    reading: (v) =>
      v === null ? '—' : v >= 3 ? '今天普涨' : v >= 1.2 ? '涨多跌少' : v <= 0.33 ? '今天普跌' : v < 0.8 ? '跌多涨少' : '涨跌参半',
  },
  udr: {
    short: '涨跌金额比',
    reading: (v) =>
      v === null ? '—' : v >= 1.5 ? '资金明显追涨' : v >= 1 ? '资金略偏多' : v <= 0.67 ? '资金明显出逃' : '资金略偏空',
  },
  breadth20: {
    short: '20日线上',
    reading: (v) =>
      v === null
        ? '—'
        : v < 15
          ? '短期超卖（跌得多）'
          : v < 25
            ? '明显偏弱，接近超卖'
            : v < 40
              ? '短期偏弱'
              : v < 60
                ? '短期强弱居中'
                : v < 80
                  ? '短期偏强'
                  : '短期过热（涨得多）',
  },
  breadth60: {
    short: '60日线上',
    reading: (v) =>
      v === null
        ? '—'
        : v < 15
          ? '中期趋势普遍走坏'
          : v < 25
            ? '多数股票在中期均线下方'
            : v < 40
              ? '中期偏弱'
              : v < 60
                ? '中期趋势一般'
                : v < 80
                  ? '中期偏强'
                  : '中期趋势普遍向好',
  },
  mcclellan: {
    short: '涨跌动能',
    reading: (v) => (v === null ? '—' : v > 100 ? '广度在扩张' : v < -100 ? '广度在收缩' : '广度变化平缓'),
  },
  limit_net: {
    short: '涨跌停差',
    reading: (v) =>
      v === null ? '—' : v > 0.5 ? '涨停明显多于跌停' : v > 0 ? '涨停略多' : v > -0.3 ? '跌停略多' : '跌停明显多于涨停',
  },
  nh_nl: {
    short: '新高新低差',
    reading: (v) =>
      v === null ? '—' : v > 0.5 ? '创新高的明显更多' : v > 0 ? '创新高略多' : v > -0.5 ? '创新低略多' : '创新低的明显更多',
  },
  main_net_ratio: {
    short: '主力强度',
    reading: (v) =>
      v === null
        ? '—'
        : v > 1
          ? '主力明显净流入'
          : v > 0.2
            ? '主力小幅净流入'
            : v > -0.2
              ? '主力多空均衡'
              : v > -1
                ? '主力小幅净流出'
                : '主力明显净流出',
  },
  main_breadth: {
    short: '主力广度',
    reading: (v) =>
      v === null
        ? '—'
        : v >= 70
          ? '主力普遍净买入'
          : v >= 55
            ? '主力覆盖偏广'
            : v >= 45
              ? '主力多空参半'
              : v >= 35
                ? '主力覆盖偏窄'
                : '主力只在少数股票做多',
  },
  main_breadth_amt: {
    short: '主力额广度',
    reading: (v) =>
      v === null
        ? '—'
        : v >= 70
          ? '主力资金明显偏多'
          : v >= 55
            ? '主力资金略偏多'
            : v >= 45
              ? '主力资金分歧'
              : v >= 35
                ? '主力资金略偏空'
                : '主力资金明显偏空',
  },
  vw_breadth: {
    short: '成交额系数',
    reading: (v) =>
      v === null
        ? '—'
        : v >= 0.5
          ? '成交额明显偏涨'
          : v >= 0.15
            ? '成交额略偏涨'
            : v > -0.15
              ? '成交额多空均衡'
              : v > -0.5
                ? '成交额略偏跌'
                : '成交额明显偏跌',
  },
  retail_chase_corr: {
    short: '散户追涨',
    reading: (v) =>
      v === null ? '—' : v >= 0.2 ? '散户追涨过热 · 反向警惕' : v <= 0.1 ? '散户不追/回避 · 反向关注' : '散户追涨中性',
  },
  retail_ratio: {
    short: '散户强度',
    reading: (v) =>
      v === null ? '—' : v > 2 ? '散户明显净流入' : v > 0 ? '散户小幅净流入' : v > -1 ? '散户小幅净流出' : '散户明显净流出',
  },
  retail_breadth_amt: {
    short: '散户额广度',
    reading: (v) =>
      v === null
        ? '—'
        : v >= 70
          ? '散户普遍净买入'
          : v >= 55
            ? '散户覆盖偏广'
            : v >= 45
              ? '散户多空参半'
              : v >= 35
                ? '散户覆盖偏窄'
                : '散户只在少数股票买入',
  },
  retail_divergence: {
    short: '主散背离',
    reading: (v) =>
      v === null ? '—' : v > 1 ? '主力买、散户卖（偏多）' : v > 0 ? '主力略强于散户' : v > -1 ? '主力略弱于散户' : '主力卖、散户接（偏空）',
  },
};
