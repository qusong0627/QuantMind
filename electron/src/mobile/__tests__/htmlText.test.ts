/** 资讯正文 HTML → 纯文本 的回归测试（用户实测：正文把 <p><b> 原样显示出来）。
 *
 * 口径：块级标签切段、`<br>` 段内换行、行内标签只留文字、脚本/样式丢弃、
 * 常见实体解码、二次转义的 HTML 也要能认；任何情况下都不把标签留在正文里。
 */

import { describe, expect, it } from 'vitest';
import { htmlToBlocks, htmlToParagraphs, stripHtml } from '../htmlText';

const SAMPLE =
  '<p><b>美国肯塔基州路易斯维尔发生枪击事件 7 人受伤</b><br>当地时间 11 月 27 日晚，' +
  '美国肯塔基州路易斯维尔市梅尔伍德艺术中心发生枪击事件，造成 7 人受伤，其中包括两名青少年。' +
  '警方初步判断，事发时现场正在举行生日聚会。（央视新闻）</p>';

describe('htmlToBlocks', () => {
  it('用户样例：单段落，标题加粗与换行都转成纯文本', () => {
    const blocks = htmlToBlocks(SAMPLE);
    expect(blocks).toHaveLength(1);
    expect(blocks[0].kind).toBe('p');
    expect(blocks[0].text).toContain('美国肯塔基州路易斯维尔发生枪击事件 7 人受伤');
    expect(blocks[0].text).toContain('（央视新闻）');
    expect(blocks[0].text).not.toMatch(/<[^>]+>/);
    // <br> 在段内保留为换行
    expect(blocks[0].text.split('\n').length).toBe(2);
  });

  it('多个 <p> 切成多段，空段落丢弃', () => {
    const blocks = htmlToBlocks('<p>第一段</p><p> </p><p>第二段</p>');
    expect(blocks.map((b) => b.text)).toEqual(['第一段', '第二段']);
  });

  it('<h2> 保留为小标题', () => {
    const blocks = htmlToBlocks('<p>导语</p><h2>一、事件经过</h2><p>正文</p>');
    expect(blocks.map((b) => b.kind)).toEqual(['p', 'h', 'p']);
    expect(blocks[1].text).toBe('一、事件经过');
  });

  it('行内标签只留文字（a/b/span/strong）', () => {
    const blocks = htmlToBlocks('<p>见 <a href="https://x">链接</a> 与 <strong>重点</strong></p>');
    expect(blocks[0].text).toBe('见 链接 与 重点');
  });

  it('脚本与样式整段丢弃', () => {
    const blocks = htmlToBlocks('<p>正文</p><script>alert(1)</script><style>p{}</style>');
    expect(blocks).toHaveLength(1);
    expect(blocks[0].text).toBe('正文');
  });

  it('实体解码（&nbsp; &amp; &quot; &ldquo;）', () => {
    const blocks = htmlToBlocks('<p>A&nbsp;B &amp; C &quot;D&quot; &ldquo;E&rdquo;</p>');
    expect(blocks[0].text).toBe('A B & C "D" “E”');
  });

  it('二次转义的 HTML（&lt;p&gt;）也能切成段落', () => {
    const blocks = htmlToBlocks('&lt;p&gt;第一段&lt;/p&gt;&lt;p&gt;第二段&lt;/p&gt;');
    expect(blocks.map((b) => b.text)).toEqual(['第一段', '第二段']);
  });

  it('纯文本按空行分段；短文本整块保留', () => {
    expect(htmlToParagraphs('第一段\n\n第二段')).toEqual(['第一段', '第二段']);
    expect(htmlToParagraphs('只有一行')).toEqual(['只有一行']);
  });

  it('嵌套 div 里的段落不会被压成一段', () => {
    const blocks = htmlToBlocks('<div><div><p>甲</p><p>乙</p></div></div>');
    expect(blocks.map((b) => b.text)).toEqual(['甲', '乙']);
  });

  it('空输入返回空数组', () => {
    expect(htmlToBlocks('')).toEqual([]);
    expect(htmlToBlocks('   ')).toEqual([]);
  });
});

describe('stripHtml', () => {
  it('单行化：去标签、去多余空白', () => {
    expect(stripHtml('<p>标题<br>续行</p>')).toBe('标题 续行');
  });

  it('列表标题里的标签与实体都不外露', () => {
    const out = stripHtml('<b>A&amp;B</b>&nbsp;公司');
    expect(out).toBe('A&B 公司');
  });
});
