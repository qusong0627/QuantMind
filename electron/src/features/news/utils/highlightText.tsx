import type { ReactNode } from 'react';
import type { NewsEnrichment } from '../services/newsService';

/**
 * 正文关键词高亮：把 enrichment 命中的股票/事件/关键词/行业标黄。
 *
 * 安全：只拼接文本节点与 <mark>，不注入 HTML；调用方负责正文本身的转义/净化。
 * 口径：按词长降序匹配，避免「半导体」被更短的「半导」抢先切断。
 */
export function highlightText(
  text: string,
  enrichment?: NewsEnrichment | null,
): ReactNode {
  if (!text || !enrichment) return text;

  const words: string[] = [];
  (enrichment.tickers || []).forEach((ticker) => words.push(ticker.split('.')[0]));
  (enrichment.event_tags || []).forEach((tag) => words.push(tag));
  (enrichment.key_terms || []).forEach((term) => words.push(term));
  (enrichment.industries || []).forEach((industry) => words.push(industry));

  const unique = Array.from(
    new Set(words.filter((word) => word && word.length >= 2)),
  ).sort((a, b) => b.length - a.length);
  if (unique.length === 0) return text;

  const parts: ReactNode[] = [];
  let remaining = text;
  let key = 0;
  while (remaining.length > 0) {
    let best = -1;
    let bestWord = '';
    for (const word of unique) {
      const index = remaining.indexOf(word);
      if (index !== -1 && (best === -1 || index < best)) {
        best = index;
        bestWord = word;
      }
    }
    if (best === -1) {
      parts.push(remaining);
      break;
    }
    if (best > 0) parts.push(remaining.slice(0, best));
    parts.push(
      <mark key={key++} className="ni-body-mark">
        {bestWord}
      </mark>,
    );
    remaining = remaining.slice(best + bestWord.length);
  }
  return parts;
}
