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
