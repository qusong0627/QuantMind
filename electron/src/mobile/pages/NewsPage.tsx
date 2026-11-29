import React, { useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowUp, CalendarDays, ChevronDown, Search } from 'lucide-react';
import { BottomSheet, Card, Chip, EmptyState, ErrorState, ListRow, PrimaryButton, SkeletonBlock } from '../ui';
import { useNewsInfinite, useNewsSubscriptions } from '../api';
import { errText } from '../errors';

type SentimentFilter = 'all' | 'bull' | 'bear';

const NEWS_MARKET_LABEL: Record<string, string> = { CN: 'A股', HK: '港股', US: '美股', FUTURES: '期货' };

const sentimentChip = (v: number | null) => {
  if (v === null) return null;
  if (v > 0.15) return <span className="rounded bg-rose-50 px-1.5 py-0.5 text-[10px] font-bold text-rose-600">利好</span>;
  if (v < -0.15) return <span className="rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] font-bold text-emerald-600">利空</span>;
  return <span className="rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-bold text-slate-500">中性</span>;
};

const PAGE_SIZE = 20;

/** 列表滚动位置记忆：点进文章再返回时停在原处（模块级，只在本次会话内有效）。 */
let savedListScroll = 0;

/** 本地日期（设备时区）→ YYYY-MM-DD，供 <input type="date"> 与 URL 用 */
function ymd(d: Date): string {
  const m = `${d.getMonth() + 1}`.padStart(2, '0');
  const day = `${d.getDate()}`.padStart(2, '0');
  return `${d.getFullYear()}-${m}-${day}`;
}

/** YYYY-MM-DD（北京时间日界）→ ISO UTC；非法输入返回空串 */
function dayStartIso(day: string): string {
  const d = new Date(`${day}T00:00:00+08:00`);
  return Number.isNaN(d.getTime()) ? '' : d.toISOString();
}

function dayEndIso(day: string): string {
  const d = new Date(`${day}T23:59:59.999+08:00`);
  return Number.isNaN(d.getTime()) ? '' : d.toISOString();
}

/** 6 位代码 / SH600519 / 600519.SH → 后缀式 ticker */
function toTicker(raw: string): string {
  const v = raw.trim().toUpperCase();
  const bare = v.match(/^(\d{6})$/);
  if (bare) {
    const head = bare[1][0];
    const ex = head === '6' ? 'SH' : head === '0' || head === '3' ? 'SZ' : 'BJ';
    return `${bare[1]}.${ex}`;
  }
  const prefixed = v.match(/^(SH|SZ|BJ)(\d{6})$/);
  if (prefixed) return `${prefixed[2]}.${prefixed[1]}`;
  if (/^\d{6}\.(SH|SZ|BJ)$/.test(v)) return v;
  return '';
}

