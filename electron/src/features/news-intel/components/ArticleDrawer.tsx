/** 居中阅读弹层：正文 + 匹配标签 + 依据 + 新闻后走势 + 相关推荐，不跳转。 */

import { useEffect, useState } from 'react';
import { Modal, Spin } from 'antd';
import { ExternalLink, X } from 'lucide-react';
import {
  newsService,
  type NewsArticle,
  type NewsArticleDetail,
} from '../../news/services/newsService';
import { sanitizeHtml } from '../../../utils/sanitizeHtml';
import { htmlToPlainText, isPlaceholderSummary } from '../../news/utils/articleDisplay';
import { highlightText } from '../../news/utils/highlightText';
import type { MarketKey, NewsIntelItem } from '../services/newsIntelService';
import { EventPathChart } from './EventPathChart';

interface ArticleDrawerProps {
  open: boolean;
  item: NewsIntelItem | null;
  market: MarketKey;
  code?: string | null;
  onClose: () => void;
  /** 点匹配到的股票标签 → 打开个股档案（由资讯中心注入）。 */
  onOpenStock?: (code: string) => void;
}

interface RelatedMeta {
  title: string;
  source: string;
  publishedAt: string | null;
  url: string;
}

function sentimentDirection(label?: string | null): string {
  if (label === 'bullish') return '利好';
  if (label === 'bearish') return '利空';
  return '中性';
}

function formatShortTime(iso?: string | null): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso.replace('T', ' ').slice(5, 16);
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

interface TagRowDef {
  label: string;
  items?: string[];
  clickableStock?: boolean;
}

