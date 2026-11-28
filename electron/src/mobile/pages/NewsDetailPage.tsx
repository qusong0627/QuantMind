import React from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { ChevronLeft } from 'lucide-react';
import { apiClient } from '../../services/api-client';
import { Card, ErrorState, SkeletonBlock } from '../ui';
import { errText } from '../errors';
import { htmlToBlocks, stripHtml } from '../htmlText';

interface ArticleDetail {
  title: string;
  source: string;
  publishedAt: string;
  sentiment: number | null;
  content: string;
  url: string;
}

const NewsDetailPage: React.FC = () => {
  const { id = '' } = useParams();
  const navigate = useNavigate();

  const q = useQuery({
    queryKey: ['m', 'news-detail', id],
    queryFn: async (): Promise<ArticleDetail> => {
      const d = await apiClient.get<any>(`/api/v1/news/articles/${encodeURIComponent(id)}`);
      const a = d?.data ?? d ?? {};
      return {
        title: stripHtml(String(a.title ?? '')),
        source: stripHtml(String(a.source ?? a.sources ?? '')),
        publishedAt: String(a.publish_date ?? a.published_at ?? ''),
        sentiment: Number.isFinite(Number(a.sentiment ?? a.sentiment_score))
          ? Number(a.sentiment ?? a.sentiment_score)
          : null,
        content: String(a.content ?? a.summary ?? '').trim(),
        url: String(a.url ?? ''),
      };
    },
    enabled: Boolean(id),
    staleTime: 5 * 60_000,
  });

  const s = q.data?.sentiment ?? null;
  const tag =
    s === null ? null : s > 0.15 ? (
      <span className="rounded bg-rose-50 px-2 py-0.5 text-[11px] font-bold text-rose-600">利好</span>
    ) : s < -0.15 ? (
      <span className="rounded bg-emerald-50 px-2 py-0.5 text-[11px] font-bold text-emerald-600">利空</span>
    ) : (
      <span className="rounded bg-slate-100 px-2 py-0.5 text-[11px] font-bold text-slate-500">中性</span>
    );

  // 正文：HTML → 纯文本块（段落 + 原文小标题）。不做 innerHTML，标签原样显示的问题
  // 与脚本注入风险一并消掉；纯文本正文按空行/单换行切段。
  const blocks = htmlToBlocks(q.data?.content ?? '');

  return (
    <div className="m-page">
      <button
        type="button"
        onClick={() => navigate('/news')}
        className="m-hit w-fit gap-0.5 rounded-full border border-slate-200 bg-white px-3 text-[12px] font-semibold text-slate-600"
      >
        <ChevronLeft size={14} /> 返回资讯
      </button>

      <Card padded={false}>
        {q.isLoading ? (
          <div className="space-y-3 px-5 py-5">
            <SkeletonBlock h={22} />
            <SkeletonBlock h={14} />
            <SkeletonBlock h={120} />
          </div>
        ) : q.isError ? (
          <ErrorState message={errText(q.error)} onRetry={() => void q.refetch()} />
        ) : (
          <article className="mx-auto w-full max-w-[44rem] px-4 py-5 sm:px-6">
            <h1 className="text-[clamp(19px,5.2vw,24px)] font-black leading-[1.35] tracking-tight text-slate-900 [overflow-wrap:anywhere] [text-wrap:pretty]">
              {q.data?.title || '（无标题）'}
            </h1>
            <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-slate-500">
              {tag}
              <span className="truncate">{q.data?.source || '—'}</span>
              <span>{(q.data?.publishedAt || '').slice(0, 16).replace('T', ' ')}</span>
            </div>
            <div className="my-4 h-px bg-slate-100" />
            {blocks.length ? (
              blocks.map((b, i) =>
                b.kind === 'h' ? (
                  <h2
                    key={i}
                    className="mb-2 mt-6 text-[clamp(15px,4.4vw,18px)] font-bold leading-snug text-slate-900 first:mt-0 [text-wrap:pretty]"
                  >
                    {b.text}
                  </h2>
                ) : (
                  <p
                    key={i}
                    className="mb-[1.05em] whitespace-pre-line text-[clamp(15.5px,4.3vw,17px)] leading-[1.9] text-slate-700 [overflow-wrap:anywhere] [text-wrap:pretty] last:mb-0"
                  >
                    {b.text}
                  </p>
                ),
              )
            ) : (
              <p className="text-[15px] leading-[1.8] text-slate-500">
                （正文需要桌面端抓取，或该来源只提供摘要）
              </p>
            )}
            {q.data?.url ? (
              <a
                href={q.data.url}
                target="_blank"
                rel="noreferrer"
                className="m-hit mt-6 justify-center rounded-xl border border-slate-200 text-[13px] font-semibold text-indigo-600"
              >
                查看原文
              </a>
            ) : null}
          </article>
        )}
      </Card>

      <div className="px-1 text-[11px] leading-relaxed text-slate-500">
        情绪标签由金融词典法 + FinBERT 融合生成，仅供参考，不构成投资建议。
      </div>
    </div>
  );
};

export default NewsDetailPage;
