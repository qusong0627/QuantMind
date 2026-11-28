/** 资讯正文的 HTML → 纯文本渲染（不做 innerHTML，天然免疫 XSS）。
 *
 * 背景（2026-11-29）：RSS 源正文大量带 `<p><b>…</b></p>` 这类标签，直接当文本渲染
 * 会把标签原样显示。这里用 DOMParser 解析成**惰性文档**（脚本/图片不会执行），
 * 再按块级元素切成段落，`<br>` 保留为段内换行；行内标签（b/i/a/span）只留文字。
 */

const BLOCK_TAGS = new Set([
  'P',
  'DIV',
  'SECTION',
  'ARTICLE',
  'HEADER',
  'FOOTER',
  'MAIN',
  'ASIDE',
  'LI',
  'UL',
  'OL',
  'H1',
  'H2',
  'H3',
  'H4',
  'H5',
  'H6',
  'BLOCKQUOTE',
  'PRE',
  'FIGURE',
  'TABLE',
  'TR',
]);

const DROP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'IFRAME', 'SVG', 'VIDEO', 'AUDIO']);

const HEADING_TAGS = new Set(['H1', 'H2', 'H3', 'H4', 'H5', 'H6']);

export interface TextBlock {
  text: string;
  /** h = 原文标题（<h1>-<h6>），p = 正文段落 */
  kind: 'h' | 'p';
}

/** 段内文本：递归取文字，`<br>` → 换行；空白折叠 */
function inlineText(el: Node): string {
  let out = '';
  el.childNodes.forEach((node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      out += node.textContent ?? '';
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = (node as Element).tagName;
    if (DROP_TAGS.has(tag)) return;
    if (tag === 'BR') {
      out += '\n';
      return;
    }
    out += inlineText(node);
  });
  return out;
}

function clean(text: string): string {
  return text
    .replace(/ /g, ' ')
    .replace(/​/g, '')
    .replace(/[ \t\f\v]+/g, ' ')
    .split('\n')
    .map((line) => line.trim())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function walk(el: Node, out: TextBlock[]): void {
  let buf = '';
  const flush = () => {
    const text = clean(buf);
    if (text) out.push({ text, kind: 'p' });
    buf = '';
  };
  el.childNodes.forEach((node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      buf += node.textContent ?? '';
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = (node as Element).tagName;
    if (DROP_TAGS.has(tag)) return;
    if (tag === 'BR') {
      buf += '\n';
      return;
    }
    if (BLOCK_TAGS.has(tag)) {
      flush();
      if (HEADING_TAGS.has(tag)) {
        const text = clean(inlineText(node));
        if (text) out.push({ text, kind: 'h' });
      } else {
        walk(node, out);
      }
      flush();
      return;
    }
    buf += inlineText(node);
  });
  flush();
}

/** HTML/纯文本 → 段落数组。无标签时按空行/单换行切分。 */
export function htmlToBlocks(input: string): TextBlock[] {
  const raw = (input ?? '').trim();
  if (!raw) return [];
  const hasMarkup = /<\/?[a-z][^>]*>/i.test(raw);
  // 二次转义（&lt;p&gt;…）也当 HTML 处理：先解码一次再走同一路径
  if (!hasMarkup && /&lt;\/?[a-z]/i.test(raw)) {
    return htmlToBlocks(stripHtml(raw, { keepTags: true }));
  }
  if (!hasMarkup) {
    const byBlank = raw.split(/\n{2,}/).map((x) => clean(x)).filter(Boolean);
    const pieces = byBlank.length > 1 || raw.length < 200 ? byBlank : raw.split(/\n+/).map((x) => clean(x)).filter(Boolean);
    return pieces.map((text) => ({ text, kind: 'p' as const }));
  }
  if (typeof DOMParser === 'undefined') {
    return [{ text: stripHtml(raw), kind: 'p' }];
  }
  try {
    const doc = new DOMParser().parseFromString(raw, 'text/html');
    const out: TextBlock[] = [];
    walk(doc.body, out);
    return out;
  } catch {
    return [{ text: stripHtml(raw), kind: 'p' }];
  }
}

/** 只要纯文本段落（忽略标题层级）。 */
export function htmlToParagraphs(input: string): string[] {
  return htmlToBlocks(input).map((b) => b.text);
}

/** 单行纯文本（列表标题/摘要用）：去标签、解常见实体、折叠空白。
 *  ``keepTags`` 只解实体、保留标签（用于识别二次转义的 HTML 正文）。 */
export function stripHtml(input: string, opts?: { keepTags?: boolean }): string {
  const keepTags = opts?.keepTags === true;
  let s = input ?? '';
  if (!keepTags) {
    s = s
      .replace(/<script[\s\S]*?<\/script>/gi, ' ')
      .replace(/<style[\s\S]*?<\/style>/gi, ' ')
      .replace(/<br\s*\/?>/gi, ' ')
      .replace(/<\/(p|div|li|h[1-6])>/gi, ' ')
      .replace(/<[^>]+>/g, '');
  }
  s = s
    .replace(/&nbsp;/gi, ' ')
    .replace(/&amp;/gi, '&')
    .replace(/&lt;/gi, '<')
    .replace(/&gt;/gi, '>')
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'")
    .replace(/&ldquo;/gi, '“')
    .replace(/&rdquo;/gi, '”')
    .replace(/&lsquo;/gi, '‘')
    .replace(/&rsquo;/gi, '’')
    .replace(/&mdash;/gi, '—')
    .replace(/&hellip;/gi, '…')
    .replace(/&#(\d+);/g, (_, code) => {
      const n = Number(code);
      return Number.isFinite(n) ? String.fromCharCode(n) : '';
    });
  return keepTags ? s.trim() : s.replace(/\s+/g, ' ').trim();
}