export function ArticleDrawer({
  open,
  item,
  market,
  code,
  onClose,
  onOpenStock,
}: ArticleDrawerProps) {
  const [activeId, setActiveId] = useState<number | null>(null);
  const [relatedMeta, setRelatedMeta] = useState<RelatedMeta | null>(null);
  const [detail, setDetail] = useState<NewsArticleDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [related, setRelated] = useState<NewsArticle[]>([]);
  const [relatedLoading, setRelatedLoading] = useState(false);

  // 打开新文章时重置内部阅读位置，避免上一条的相关推荐残留。
  useEffect(() => {
    if (!open || !item) {
      setActiveId(null);
      setRelatedMeta(null);
      setDetail(null);
      setRelated([]);
      return;
    }
    setActiveId(item.page_id);
    setRelatedMeta(null);
    setRelated([]);
  }, [open, item?.page_id]);

  // 正文：当前阅读页（原文章或相关推荐）统一走同一个接口。
  useEffect(() => {
    if (!open || activeId == null) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    setDetail(null);
    newsService
      .getArticle(activeId)
      .then((d) => {
        if (!cancelled) setDetail(d);
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : '正文加载失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, activeId]);

  // 相关推荐：同股票 > 同事件 > 同行业；最多 8 条，当前文章排除。
  useEffect(() => {
    if (!open || !detail) {
      setRelated([]);
      return;
    }
    const enr = detail.enrichment;
    const params: Parameters<typeof newsService.listArticles>[0] = {
      page_size: 12,
      sort: 'time_desc',
    };
    if (enr?.tickers?.length) {
      params.tickers = enr.tickers.slice(0, 3).join(',');
    } else if (enr?.event_tags?.length) {
      params.event_tags = enr.event_tags.slice(0, 3).join(',');
    } else if (enr?.industries?.length) {
      params.industries = enr.industries.slice(0, 3).join(',');
    } else {
      setRelated([]);
      return;
    }

    let cancelled = false;
    setRelatedLoading(true);
    newsService
      .listArticles(params)
      .then((res) => {
        if (cancelled) return;
        const seen = new Set<number>([detail.id]);
        const items = (res.articles || [])
          .filter((a) => {
            if (seen.has(a.id)) return false;
            seen.add(a.id);
            return true;
          })
          .slice(0, 8);
        setRelated(items);
      })
      .catch(() => {
        if (!cancelled) setRelated([]);
      })
      .finally(() => {
        if (!cancelled) setRelatedLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, detail]);

  const isOriginal = !!item && activeId === item.page_id;
  const title = detail?.title || relatedMeta?.title || item?.title || '';
  const source = detail?.source_name || relatedMeta?.source || item?.source || '未知来源';
  const publishedAt =
    detail?.published_at || relatedMeta?.publishedAt || item?.published_at || '';
  const direction = isOriginal
    ? item?.direction || '中性'
    : sentimentDirection(detail?.enrichment?.sentiment_label);
  const tone = direction === '利好' ? 'up' : direction === '利空' ? 'down' : 'flat';
  const enrichment = detail?.enrichment;

  const html = detail?.content_html || '';
  const plain = (detail?.content || detail?.summary || '').trim();
  const htmlText = htmlToPlainText(html);
  const htmlUsable =
    html.trim() !== '' && !isPlaceholderSummary(htmlText, title);
  const plainUsable = plain !== '' && !isPlaceholderSummary(plain, title);

  const tagRows: TagRowDef[] = [
    { label: '股票', items: enrichment?.tickers, clickableStock: true },
    { label: '行业', items: enrichment?.industries },
    { label: '事件', items: enrichment?.event_tags },
    { label: '国家', items: enrichment?.countries },
    { label: '地区', items: enrichment?.regions },
    { label: '关键词', items: enrichment?.key_terms },
    { label: '省份', items: enrichment?.provinces },
    { label: '城市', items: enrichment?.cities },
    { label: '领导人', items: enrichment?.politicians },
    { label: '调研', items: enrichment?.visits },
    { label: '部门', items: enrichment?.departments },
  ].filter((row) => (row.items?.length || 0) > 0);

  const entitySentiments = Object.entries(enrichment?.entity_sentiments || {})
    .sort(([, a], [, b]) => Math.abs(b) - Math.abs(a))
    .slice(0, 8);

  const openRelated = (article: NewsArticle) => {
    setRelatedMeta({
      title: article.title,
      source: article.source_name || '',
      publishedAt: article.published_at || null,
      url: article.url || '',
    });
    setActiveId(article.id);
  };

  return (
    <Modal
      open={open}
      onCancel={onClose}
      centered
      footer={null}
      width={760}
      destroyOnClose
      closable={false}
      className="ni-article-modal"
      styles={{ body: { padding: 0 } }}
    >
      {item && (
        <div className={`ni-reader ni-reader-${tone}`}>
          <header className="ni-reader-head">
            <div className="ni-reader-top">
              {isOriginal ? (
                <span
                  className={`ni-chip ${
                    item.decision === 'P0'
                      ? 'is-risk'
                      : item.decision === 'P1'
                        ? 'is-warn'
                        : item.decision === 'P2'
                          ? 'is-caution'
                          : item.decision === 'WATCH'
                            ? 'is-watch'
                            : 'is-info'
                  }`}
                >
                  {item.primary_label}
                </span>
              ) : (
                <span className="ni-chip is-info">相关阅读</span>
              )}
              <span className="ni-reader-source">
                {source} · {publishedAt?.replace('T', ' ').slice(0, 16) || ''}
              </span>
              <button
                type="button"
                className="ni-icon-btn ni-reader-close"
                onClick={onClose}
                title="关闭"
              >
                <X size={16} />
              </button>
            </div>
            <h2>{title}</h2>
            <div className="ni-reader-tags">
              <span
                className={`ni-direction ${
                  direction === '利好' ? 'is-up' : direction === '利空' ? 'is-down' : 'is-flat'
                }`}
              >
                {direction}
              </span>
              {isOriginal && <span className="ni-tier">{item.tier}</span>}
              {isOriginal && item.speculative && <span className="ni-tag-spec">投机</span>}
              {isOriginal && item.is_research && <span className="ni-tag-muted">研报</span>}
              {isOriginal && item.is_roundup && <span className="ni-tag-muted">汇总</span>}
              {isOriginal && item.layer > 0 && (
                <span className="ni-tag-muted">转载第 {item.layer} 层</span>
              )}
            </div>
          </header>

          {isOriginal && item.reasons.length > 0 && (
            <section className="ni-reader-block">
              <div className="ni-kicker">依据</div>
              <ul className="ni-reasons is-open">
                {item.reasons.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            </section>
          )}

          {isOriginal && code && item.published_at && item.is_subject && (
            <section className="ni-reader-block">
              <EventPathChart
                market={market}
                code={code}
                date={item.published_at}
                direction={item.direction}
              />
            </section>
          )}
          {isOriginal && code && item.published_at && !item.is_subject && (
            <section className="ni-reader-block">
              <div className="ni-path-note">
                这条只在正文提及该股票（L3），不是个股事件；不做「新闻后走势」归属，避免把市场稿当成个股信号。
              </div>
            </section>
          )}

          {tagRows.length > 0 && (
            <section className="ni-reader-block">
              <div className="ni-kicker">匹配</div>
              <div className="ni-reader-tagrows">
                {tagRows.map((row) => (
                  <div className="ni-reader-tagrow" key={row.label}>
                    <span className="ni-reader-tagrow-label">{row.label}</span>
                    {row.items!.map((tag) =>
                      row.clickableStock && onOpenStock ? (
                        <button
                          type="button"
                          className="ni-reader-tag is-stock"
                          key={tag}
                          title="打开个股档案"
                          onClick={() => onOpenStock(tag)}
                        >
                          {tag}
                        </button>
                      ) : (
                        <span className="ni-reader-tag" key={tag}>
                          {tag}
                        </span>
                      ),
                    )}
                  </div>
                ))}
              </div>
              {entitySentiments.length > 0 && (
                <div className="ni-reader-entity">
                  <span className="ni-reader-tagrow-label">实体情绪</span>
                  {entitySentiments.map(([key, score]) => {
                    const name = key.split(':').slice(1).join(':') || key;
                    const entityTone = score > 0 ? 'is-up' : score < 0 ? 'is-down' : 'is-flat';
                    return (
                      <span className={`ni-entity-sent ${entityTone}`} key={key}>
                        {name} {score > 0 ? '+' : ''}
                        {score.toFixed(2)}
                      </span>
                    );
                  })}
                </div>
              )}
            </section>
          )}

          <section className="ni-reader-block ni-reader-body">
            <div className="ni-kicker">正文</div>
            {loading ? (
              <div className="ni-reader-loading">
                <Spin />
              </div>
            ) : error ? (
              <div className="ni-reader-error">{error}</div>
            ) : htmlUsable ? (
              <div
                className="ni-reader-content"
                dangerouslySetInnerHTML={{ __html: sanitizeHtml(html) }}
              />
            ) : (
              <div className="ni-reader-content">
                {plainUsable ? (
                  <p className="ni-reader-plain">{highlightText(plain, enrichment)}</p>
                ) : (
                  <p className="ni-reader-empty">该来源未提供正文，点「打开原文」阅读。</p>
                )}
              </div>
            )}
          </section>

          {relatedLoading && (
            <div className="ni-related-loading">
              <Spin size="small" />
            </div>
          )}
          {related.length > 0 && (
            <section className="ni-reader-block">
              <div className="ni-kicker">相关推荐</div>
              <div className="ni-related-list">
                {related.map((article) => {
                  const articleTone =
                    article.enrichment?.sentiment_label === 'bullish'
                      ? 'is-up'
                      : article.enrichment?.sentiment_label === 'bearish'
                        ? 'is-down'
                        : 'is-flat';
                  return (
                    <button
                      type="button"
                      className="ni-related-item"
                      key={article.id}
                      onClick={() => openRelated(article)}
                    >
                      <span className={`ni-related-dot ${articleTone}`} />
                      <span className="ni-related-title">{article.title}</span>
                      <span className="ni-related-time">
                        {formatShortTime(article.published_at)}
                      </span>
                    </button>
                  );
                })}
              </div>
            </section>
          )}

          {detail?.url || item.url ? (
            <footer className="ni-reader-foot">
              <a href={detail?.url || item.url} target="_blank" rel="noreferrer">
                <ExternalLink size={14} /> 打开原文
              </a>
              <span>正文由 Huntly 抓取；右侧阅读不改变原始链接。</span>
            </footer>
          ) : null}
        </div>
      )}
    </Modal>
  );
}
