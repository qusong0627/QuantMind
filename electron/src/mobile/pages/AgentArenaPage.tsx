/** 手机端「智能体对话」：映射桌面 Agent Arena（模型对话 / 已完成 / 成交 / 持仓 / 实盘 / 新闻 / 比赛配置 / 详情）。
 *  只读展示；下单与配置留在桌面端。数据：/api/v1/agent-arena + 新闻列表。 */

import React, { useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { Bot, ChevronLeft, RefreshCw } from 'lucide-react';
import {
  BottomSheet,
  Card,
  Chip,
  EmptyState,
  ErrorState,
  SectionHeader,
  SkeletonBlock,
} from '../ui';
import { money, pct, signed, toneOf } from '../money';
import { ARENA_MARKETS, useArenaBundle, type ArenaChatRow, type ArenaMarket } from '../arenaApi';
import { errText } from '../errors';

type Tab = 'chat' | 'completed' | 'trades' | 'positions' | 'real' | 'news' | 'comp' | 'details';

const TAB_DEFS: Array<{ id: Tab; label: string }> = [
  { id: 'chat', label: '模型对话' },
  { id: 'completed', label: '已完成' },
  { id: 'trades', label: '成交' },
  { id: 'positions', label: '持仓' },
  { id: 'real', label: '实盘' },
  { id: 'news', label: '新闻' },
  { id: 'comp', label: '比赛配置' },
  { id: 'details', label: '详情' },
];

const pctRaw = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}%`;

const fmtTime = (iso: string): string => {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16).replace('T', ' ');
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
};

/** 模型输出是 markdown：列表预览去掉标记，详情里用轻量排版渲染（不引第三方渲染器）。 */
const stripMd = (s: string): string =>
  s
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/^#{1,6}\s*/gm, '')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^>\s?/gm, '')
    .trim();

const MdLite: React.FC<{ text: string }> = ({ text }) => (
  <div className="space-y-1.5">
    {text.split('\n').map((raw, i) => {
      const line = raw.trimEnd();
      if (!line.trim()) return null;
      const h = line.match(/^(#{1,6})\s*(.+)$/);
      if (h) {
        return (
          <div key={i} className="mt-2 text-[13px] font-black leading-snug text-slate-800 first:mt-0">
            {stripMd(h[2])}
          </div>
        );
      }
      if (/^\s*[-*]\s+/.test(line)) {
        return (
          <div key={i} className="flex gap-1.5 text-[12px] leading-relaxed text-slate-700">
            <span className="shrink-0 text-indigo-400">•</span>
            <span>{stripMd(line.replace(/^\s*[-*]\s+/, ''))}</span>
          </div>
        );
      }
      return (
        <p key={i} className="text-[12px] leading-relaxed text-slate-700">
          {stripMd(line)}
        </p>
      );
    })}
  </div>
);

const AgentArenaPage: React.FC = () => {
  const navigate = useNavigate();
  const [market, setMarket] = useState<ArenaMarket>('cn');
  const [tab, setTab] = useState<Tab>('chat');
  const [openChat, setOpenChat] = useState<ArenaChatRow | null>(null);
  const q = useArenaBundle(market);
  const d = q.data;

  const counts = useMemo(
    () => ({
      chat: d?.chat.length ?? 0,
      completed: d?.closed.length ?? 0,
      trades: d?.trades.length ?? 0,
      positions: d?.positions.length ?? 0,
    }),
    [d],
  );

  const currency = ARENA_MARKETS.find((m) => m.id === market)?.currency ?? '¥';

  return (
    <div className="m-page">
      <div className="sticky top-0 z-20 -mx-[var(--m-pad)] bg-[var(--m-bg)] px-[var(--m-pad)] pb-2 pt-1">
        <header className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <button
              type="button"
              onClick={() => navigate('/mine')}
              className="m-hit shrink-0 gap-1 rounded-full border border-slate-200 bg-white px-2.5 text-[11px] font-semibold text-slate-600"
              aria-label="返回我的"
            >
              <ChevronLeft size={14} /> 返回
            </button>
            <div className="min-w-0">
              <div className="text-[9px] font-black uppercase tracking-[0.22em] text-indigo-500">
                Agent Arena
              </div>
              <div className="truncate text-[19px] font-black tracking-tight text-slate-900">智能体对话</div>
            </div>
          </div>
          <button
            type="button"
            aria-label="刷新"
            onClick={() => void q.refetch()}
            className="m-hit w-9 shrink-0 justify-center rounded-full border border-slate-200 bg-white text-slate-600"
          >
            <RefreshCw size={14} className={q.isFetching ? 'animate-spin' : ''} />
          </button>
        </header>
        <div className="mt-1.5 flex items-center gap-1.5">
          {ARENA_MARKETS.map((m) => (
            <Chip key={m.id} active={market === m.id} onClick={() => setMarket(m.id)}>
              {m.label}
            </Chip>
          ))}
          <span className="truncate text-[9.5px] text-slate-400">
            {d ? `${d.agents.length} 个模型 · 只读` : '加载中'}
          </span>
        </div>
        <div className="mt-1.5 flex flex-wrap gap-1.5">
          {TAB_DEFS.map((t) => {
            const badge = (counts as Record<string, number>)[t.id];
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={`shrink-0 rounded-full border px-2.5 py-1 text-[10.5px] font-bold ${
                  tab === t.id
                    ? 'border-indigo-500 bg-indigo-600 text-white'
                    : 'border-slate-200 bg-white text-slate-600'
                }`}
              >
                {t.label}
                {badge != null ? (
                  <span
                    className={`m-num ml-1 rounded px-1 text-[9px] ${
                      tab === t.id ? 'bg-white/20 text-white' : 'bg-slate-100 text-slate-500'
                    }`}
                  >
                    {badge}
                  </span>
                ) : null}
              </button>
            );
          })}
        </div>
      </div>

      {q.isLoading ? (
        <Card>
          <SkeletonBlock h={80} />
          <div className="mt-2 space-y-2">
            <SkeletonBlock h={48} />
            <SkeletonBlock h={48} />
          </div>
        </Card>
      ) : q.isError ? (
        <Card>
          <ErrorState message={errText(q.error)} onRetry={() => void q.refetch()} />
        </Card>
      ) : d ? (
        <>
          {tab === 'chat' ? (
            <Card padded={false}>
              {!d.chat.length ? (
                <EmptyState title="还没有对话" hint="模型还没写入分析回合（或该市场没有智能体）。" />
              ) : (
                <div className="divide-y divide-slate-100">
                  {d.chat.slice(0, 40).map((c, i) => (
                    <button
                      key={`${c.agent}-${c.timestamp}-${i}`}
                      type="button"
                      onClick={() => setOpenChat(c)}
                      className="block w-full px-3.5 py-3 text-left active:bg-slate-50"
                    >
                      <div className="flex items-center justify-between gap-2 text-[9.5px] text-slate-400">
                        <span className="inline-flex min-w-0 items-center gap-1">
                          <span className="grid h-4 w-4 shrink-0 place-items-center rounded bg-indigo-50 text-indigo-600">
                            <Bot size={10} />
                          </span>
                          <span className="truncate font-bold text-slate-600">{c.agent}</span>
                          {c.kind ? (
                            <span className="rounded bg-slate-100 px-1 text-[8.5px]">{c.kind}</span>
                          ) : null}
                        </span>
                        <span className="shrink-0">{fmtTime(c.timestamp)}</span>
                      </div>
                      <div className="mt-1 line-clamp-3 whitespace-pre-line text-[11.5px] leading-relaxed text-slate-700">
                        {stripMd(c.text)}
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </Card>
          ) : null}

          {tab === 'completed' ? (
            <Card padded={false}>
              {!d.closed.length ? (
                <EmptyState title="暂无可展示的已完成" hint="实盘清仓事件出现后会在这里（模拟盘平仓文件已停更）。" />
              ) : (
                <div className="divide-y divide-slate-100">
                  {d.closed.slice(0, 60).map((c, i) => (
                    <div key={`${c.symbol}-${c.exitDate}-${i}`} className="px-3.5 py-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="min-w-0 truncate text-[12px] font-bold text-slate-800">
                          {c.symbol}
                          <span className="ml-1.5 text-[9px] font-normal text-slate-400">{c.agent}</span>
                        </span>
                        <span className={`m-num shrink-0 text-[12px] font-bold ${toneOf(c.pnl)}`}>
                          {c.pnl == null ? '—' : signed(c.pnl)}
                        </span>
                      </div>
                      <div className="mt-0.5 flex items-center justify-between text-[9.5px] text-slate-400">
                        <span className="m-num">
                          {c.qty.toLocaleString('zh-CN')} 股 · {c.entryPrice.toFixed(2)} →{' '}
                          {c.exitPrice.toFixed(2)}
                        </span>
                        <span>{c.exitDate || '—'}</span>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </Card>
          ) : null}

          {tab === 'trades' ? (
            <Card padded={false}>
              {!d.trades.length ? (
                <EmptyState title="暂无成交" />
              ) : (
                <div className="divide-y divide-slate-100">
                  {d.trades.slice(0, 80).map((t, i) => {
                    const isBuy = t.action === 'buy';
                    return (
                      <div key={`${t.symbol}-${t.ts}-${i}`} className="flex items-center gap-2 px-3.5 py-2.5">
                        <span
                          className={`shrink-0 rounded px-1.5 py-0.5 text-[9px] font-black ${
                            isBuy ? 'bg-rose-50 text-rose-600' : 'bg-emerald-50 text-emerald-600'
                          }`}
                        >
                          {isBuy ? '买' : '卖'}
                          {t.live ? '·实' : ''}
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="m-num block truncate text-[12px] font-bold text-slate-800">
                            {t.symbol}
                            <span className="ml-1.5 text-[9px] font-normal text-slate-400">{t.agent}</span>
                          </span>
                          <span className="m-num block text-[9.5px] text-slate-400">
                            {t.amount.toLocaleString('zh-CN')} 股 · 价{' '}
                            {t.price != null ? t.price.toFixed(2) : '—'}
                            {t.notional != null ? ` · 额 ${money(t.notional)}` : ''}
                          </span>
                        </span>
                        <span className="m-num shrink-0 text-[9px] text-slate-400">
                          {(t.ts || t.date).slice(5, 16).replace('T', ' ')}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </Card>
          ) : null}

          {tab === 'positions' ? (
            <Card padded={false}>
              {!d.positions.length ? (
                <EmptyState title="当前没有持仓" />
              ) : (
                <div className="divide-y divide-slate-100">
                  {d.positions.map((p, i) => (
                    <div key={`${p.symbol}-${p.agent}-${i}`} className="flex items-center justify-between gap-2 px-3.5 py-2.5">
                      <span className="min-w-0">
                        <span className="m-num block truncate text-[12px] font-bold text-slate-800">
                          {p.symbol}
                        </span>
                        <span className="text-[9.5px] text-slate-400">
                          {p.agent}
                          {p.live ? ' · 实盘' : ''}
                        </span>
                      </span>
                      <span className="m-num shrink-0 text-[11px] text-slate-600">
                        {p.volume.toLocaleString('zh-CN')} 股
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </Card>
          ) : null}

          {tab === 'real' ? (
            <Card padded={false}>
              <div className="flex items-center justify-between px-3.5 pt-2.5">
                <span className="text-[10px] font-bold text-slate-500">
                  {market === 'cn' ? '通达信桥 / QMT 实盘' : market === 'hk' ? '富途模拟账户' : '美股实盘已下线'}
                </span>
                {d.liveAccount?.channel ? (
                  <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[9px] text-slate-500">
                    {d.liveAccount.channel}
                  </span>
                ) : null}
              </div>
              {!d.liveAccount ? (
                <div className="px-3.5 py-3 text-[11px] text-slate-500">
                  {market === 'us' ? '美股实盘通道已下线。' : '券商账户快照不可用（桥离线或未绑定）。'}
                </div>
              ) : (
                <>
                  <div className="px-3.5 pt-1">
                    <div className="text-[9.5px] text-slate-400">账户资产（{currency}）</div>
                    <div className="m-num text-[24px] font-black leading-tight text-slate-900">
                      {d.liveAccount.asset != null ? money(d.liveAccount.asset) : '—'}
                    </div>
                    <div className="mt-0.5 text-[9.5px] text-slate-400">
                      {d.liveAccount.positions.length} 只持仓
                    </div>
                  </div>
                  <div className="mt-1 divide-y divide-slate-50">
                    {d.liveAccount.positions.map((p) => (
                      <div key={p.code} className="flex items-center justify-between gap-2 px-3.5 py-2">
                        <span className="min-w-0">
                          <span className="block truncate text-[11.5px] font-semibold text-slate-700">
                            {p.name}
                          </span>
                          <span className="m-num text-[9px] text-slate-400">{p.code}</span>
                        </span>
                        <span className="text-right">
                          <span className="m-num block text-[11px] text-slate-700">{money(p.value)}</span>
                          <span className={`m-num block text-[9.5px] ${toneOf(p.pnlPct)}`}>
                            {p.pnlPct == null ? '—' : pctRaw(p.pnlPct)}
                          </span>
                        </span>
                      </div>
                    ))}
                  </div>
                </>
              )}
              <button
                type="button"
                onClick={() => navigate('/mine/live')}
                className="mt-1 w-full border-t border-slate-100 px-3.5 py-2.5 text-left text-[11px] font-bold text-indigo-600 active:bg-slate-50"
              >
                打开「实盘」页看完整账户 →
              </button>
            </Card>
          ) : null}

          {tab === 'news' ? (
            <Card padded={false}>
              {!d.news.length ? (
                <EmptyState title="暂无新闻" />
              ) : (
                <div className="divide-y divide-slate-100">
                  {d.news.map((n) => (
                    <button
                      key={n.id}
                      type="button"
                      onClick={() => navigate(`/news/${encodeURIComponent(String(n.id))}`)}
                      className="block w-full px-3.5 py-2.5 text-left active:bg-slate-50"
                    >
                      <div className="line-clamp-2 text-[12px] font-semibold leading-snug text-slate-800">
                        {n.title}
                      </div>
                      <div className="mt-0.5 flex items-center justify-between text-[9px] text-slate-400">
                        <span className="truncate">{n.source}</span>
                        <span>{fmtTime(n.publishedAt)}</span>
                      </div>
                    </button>
                  ))}
                </div>
              )}
            </Card>
          ) : null}

          {tab === 'comp' ? (
            <>
              <SectionHeader title="参赛模型" extra={`${d.agents.length} 个 · 只读`} />
              <Card padded={false}>
                {!d.agents.length ? (
                  <EmptyState title="该市场没有智能体" />
                ) : (
                  <div className="divide-y divide-slate-100">
                    {d.agents.map((a) => (
                      <div key={a.name} className="flex items-center justify-between gap-2 px-3.5 py-2.5">
                        <span className="min-w-0">
                          <span className="block truncate text-[12px] font-bold text-slate-800">{a.name}</span>
                          <span className="m-num text-[9.5px] text-slate-400">
                            记录 {a.records} · 最近 {a.latestDate ?? '—'}
                          </span>
                        </span>
                        <span className="m-num shrink-0 text-[11px] text-slate-600">
                          {a.cash != null ? money(a.cash) : '—'}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
              <div className="px-1 text-[10px] leading-relaxed text-slate-400">
                比赛配置（每模型分析配置、初始资金）在桌面端「实盘 → 比赛配置」修改；手机端只读。
              </div>
            </>
          ) : null}

          {tab === 'details' ? (
            <div className="flex flex-col gap-[var(--m-gap)]">
              {!d.agents.length ? (
                <Card>
                  <EmptyState title="该市场没有智能体" />
                </Card>
              ) : (
                d.agents.map((a) => {
                  const s = a.summary ?? {};
                  const totalReturn = Number(s.total_return);
                  const mdd = Number(s.max_drawdown);
                  return (
                    <Card key={a.name} title={a.name} extra={a.latestDate ? `最近 ${a.latestDate}` : ''}>
                      <div className="grid grid-cols-2 gap-2">
                        <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                          <div className="text-[9.5px] text-slate-400">区间收益</div>
                          <div
                            className={`m-num text-[14px] font-black ${
                              Number.isFinite(totalReturn) ? toneOf(totalReturn) : 'text-slate-800'
                            }`}
                          >
                            {Number.isFinite(totalReturn) ? pct(totalReturn) : '—'}
                          </div>
                        </div>
                        <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                          <div className="text-[9.5px] text-slate-400">最大回撤</div>
                          <div className="m-num text-[14px] font-black text-slate-800">
                            {Number.isFinite(mdd) ? pct(mdd) : '—'}
                          </div>
                        </div>
                        <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                          <div className="text-[9.5px] text-slate-400">夏普</div>
                          <div className="m-num text-[14px] font-black text-slate-800">
                            {s.sharpe == null ? '—' : Number(s.sharpe).toFixed(2)}
                          </div>
                        </div>
                        <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                          <div className="text-[9.5px] text-slate-400">胜率</div>
                          <div className="m-num text-[14px] font-black text-slate-800">
                            {s.win_rate == null ? '—' : pct(s.win_rate)}
                          </div>
                        </div>
                        <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                          <div className="text-[9.5px] text-slate-400">记录 / 成交</div>
                          <div className="m-num text-[14px] font-black text-slate-800">
                            {a.records} / {s.fills_count ?? '—'}
                          </div>
                        </div>
                        <div className="rounded-xl bg-slate-50/70 px-2.5 py-2">
                          <div className="text-[9.5px] text-slate-400">现金</div>
                          <div className="m-num text-[14px] font-black text-slate-800">
                            {a.cash != null ? money(a.cash) : '—'}
                          </div>
                        </div>
                      </div>
                    </Card>
                  );
                })
              )}
            </div>
          ) : null}
        </>
      ) : null}

      <BottomSheet open={!!openChat} title={openChat?.agent || '模型对话'} onClose={() => setOpenChat(null)}>
        {openChat ? (
          <div className="space-y-2 pb-2">
            <div className="flex items-center justify-between text-[10px] text-slate-400">
              <span>{openChat.kind || '分析回合'}</span>
              <span>{fmtTime(openChat.timestamp)}</span>
            </div>
            <div className="whitespace-pre-wrap text-[12px] leading-relaxed text-slate-700">
              <MdLite text={openChat.text} />
            </div>
            {openChat.gaps.length ? (
              <div className="rounded-lg bg-amber-50 px-2.5 py-1.5 text-[10px] text-amber-700">
                数据缺口：{openChat.gaps.join('、')}
              </div>
            ) : null}
          </div>
        ) : null}
      </BottomSheet>
    </div>
  );
};

export default AgentArenaPage;
