/** 手机端「智能体对话」数据层：对接 /api/v1/agent-arena（桌面 Agent Arena 同一套端点）。
 *  一次 bundle 并行拉：总览 / 各模型对话日志 / 成交（含实盘）/ 最新持仓 / 已平仓 / 实盘账户 / 新闻。 */

import { useQuery } from '@tanstack/react-query';
import { apiClient } from '../services/api-client';

export type ArenaMarket = 'cn' | 'hk' | 'us';

export const ARENA_MARKETS: Array<{ id: ArenaMarket; label: string; name: string; currency: string }> = [
  { id: 'cn', label: 'A股', name: 'A股 · SSE 50', currency: '¥' },
  { id: 'hk', label: '港股', name: '港股 · 恒指成分', currency: 'HK$' },
  { id: 'us', label: '美股', name: '美股 · NASDAQ 100', currency: '$' },
];

export interface ArenaAgentRow {
  name: string;
  latestDate: string | null;
  records: number;
  cash: number | null;
  summary: any;
}

export interface ArenaChatRow {
  agent: string;
  timestamp: string;
  kind: string;
  text: string;
  usage: any;
  gaps: string[];
}

export interface ArenaTradeRow {
  agent: string;
  date: string;
  ts: string;
  action: string;
  symbol: string;
  amount: number;
  price: number | null;
  notional: number | null;
  live: boolean;
}

export interface ArenaPositionRow {
  agent: string;
  symbol: string;
  volume: number;
  live: boolean;
}

export interface ArenaClosedRow {
  agent: string;
  symbol: string;
  exitDate: string;
  qty: number;
  entryPrice: number;
  exitPrice: number;
  pnl: number | null;
  live: boolean;
}

export interface ArenaLiveAccountRow {
  asset: number | null;
  positions: Array<{ code: string; name: string; volume: number; value: number; pnl: number | null; pnlPct: number | null }>;
  channel: string;
}

export interface ArenaNewsRow {
  id: number | string;
  title: string;
  source: string;
  publishedAt: string;
}

export interface ArenaBundle {
  agents: ArenaAgentRow[];
  chat: ArenaChatRow[];
  trades: ArenaTradeRow[];
  positions: ArenaPositionRow[];
  closed: ArenaClosedRow[];
  liveAccount: ArenaLiveAccountRow | null;
  news: ArenaNewsRow[];
}

