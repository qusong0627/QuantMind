import React, { useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { ChevronLeft, Search } from 'lucide-react';
import { Card, EmptyState, ErrorState, SkeletonBlock } from '../ui';
import { useNewsSubscriptions } from '../api';
import { errText } from '../errors';

const MAX_RENDER = 400;

const Row: React.FC<{
  title: string;
  sub?: string;
  right?: React.ReactNode;
  active?: boolean;
  onClick: () => void;
}> = ({ title, sub, right, active, onClick }) => (
  <button
    type="button"
    onClick={onClick}
    className={`flex w-full items-center justify-between gap-3 border-b border-slate-100 px-4 py-3 text-left last:border-0 ${
      active ? 'bg-indigo-50' : 'bg-white active:bg-slate-50'
    }`}
  >
    <span className="min-w-0">
      <span className={`block truncate text-[14px] font-semibold ${active ? 'text-indigo-700' : 'text-slate-800'}`}>
        {title}
      </span>
      {sub ? <span className="mt-0.5 block truncate text-[11px] text-slate-500">{sub}</span> : null}
    </span>
    <span className="shrink-0 text-[11px] text-slate-500">{right}</span>
  </button>
);

/** 订阅选择：整页（不是底部半屏），几百个源可搜索 */
const NewsSubscriptionsPage: React.FC = () => {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const curFolder = params.get('folder');
  const curSource = params.get('source');

  const subs = useNewsSubscriptions();
  const [query, setQuery] = useState('');

  const folders = subs.data?.folders ?? [];
  const sources = subs.data?.sources ?? [];
  const q = query.trim();

  const shownFolders = useMemo(
    () => (q ? folders.filter((f) => f.name.includes(q)) : folders).slice(0, MAX_RENDER),
    [folders, q],
  );
  const shownSources = useMemo(
    () => (q ? sources.filter((s) => s.name.includes(q)) : sources).slice(0, MAX_RENDER),
    [sources, q],
  );

  const back = (search: string) => navigate(`/news${search ? `?${search}` : ''}`, { replace: true });
  const backToNews = () =>
    navigate(`/news${params.toString() ? `?${params.toString()}` : ''}`, { replace: true });

  return (
    <div className="m-page">
      <button
        type="button"
        onClick={backToNews}
        className="m-hit w-fit gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
      >
        <ChevronLeft size={14} /> 返回资讯
      </button>

      <header className="px-1">
        <div className="text-[20px] font-black tracking-tight text-slate-900">订阅</div>
        <div className="mt-0.5 text-[11px] text-slate-500">
          {folders.length} 个订阅夹 · {sources.length} 个源
        </div>
      </header>

      <div className="relative px-1">
        <Search size={15} className="pointer-events-none absolute left-4 top-1/2 -translate-y-1/2 text-slate-400" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="搜索订阅夹 / 订阅源"
          enterKeyHint="search"
          className="h-10 w-full rounded-xl border border-slate-200 bg-white pl-10 pr-9 text-[16px] text-slate-900 outline-none focus:border-indigo-400"
        />
        {query ? (
          <button
            type="button"
            aria-label="清空"
            onClick={() => setQuery('')}
            className="absolute right-2 top-1/2 flex h-7 w-7 -translate-y-1/2 items-center justify-center rounded-full bg-slate-100 text-[13px] text-slate-500"
          >
            ×
          </button>
        ) : null}
      </div>

      {subs.isLoading ? (
        <Card padded={false}>
          <div className="space-y-3 px-4 py-4">
            <SkeletonBlock h={40} />
            <SkeletonBlock h={40} />
            <SkeletonBlock h={40} />
          </div>
        </Card>
      ) : subs.isError ? (
        <Card>
          <ErrorState message={errText(subs.error)} onRetry={() => void subs.refetch()} />
        </Card>
      ) : (
        <>
          <Card padded={false}>
            <Row
              title="全部订阅"
              sub={`${sources.length} 个源`}
              active={!curFolder && !curSource}
              right="查看全部"
              onClick={() => back('')}
            />
          </Card>

          {shownFolders.length ? (
            <>
              <div className="px-1 pt-1 text-[11px] font-bold uppercase tracking-wide text-slate-500">
                订阅夹 {q ? `（匹配 ${shownFolders.length}）` : `· ${folders.length}`}
              </div>
              <Card padded={false}>
                {shownFolders.map((f) => (
                  <Row
                    key={f.id}
                    title={f.name}
                    sub={`${f.count} 个源`}
                    active={curFolder === String(f.id) && !curSource}
                    right={f.unread ? `${f.unread} 未读` : ''}
                    onClick={() => back(`folder=${f.id}`)}
                  />
                ))}
              </Card>
            </>
          ) : null}

          {shownSources.length ? (
            <>
              <div className="px-1 pt-1 text-[11px] font-bold uppercase tracking-wide text-slate-500">
                订阅源 {q ? `（匹配 ${shownSources.length}）` : `· ${sources.length}`}
                {!q && sources.length > MAX_RENDER ? `（只显示前 ${MAX_RENDER}，可用搜索）` : ''}
              </div>
              <Card padded={false}>
                {shownSources.map((s) => (
                  <Row
                    key={s.id}
                    title={s.name}
                    sub={folders.find((f) => f.id === s.folderId)?.name}
                    active={curSource === String(s.id)}
                    right={s.unread ? `${s.unread} 未读` : ''}
                    onClick={() => back(`source=${s.id}`)}
                  />
                ))}
              </Card>
            </>
          ) : null}

          {q && !shownFolders.length && !shownSources.length ? (
            <Card>
              <EmptyState title="没有匹配的订阅" hint="换个关键词试试。" />
            </Card>
          ) : null}
        </>
      )}
    </div>
  );
};

export default NewsSubscriptionsPage;