const NewsPage: React.FC = () => {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();

  // 订阅筛选放 URL 里：从订阅页返回时状态不丢，也能分享
  const folderId = params.get('folder') ? Number(params.get('folder')) : null;
  const sourceId = params.get('source') ? Number(params.get('source')) : null;
  const sentiment = ((params.get('senti') as SentimentFilter) || 'all');
  // 日期范围放 URL：可分享、返回不丢（from/to 都是 YYYY-MM-DD，北京时间日界）
  const dateFrom = params.get('from') || '';
  const dateTo = params.get('to') || '';
  // 市场筛选：按文中提及股票所属市场（A股/港股/美股/期货）
  const newsMarket = (params.get('market') || '').toUpperCase();

  const [search, setSearch] = useState('');
  const [debounced, setDebounced] = useState('');
  const [dateOpen, setDateOpen] = useState(false);
  const [draftFrom, setDraftFrom] = useState('');
  const [draftTo, setDraftTo] = useState('');
  const [showTop, setShowTop] = useState(false);

  React.useEffect(() => {
    const t = window.setTimeout(() => setDebounced(search.trim()), 300);
    return () => window.clearTimeout(t);
  }, [search]);

  const ticker = toTicker(debounced);
  const keyword = ticker ? '' : debounced;
  // 关键词检索后端是全库 ILIKE，实测 90 秒级；默认收窄到近 90 天，速度从分钟级降到秒级。
  // 用户显式选了日期范围时**以范围为准**（不再叠加 90 天底线，否则会悄悄改掉他选的起点）。
  const searchSince = keyword || ticker
    ? new Date(Date.now() - 90 * 86_400_000).toISOString()
    : '';
  const rangeSince = dayStartIso(dateFrom);
  const rangeUntil = dayEndIso(dateTo);
  const since = rangeSince || searchSince;
  const until = rangeUntil;

  const subs = useNewsSubscriptions();
  // 无限滚动：刷到底部自动加载下一页
  const news = useNewsInfinite(PAGE_SIZE, {
    folderId,
    sourceId,
    keyword,
    tickers: ticker,
    since,
    until,
    market: newsMarket,
  });

  const folders = subs.data?.folders ?? [];
  const allSources = subs.data?.sources ?? [];
  const totalUnread = useMemo(() => folders.reduce((sum, f) => sum + (f.unread || 0), 0), [folders]);

  const currentLabel =
    sourceId != null
      ? allSources.find((s) => s.id === sourceId)?.name ?? '订阅源'
      : folderId != null
        ? folders.find((f) => f.id === folderId)?.name ?? '订阅夹'
        : '全部订阅';

  const update = (mut: (p: URLSearchParams) => void) => {
    const p = new URLSearchParams(params);
    mut(p);
    setParams(p, { replace: true });
  };
  const pickAll = () => update((p) => { p.delete('folder'); p.delete('source'); });
  const pickSentiment = (s: SentimentFilter) =>
    update((p) => (s === 'all' ? p.delete('senti') : p.set('senti', s)));
  const pickMarket = (m: string) =>
    update((p) => (m && newsMarket !== m ? p.set('market', m) : p.delete('market')));

  // ── 日期范围 ──
  const setRange = (from: string, to: string) => {
    update((p) => {
      if (from) p.set('from', from);
      else p.delete('from');
      if (to) p.set('to', to);
      else p.delete('to');
    });
  };
  const openDateSheet = () => {
    setDraftFrom(dateFrom);
    setDraftTo(dateTo);
    setDateOpen(true);
  };
  const applyPreset = (days: number) => {
    const to = new Date();
    const from = new Date(to.getTime() - (days - 1) * 86_400_000);
    setRange(ymd(from), ymd(to));
    setDateOpen(false);
  };
  const applyDraft = () => {
    // 起止写反了自动交换，避免「查不到数据」的困惑
    if (draftFrom && draftTo && draftFrom > draftTo) setRange(draftTo, draftFrom);
    else setRange(draftFrom, draftTo);
    setDateOpen(false);
  };
  const hasRange = Boolean(dateFrom || dateTo);
  const rangeLabel = hasRange
    ? `${dateFrom ? dateFrom.slice(5) : '…'} ~ ${dateTo ? dateTo.slice(5) : '今'}`
    : '日期';

  // 换筛选条件 → 回到列表顶部；**首次挂载不滚**（从文章返回时保持原位置）
  const filterKey = `${debounced}|${folderId}|${sourceId}|${sentiment}|${dateFrom}|${dateTo}|${newsMarket}`;
  const prevFilterKey = React.useRef(filterKey);
  React.useEffect(() => {
    if (prevFilterKey.current === filterKey) return;
    prevFilterKey.current = filterKey;
    savedListScroll = 0;
    try {
      window.sessionStorage.removeItem('qm.news.scrollTop');
    } catch {
      /* 隐私模式忽略 */
    }
    document.querySelector('.m-main')?.scrollTo({ top: 0, behavior: 'auto' });
  }, [filterKey]);

  // 从文章返回：记住离页时的滚动位置，回来恢复。
  // 重挂后列表高度是**渐进长出来**的（缓存分页逐帧补齐，实测 1918 → 4430），
  // 一次性 scrollTo 会被当时的高度截断，所以连续校位 ~1.4s；用户一动手就停。
  const restoredRef = React.useRef(false);
  React.useEffect(() => {
    if (restoredRef.current) return;
    const target = savedListScroll || Number(window.sessionStorage.getItem('qm.news.scrollTop') || 0);
    if (target <= 0) return;
    if (news.isLoading) return; // 列表还在加载时滚会被截断
    restoredRef.current = true;
    let tries = 0;
    let cancelled = false;
    const main = document.querySelector('.m-main');
    const onUser = () => {
      cancelled = true;
    };
    main?.addEventListener('touchstart', onUser, { passive: true, once: true });
    main?.addEventListener('wheel', onUser, { passive: true, once: true });
    const tick = () => {
      if (cancelled) return;
      const m = document.querySelector('.m-main');
      if (!m) return;
      if (m.scrollHeight - m.clientHeight >= target) {
        m.scrollTo({ top: target, behavior: 'auto' });
      }
      if (tries++ < 12) window.setTimeout(tick, 120);
    };
    window.setTimeout(tick, 30);
  }, [news.isLoading, news.dataUpdatedAt]);
  // 点进文章前先记位置（unmount 时读 scrollTop 会被路由切换的滚顶抢先，测过不可靠）
  const rememberScroll = () => {
    const main = document.querySelector('.m-main');
    if (!main) return;
    savedListScroll = main.scrollTop;
    try {
      window.sessionStorage.setItem('qm.news.scrollTop', String(savedListScroll));
    } catch {
      /* 隐私模式忽略 */
    }
  };

  // 滚到底自动加载下一页（提前 240px 预取）
  const loadMoreRef = React.useRef<HTMLDivElement | null>(null);
  const fetchNext = news.fetchNextPage;
  const hasNext = Boolean(news.hasNextPage);
  const fetchingNext = news.isFetchingNextPage;
  React.useEffect(() => {
    const el = loadMoreRef.current;
    if (!el) return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting && hasNext && !fetchingNext) {
          void fetchNext();
        }
      },
      { rootMargin: '240px 0px' },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [hasNext, fetchingNext, fetchNext, news.data?.pages.length]);

  // 深滚后显示「回到顶部」
  React.useEffect(() => {
    const main = document.querySelector('.m-main');
    if (!main) return;
    const onScroll = () => setShowTop((main as HTMLElement).scrollTop > 900);
    main.addEventListener('scroll', onScroll, { passive: true });
    return () => main.removeEventListener('scroll', onScroll);
  }, []);

  const items = (news.data?.pages ?? [])
    .flatMap((p) => p.items)
    .filter((n) => {
      if (sentiment === 'bull') return (n.sentiment ?? 0) > 0.15;
      if (sentiment === 'bear') return (n.sentiment ?? 0) < -0.15;
      return true;
    });

  const total = news.data?.pages[0]?.total ?? 0;

  return (
    <div className="m-page">
      {/* 顶栏（筛选 + 检索）：吸顶；只有下面的新闻列表滚动 */}
      <div className="sticky top-0 z-20 -mx-[var(--m-pad)] space-y-1.5 bg-[var(--m-bg)] px-[var(--m-pad)] pb-1.5 pt-1">
        <div className="flex items-center gap-2">
          <div className="shrink-0 text-[20px] font-black tracking-tight text-slate-900">资讯</div>
          <div className="m-scroll-x flex flex-1 items-center gap-2">
            <button
              type="button"
              onClick={() =>
                navigate(`/news/subscriptions${params.toString() ? `?${params.toString()}` : ''}`)
              }
              className="m-hit shrink-0 gap-1 rounded-full border border-indigo-200 bg-indigo-50 px-3 text-[12px] font-semibold text-indigo-700"
            >
              订阅 <ChevronDown size={13} />
            </button>
            <span
              className={`inline-flex shrink-0 items-center rounded-full border ${
                hasRange
                  ? 'border-indigo-200 bg-indigo-50 text-indigo-700'
                  : 'border-slate-200 bg-white text-slate-600'
              }`}
            >
              <button
                type="button"
                onClick={openDateSheet}
                className="m-hit gap-1 rounded-full px-3 text-[12px] font-semibold"
              >
                <CalendarDays size={13} />
                {rangeLabel}
              </button>
              {hasRange ? (
                <button
                  type="button"
                  aria-label="清除日期范围"
                  onClick={() => setRange('', '')}
                  className="m-hit w-7 justify-center rounded-full pr-2 text-[15px] leading-none opacity-70"
                >
                  ×
                </button>
              ) : null}
            </span>
            <Chip active={sentiment === 'all'} onClick={() => pickSentiment('all')}>
              全部
            </Chip>
            <Chip active={sentiment === 'bull'} onClick={() => pickSentiment('bull')}>
              利好
            </Chip>
            <Chip active={sentiment === 'bear'} onClick={() => pickSentiment('bear')}>
              利空
            </Chip>
            {/* 市场筛选接在利空后面（同一行）：再点一次取消回到全部市场 */}
            <Chip active={newsMarket === 'CN'} onClick={() => pickMarket('CN')}>
              A股
            </Chip>
            <Chip active={newsMarket === 'HK'} onClick={() => pickMarket('HK')}>
              港股
            </Chip>
            <Chip active={newsMarket === 'US'} onClick={() => pickMarket('US')}>
              美股
            </Chip>
            <Chip active={newsMarket === 'FUTURES'} onClick={() => pickMarket('FUTURES')}>
              期货
            </Chip>
            {folderId != null || sourceId != null ? <Chip onClick={pickAll}>清除订阅</Chip> : null}
          </div>
        </div>

        <div className="truncate px-1 text-[11px] text-slate-500">
          {totalUnread > 0 ? `${totalUnread} 条未读 · ` : ''}
          {currentLabel}
          {newsMarket ? ` · ${NEWS_MARKET_LABEL[newsMarket] ?? newsMarket}` : ''}
          {hasRange ? ` · ${dateFrom || '…'} ~ ${dateTo || '今天'}` : ''}
        </div>

        {/* 顶部检索 */}
        <div className="relative">
          <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                setDebounced(search.trim());
                e.currentTarget.blur();
              }
            }}
            placeholder="搜索关键词 / 股票代码，如 600519 或 茅台"
            enterKeyHint="search"
            className="h-10 w-full rounded-xl border border-slate-200 bg-white pl-10 pr-9 text-[16px] text-slate-900 outline-none transition-colors focus:border-indigo-400"
          />
          {news.isFetching && !news.isFetchingNextPage ? (
            <span className="absolute right-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 animate-spin rounded-full border-2 border-indigo-400 border-t-transparent" />
          ) : search ? (
            <button
              type="button"
              aria-label="清空搜索"
              onClick={() => {
                setSearch('');
                setDebounced('');
              }}
              className="absolute right-2 top-1/2 flex h-7 w-7 -translate-y-1/2 items-center justify-center rounded-full bg-slate-100 text-[13px] text-slate-500"
            >
              ×
            </button>
          ) : null}
        </div>
        {debounced ? (
          <div className="px-1 text-[11px] text-slate-500">
            {ticker ? `按股票代码 ${ticker} 过滤` : `关键词「${debounced}」`}
            {hasRange
              ? ` · ${dateFrom || '不限'} ~ ${dateTo || '今天'}`
              : ' · 近 90 天'}
            {' · '}共 {total} 条
            {news.isFetching ? ' · 搜索中…' : ''}
          </div>
        ) : null}
      </div>

      <Card padded={false}>
        {news.isLoading ? (
          <div className="space-y-3 px-4 py-4">
            <SkeletonBlock h={44} />
            <SkeletonBlock h={44} />
            <SkeletonBlock h={44} />
          </div>
        ) : news.isError ? (
          <ErrorState message={errText(news.error)} onRetry={() => void news.refetch()} />
        ) : !items.length ? (
          <EmptyState title="没有符合条件的文章" hint="换个订阅、情绪或关键词试试。" />
        ) : (
          items.map((n, i) => (
            <ListRow
              key={`${n.id}-${i}`}
              title={n.title}
              sub={`${n.source || '—'} · ${(n.publishedAt || '').slice(0, 16).replace('T', ' ')}`}
              badge={sentimentChip(n.sentiment)}
              onClick={() => {
                rememberScroll();
                navigate(`/news/${encodeURIComponent(n.id)}`);
              }}
            />
          ))
        )}
      </Card>

      {/* 触底哨兵：刷到底部自动加载下一页 */}
      <div ref={loadMoreRef} className="flex h-12 items-center justify-center text-[11px] text-slate-400">
        {news.isFetchingNextPage ? (
          <span className="inline-flex items-center gap-1.5">
            <span className="h-3 w-3 animate-spin rounded-full border-2 border-indigo-400 border-t-transparent" />
            加载下一页…
          </span>
        ) : news.hasNextPage ? (
          <button
            type="button"
            onClick={() => void news.fetchNextPage()}
            className="m-hit justify-center px-4 font-semibold text-indigo-600"
          >
            继续上滑加载更多
          </button>
        ) : items.length ? (
          <span>已经到底了 · 共 {total.toLocaleString()} 条</span>
        ) : null}
      </div>

      {showTop ? (
        <button
          type="button"
          aria-label="回到顶部"
          onClick={() => document.querySelector('.m-main')?.scrollTo({ top: 0, behavior: 'smooth' })}
          className="fixed right-3 z-30 flex h-10 w-10 items-center justify-center rounded-full border border-slate-200 bg-white text-slate-600 shadow-lg md:right-[calc(var(--m-rail-w)+12px)]"
          style={{ bottom: 'calc(var(--m-tab-h) + var(--m-safe-b) + 14px)' }}
        >
          <ArrowUp size={17} />
        </button>
      ) : null}

      <BottomSheet
        open={dateOpen}
        title="日期范围"
        onClose={() => setDateOpen(false)}
        footer={
          <div className="flex gap-2">
            <PrimaryButton
              tone="neutral"
              onClick={() => {
                setRange('', '');
                setDateOpen(false);
              }}
            >
              重置
            </PrimaryButton>
            <PrimaryButton onClick={applyDraft}>应用</PrimaryButton>
          </div>
        }
      >
        <div className="mb-3">
          <div className="mb-1.5 text-[12px] font-semibold text-slate-600">快捷</div>
          <div className="flex flex-wrap gap-2">
            <Chip onClick={() => applyPreset(1)}>今天</Chip>
            <Chip onClick={() => applyPreset(7)}>近 7 天</Chip>
            <Chip onClick={() => applyPreset(30)}>近 30 天</Chip>
            <Chip onClick={() => applyPreset(90)}>近 90 天</Chip>
            <Chip
              onClick={() => {
                setRange('', '');
                setDateOpen(false);
              }}
            >
              全部
            </Chip>
          </div>
        </div>
        <div className="grid grid-cols-2 gap-2">
          <label className="block">
            <span className="mb-1 block text-[12px] text-slate-500">从</span>
            <input
              type="date"
              value={draftFrom}
              max={draftTo || undefined}
              onChange={(e) => setDraftFrom(e.target.value)}
              className="h-10 w-full rounded-lg border border-slate-200 bg-white px-2 text-[14px] text-slate-900 outline-none focus:border-indigo-400"
            />
          </label>
          <label className="block">
            <span className="mb-1 block text-[12px] text-slate-500">到</span>
            <input
              type="date"
              value={draftTo}
              min={draftFrom || undefined}
              onChange={(e) => setDraftTo(e.target.value)}
              className="h-10 w-full rounded-lg border border-slate-200 bg-white px-2 text-[14px] text-slate-900 outline-none focus:border-indigo-400"
            />
          </label>
        </div>
        <div className="mt-2 text-[11px] leading-relaxed text-slate-500">
          按北京时间日界筛选；只填一端表示另一端不限。日期范围与关键词检索同时生效。
        </div>
      </BottomSheet>
    </div>
  );
};

export default NewsPage;