const str = (v: unknown): string => (v == null ? '' : String(v));
const num = (v: unknown): number | null => {
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

const displayAgent = (name: string): string =>
  name === 'market-research' ? '市场研究' : name;

const logText = (line: any): string => {
  const msgs: any[] = Array.isArray(line?.new_messages) ? line.new_messages : [];
  const assistant = [...msgs].reverse().find((m) => String(m?.role ?? '') === 'assistant');
  const text = str(assistant?.content ?? msgs[msgs.length - 1]?.content ?? '');
  return text.trim();
};

async function fetchBundle(market: ArenaMarket): Promise<ArenaBundle> {
  const base = '/api/v1/agent-arena';
  // arena 的桥相关端点（live/*、futu/*）在券商离线时会等桥超时；手机首屏给短超时 +
  // 关闭 apiClient 的 502/503 重试，慢接口按空数据降级，别把整页拖在 loading。
  const get = (url: string, params?: Record<string, unknown>, timeout = 10_000) =>
    apiClient.get<any>(url, params, {
      timeout,
      _suppressServiceUnavailableRetry: true,
    } as any);
  const safe = async <T,>(p: Promise<T>, fallback: T): Promise<T> => p.catch(() => fallback);

  const ovBody = await get(`${base}/overview`, undefined, 8000);
  const ov = ovBody?.data ?? ovBody ?? {};
  const rows: any[] = Array.isArray(ov?.markets?.[market]) ? ov.markets[market] : [];
  const agents: ArenaAgentRow[] = rows.map((r) => ({
    name: str(r.name),
    latestDate: str(r.latest_date) || null,
    records: num(r.records) ?? 0,
    cash: num(r.cash),
    summary: r.summary ?? null,
  }));
  const names = agents.map((a) => a.name);
  if (market === 'cn' && !names.includes('market-research')) names.push('market-research');

  const [logsLists, tradesLists, positionsLists, liveTrades, closed, liveAccount, newsBody] =
    await Promise.all([
      Promise.all(
        names.map((n) =>
          safe(
            get(`${base}/agents/${encodeURIComponent(n)}/logs`, { market, limit: 40 }).then(
              (b) => ({ name: n, rows: (b?.data ?? b ?? []) as any[] }),
            ),
            { name: n, rows: [] as any[] },
          ),
        ),
      ),
      Promise.all(
        names.map((n) =>
          safe(
            get(`${base}/agents/${encodeURIComponent(n)}/trades`, { market }).then((b) => ({
              name: n,
              rows: (b?.data ?? b ?? []) as any[],
            })),
            { name: n, rows: [] as any[] },
          ),
        ),
      ),
      Promise.all(
        names.map((n) =>
          safe(
            get(`${base}/agents/${encodeURIComponent(n)}/positions`, { market }).then((b) => ({
              name: n,
              rows: (b?.data ?? b ?? []) as any[],
            })),
            { name: n, rows: [] as any[] },
          ),
        ),
      ),
      market === 'cn'
        ? safe(
            get(`${base}/live/trades`, undefined, 6000).then(
              (b) => (b?.data ?? b ?? []) as any[],
            ),
            [] as any[],
          )
        : Promise.resolve([] as any[]),
      market === 'cn'
        ? safe(
            get(`${base}/live/closed`, { limit: 60 }, 6000).then(
              (b) => (b?.data ?? b ?? []) as any[],
            ),
            [] as any[],
          )
        : Promise.resolve([] as any[]),
      market === 'cn'
        ? safe(
            get(`${base}/live/account`, undefined, 6000).then((b) => b?.data ?? b ?? null),
            null,
          )
        : market === 'hk'
          ? safe(
              get(`${base}/futu/account`, { env: 'SIMULATE' }, 6000).then(
                (b) => b?.data?.data ?? b?.data ?? b ?? null,
              ),
              null,
            )
          : Promise.resolve(null),
      safe(get('/api/v1/news/articles', { limit: 8 }, 6000), null),
    ]);

  const chat: ArenaChatRow[] = [];
  for (const g of logsLists) {
    for (const line of g.rows) {
      const text = logText(line);
      if (!text) continue;
      chat.push({
        agent: displayAgent(g.name),
        timestamp: str(line.timestamp ?? line.ts ?? ''),
        kind: str(line.kind ?? line.mode ?? ''),
        text,
        usage: line.usage ?? null,
        gaps: Array.isArray(line.data_gaps) ? line.data_gaps.map(str) : [],
      });
    }
  }
  chat.sort((a, b) => (a.timestamp < b.timestamp ? 1 : -1));

  const trades: ArenaTradeRow[] = [];
  for (const g of tradesLists) {
    for (const t of g.rows) {
      trades.push({
        agent: displayAgent(g.name),
        date: str(t.date),
        ts: str(t.ts ?? ''),
        action: str(t.action),
        symbol: str(t.symbol),
        amount: num(t.amount) ?? 0,
        price: num(t.price),
        notional: num(t.notional),
        live: Boolean(t.live),
      });
    }
  }
  for (const t of liveTrades) {
    const side = String(t.side ?? '').toUpperCase();
    const action = side === 'SELL' ? 'sell' : 'buy';
    const volume = num(t.volume) ?? 0;
    const price = num(t.fill?.filled_price) ?? num(t.price);
    if (volume <= 0) continue;
    trades.push({
      agent: str(t.agent) || '实盘',
      date: str(t.ts).slice(0, 10),
      ts: str(t.ts),
      action,
      symbol: str(t.code),
      amount: volume,
      price,
      notional: price != null ? price * volume : null,
      live: true,
    });
  }
  trades.sort((a, b) => ((a.ts || a.date) < (b.ts || b.date) ? 1 : -1));

  const positions: ArenaPositionRow[] = [];
  for (const g of positionsLists) {
    const latest = [...g.rows].sort((a, b) => (str(a.date) < str(b.date) ? 1 : -1))[0];
    const p = latest?.positions;
    if (p && typeof p === 'object') {
      for (const [symbol, volume] of Object.entries(p)) {
        const v = num(volume) ?? 0;
        if (v > 0) positions.push({ agent: displayAgent(g.name), symbol, volume: v, live: false });
      }
    }
  }

  const livePositions: ArenaLiveAccountRow['positions'] = [];
  let liveAccountRow: ArenaLiveAccountRow | null = null;
  if (liveAccount) {
    const lp = Array.isArray(liveAccount.positions)
      ? liveAccount.positions
      : liveAccount.positions && typeof liveAccount.positions === 'object'
        ? Object.entries(liveAccount.positions).map(([code, v]: [string, any]) => ({
            stock_code: code,
            total_volume: v.volume,
            name: v.name,
            last_price: v.price,
            position_value: v.market_value,
            pnl: (Number(v.price) - Number(v.cost)) * Number(v.volume),
            pnl_pct:
              Number(v.cost) > 0
                ? ((Number(v.price) - Number(v.cost)) / Number(v.cost)) * 100
                : null,
          }))
        : [];
    for (const p of lp) {
      const volume = num(p.total_volume) ?? num(p.volume) ?? 0;
      if (volume <= 0) continue;
      const code = str(p.stock_code) || str(p.code);
      livePositions.push({
        code,
        name: str(p.name) || code,
        volume,
        value: num(p.position_value) ?? num(p.market_value) ?? 0,
        pnl: num(p.pnl),
        pnlPct: num(p.pnl_pct),
      });
      positions.push({ agent: '实盘', symbol: str(p.name) || code, volume, live: true });
    }
    liveAccountRow = {
      asset: num(liveAccount.asset) ?? num(liveAccount.total_asset),
      positions: livePositions,
      channel: str(liveAccount.channel_used),
    };
  }

  const closedRows: ArenaClosedRow[] = (Array.isArray(closed) ? closed : []).map((c) => ({
    agent: str(c.agent) || '实盘',
    symbol: str(c.symbol),
    exitDate: str(c.exit_date),
    qty: num(c.qty) ?? 0,
    entryPrice: num(c.entry_price) ?? 0,
    exitPrice: num(c.exit_price) ?? 0,
    pnl: num(c.pnl),
    live: Boolean(c.live),
  }));

  const newsRows: ArenaNewsRow[] = (Array.isArray(newsBody?.articles) ? newsBody.articles : []).map(
    (n: any) => ({
      id: n.id,
      title: str(n.title),
      source: str(n.source_name) || '—',
      publishedAt: str(n.published_at),
    }),
  );

  return {
    agents,
    chat,
    trades,
    positions,
    closed: closedRows.sort((a, b) => (a.exitDate < b.exitDate ? 1 : -1)),
    liveAccount: liveAccountRow,
    news: newsRows,
  };
}

export function useArenaBundle(market: ArenaMarket) {
  return useQuery({
    queryKey: ['m', 'arena-bundle', market],
    queryFn: () => fetchBundle(market),
    refetchInterval: 30_000,
    staleTime: 15_000,
    retry: 1,
  });
}
