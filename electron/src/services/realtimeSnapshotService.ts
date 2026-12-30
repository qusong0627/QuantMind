/**
 * 远端行情 Redis（quantmindai.cn db3）只读实时快照服务
 *
 * 经 api 网关 POST /api/v1/market/realtime-snapshots 批量拉取当日实时价格与涨跌幅，
 * 供个股终端与投研平台在 QuantDB 当日数据尚未入库前兜底补齐，QuantDB 更新后以 QuantDB 为主。
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import axios from 'axios';
import { SERVICE_ENDPOINTS, resolveWebSafeServiceBase } from '../config/services';
import { authService } from '../features/auth/services/authService';
import { normalizeSymbol } from '../utils/portfolioUtils';

export const REALTIME_POLL_INTERVAL_MS = 30_000;

export interface RealtimeSnapshot {
  symbol: string;
  trade_date: string;
  price: number;
  pre_close: number;
  open: number;
  high: number;
  low: number;
  volume: number;
  amount: number | null;
  change: number;
  change_pct: number;
  timestamp: number;
  updated_at: string;
}

/** 统一把 YYYYMMDD / YYYY-MM-DD 规范成 YYYY-MM-DD，非法返回空串 */
export function normalizeTradeDate(raw?: string | null): string {
  const s = String(raw || '').trim();
  if (/^\d{8}$/.test(s)) return `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}`;
  if (/^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(0, 10);
  return '';
}

function parseUtcDate(ymd: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(ymd);
  if (!m) return null;
  const year = Number(m[1]);
  const month = Number(m[2]);
  const day = Number(m[3]);
  const d = new Date(Date.UTC(year, month - 1, day));
  if (
    d.getUTCFullYear() !== year ||
    d.getUTCMonth() !== month - 1 ||
    d.getUTCDate() !== day
  ) {
    return null;
  }
  return d;
}

/** 严格开区间 (startDate, endDate) 内是否存在周一~周五工作日 */
function hasWeekdayGap(startDate: string, endDate: string): boolean {
  const start = parseUtcDate(startDate);
  const end = parseUtcDate(endDate);
  if (!start || !end || end <= start) return true;
  const cur = new Date(start.getTime());
  cur.setUTCDate(cur.getUTCDate() + 1);
  while (cur < end) {
    const day = cur.getUTCDay();
    if (day !== 0 && day !== 6) return true;
    cur.setUTCDate(cur.getUTCDate() + 1);
  }
  return false;
}

/**
 * 判断远端当日快照能否无缝拼接到本地日 K 末尾。
 *
 * 仅在同时满足以下条件时允许拼接：
 * 1. 本地 K 线非空，且 snapshot.trade_date > lastBar.date；
 * 2. 非后复权（hfq）口径（后复权价格与未复权实时快照不同量纲）；
 * 3. 两日之间无缺失工作日（允许周五 → 周一，拒绝如 12-25 → 12-30 的断层）；
 * 4. 若两边价格有效，本地末日收盘价与快照昨收误差 ≤ max(0.02, pre_close * 0.5%)。
 */
export function canAppendRealtimeBar(params: {
  lastBar?: { date?: string | null; close?: number | null } | null;
  snapshot?: RealtimeSnapshot | null;
  adjust?: 'qfq' | 'hfq' | 'none';
}): boolean {
  const { lastBar, snapshot, adjust = 'qfq' } = params;
  if (!lastBar || !snapshot) return false;
  if (adjust === 'hfq') return false;

  const lastDate = normalizeTradeDate(lastBar.date);
  const snapDate = normalizeTradeDate(snapshot.trade_date);
  if (!lastDate || !snapDate || snapDate <= lastDate) return false;

  if (hasWeekdayGap(lastDate, snapDate)) return false;

  const lastClose = Number(lastBar.close);
  const preClose = Number(snapshot.pre_close);
  if (Number.isFinite(lastClose) && lastClose > 0 && Number.isFinite(preClose) && preClose > 0) {
    const tol = Math.max(0.02, preClose * 0.005);
    if (Math.abs(lastClose - preClose) > tol) return false;
  }

  return true;
}

function createApiClient() {
  const baseURL = resolveWebSafeServiceBase(
    (import.meta as any).env?.VITE_USER_API_URL,
    SERVICE_ENDPOINTS.API_GATEWAY || SERVICE_ENDPOINTS.USER_SERVICE,
  );
  const client = axios.create({ baseURL, timeout: 15000 });
  client.interceptors.request.use((config) => {
    const token = authService.getAccessToken();
    if (token) {
      if (config.headers && typeof config.headers.set === 'function') {
        config.headers.set('Authorization', `Bearer ${token}`);
      } else if (config.headers) {
        config.headers['Authorization'] = `Bearer ${token}`;
      }
    }
    return config;
  });
  return client;
}

/** 批量拉取远端行情 Redis 快照（自动规范后缀代码，单次最多 500 只自动分批） */
export async function fetchRealtimeSnapshots(
  symbols: string[],
): Promise<Record<string, RealtimeSnapshot>> {
  const dedup: string[] = [];
  const seen = new Set<string>();
  for (const raw of symbols) {
    const norm = normalizeSymbol(String(raw || '').trim());
    if (norm && !seen.has(norm)) {
      seen.add(norm);
      dedup.push(norm);
    }
  }
  if (!dedup.length) return {};

  const client = createApiClient();
  const merged: Record<string, RealtimeSnapshot> = {};
  const CHUNK_SIZE = 500;

  for (let i = 0; i < dedup.length; i += CHUNK_SIZE) {
    const chunk = dedup.slice(i, i + CHUNK_SIZE);
    try {
      const resp = await client.post('/market/realtime-snapshots', { symbols: chunk });
      const items = resp.data?.data?.items;
      if (items && typeof items === 'object') {
        Object.assign(merged, items);
      }
    } catch {
      // 实时行情为兜底增强，单批失败不阻断页面主流程
    }
  }
  return merged;
}

/**
 * 定时轮询远端行情 Redis 快照（默认 30 秒一次）
 * - 切到后台标签页时跳过请求，切回前台立即刷新
 * - 返回按标准化代码（如 600519.SH）索引的快照字典
 */
export function useRealtimeSnapshots(
  symbols: string[],
  options?: { enabled?: boolean; intervalMs?: number },
): { snapshots: Record<string, RealtimeSnapshot>; lastUpdated: string | null } {
  const enabled = options?.enabled ?? true;
  const intervalMs = options?.intervalMs ?? REALTIME_POLL_INTERVAL_MS;

  const symbolsKey = useMemo(() => {
    const set = new Set<string>();
    for (const s of symbols) {
      const norm = normalizeSymbol(String(s || '').trim());
      if (norm) set.add(norm);
    }
    return [...set].sort().join(',');
  }, [symbols]);

  const [snapshots, setSnapshots] = useState<Record<string, RealtimeSnapshot>>({});
  const [lastUpdated, setLastUpdated] = useState<string | null>(null);
  const activeKeyRef = useRef(symbolsKey);
  activeKeyRef.current = symbolsKey;

  useEffect(() => {
    if (!enabled || !symbolsKey) {
      setSnapshots({});
      return;
    }

    const list = symbolsKey.split(',');
    let cancelled = false;

    const pull = async () => {
      if (cancelled || (typeof document !== 'undefined' && document.hidden)) return;
      const data = await fetchRealtimeSnapshots(list);
      if (cancelled || activeKeyRef.current !== symbolsKey) return;
      setSnapshots(data);
      if (Object.keys(data).length > 0) {
        setLastUpdated(new Date().toISOString());
      }
    };

    void pull();
    const timer = window.setInterval(() => {
      void pull();
    }, intervalMs);

    const onVisibility = () => {
      if (!document.hidden) void pull();
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibility);
    }

    return () => {
      cancelled = true;
      window.clearInterval(timer);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility);
      }
    };
  }, [enabled, symbolsKey, intervalMs]);

  return { snapshots, lastUpdated };
}
