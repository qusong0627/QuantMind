import { describe, expect, it } from 'vitest';
import {
  canAppendRealtimeBar,
  normalizeTradeDate,
  type RealtimeSnapshot,
} from '../realtimeSnapshotService';

function makeSnap(overrides: Partial<RealtimeSnapshot> = {}): RealtimeSnapshot {
  return {
    symbol: '000678.SZ',
    trade_date: '2026-12-30',
    price: 14.52,
    pre_close: 16.13,
    open: 15.91,
    high: 16.0,
    low: 14.52,
    volume: 741254,
    amount: 1102384120,
    change: -1.61,
    change_pct: -9.98,
    timestamp: 1798614020,
    updated_at: '2026-12-30T07:00:20Z',
    ...overrides,
  };
}

describe('normalizeTradeDate', () => {
  it('规范 YYYYMMDD 与 ISO 日期字符串', () => {
    expect(normalizeTradeDate('20261230')).toBe('2026-12-30');
    expect(normalizeTradeDate('2026-12-30T15:00:00Z')).toBe('2026-12-30');
    expect(normalizeTradeDate('')).toBe('');
    expect(normalizeTradeDate('invalid')).toBe('');
  });
});

describe('canAppendRealtimeBar', () => {
  it('相邻交易日且昨收一致时允许拼接（周二 → 周三）', () => {
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-29', close: 16.13 },
        snapshot: makeSnap({ trade_date: '2026-12-30', pre_close: 16.13 }),
        adjust: 'qfq',
      }),
    ).toBe(true);
  });

  it('跨周末相邻交易日且昨收一致时允许拼接（周五 → 周一）', () => {
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-25', close: 16.13 },
        snapshot: makeSnap({ trade_date: '2026-12-28', pre_close: 16.13 }),
        adjust: 'qfq',
      }),
    ).toBe(true);
  });

  it('本地 K 线滞后跨工作日时拒绝拼接（12-25 周五 → 12-30 周三）', () => {
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-25', close: 17.58 },
        snapshot: makeSnap({ trade_date: '2026-12-30', pre_close: 16.13 }),
        adjust: 'qfq',
      }),
    ).toBe(false);
    // 即使昨收恰好等于 25 日收盘价，也不能跨越缺失工作日拼接
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-25', close: 16.13 },
        snapshot: makeSnap({ trade_date: '2026-12-30', pre_close: 16.13 }),
        adjust: 'qfq',
      }),
    ).toBe(false);
  });

  it('相邻交易日但昨收与本地收盘价偏差较大时拒绝拼接', () => {
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-29', close: 17.58 },
        snapshot: makeSnap({ trade_date: '2026-12-30', pre_close: 16.13 }),
        adjust: 'qfq',
      }),
    ).toBe(false);
  });

  it('后复权（hfq）口径拒绝拼接', () => {
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-29', close: 16.13 },
        snapshot: makeSnap({ trade_date: '2026-12-30', pre_close: 16.13 }),
        adjust: 'hfq',
      }),
    ).toBe(false);
  });

  it('本地为空或快照日期未领先时不拼接', () => {
    expect(canAppendRealtimeBar({ lastBar: null, snapshot: makeSnap() })).toBe(false);
    expect(
      canAppendRealtimeBar({
        lastBar: { date: '2026-12-30', close: 16.13 },
        snapshot: makeSnap({ trade_date: '2026-12-30', pre_close: 16.13 }),
      }),
    ).toBe(false);
  });
});
