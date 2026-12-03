#!/usr/bin/env python3
"""Build the QuantMind model handbook HTML and PDF.

Usage:
    python3 build.py
Outputs:
    handbook.html (next to this script)
    ../QuantMind_13模型训练与预测_大白话手册_20261203.pdf
"""
from __future__ import annotations

import html
import re
import shutil
import subprocess
import sys
from pathlib import Path

from markdown_it import MarkdownIt

HERE = Path(__file__).resolve().parent
OUT_PDF = HERE.parent / "QuantMind_13模型训练与预测_大白话手册_20261203.pdf"

PARTS = [
    "00_cover.md",
    "01_system.md",
    "02_models_a.md",
    "03_models_b.md",
    "04_cases.md",
]


def collect_headings(sources: list[tuple[str, str]]) -> list[dict]:
    """Collect chapter-level (h1) headings, skipping fenced code blocks.

    The printed TOC intentionally stays at chapter level; a 200-entry
    sub-section TOC would run for many pages and bury the chapters.
    """
    entries: list[dict] = []
    for name, text in sources:
        in_fence = False
        for raw in text.splitlines():
            line = raw.rstrip()
            if line.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            m = re.match(r"^(#{1})\s+(.+?)\s*$", line)
            if not m:
                continue
            title = m.group(2).strip()
            # Skip the TOC title itself and HTML-only headings.
            if title == "目录":
                continue
            entries.append(
                {
                    "level": 1,
                    "title": title,
                    "id": f"sec-{len(entries)}",
                }
            )
    return entries


def build_toc(entries: list[dict]) -> str:
    out: list[str] = ['<ul class="toc-list">']
    i = 0
    while i < len(entries):
        entry = entries[i]
        if entry["level"] == 1:
            out.append(
                f'<li class="toc-h1"><a href="#{entry["id"]}">'
                f'{html.escape(entry["title"])}</a>'
            )
            j = i + 1
            if j < len(entries) and entries[j]["level"] == 2:
                out.append('<ul class="toc-sub">')
                while j < len(entries) and entries[j]["level"] == 2:
                    sub = entries[j]
                    out.append(
                        f'<li class="toc-h2"><a href="#{sub["id"]}">'
                        f'{html.escape(sub["title"])}</a></li>'
                    )
                    j += 1
                out.append("</ul>")
            out.append("</li>")
            i = j
        else:
            out.append(
                f'<li class="toc-h2"><a href="#{entry["id"]}">'
                f'{html.escape(entry["title"])}</a></li>'
            )
            i += 1
    out.append("</ul>")
    return "\n".join(out)


def add_heading_ids(rendered: str, entries: list[dict]) -> str:
    """Add ids to plain markdown-rendered h1 tags in document order.

    Raw HTML headings in the cover use class attributes and are intentionally
    not matched (the regex requires the tag to be exactly <h1>).
    """
    pattern = re.compile(r"<h1>(.*?)</h1>", re.S)
    state = {"i": 0}

    def repl(match: re.Match) -> str:
        idx = state["i"]
        if idx >= len(entries):
            return match.group(0)
        entry = entries[idx]
        state["i"] += 1
        return f'<h1 id="{entry["id"]}">{match.group(1)}</h1>'

    rendered = pattern.sub(repl, rendered)
    if state["i"] != len(entries):
        print(
            f"WARNING: heading count mismatch: rendered={state['i']} toc={len(entries)}",
            file=sys.stderr,
        )
    return rendered


CSS = r"""
* { box-sizing: border-box; -webkit-print-color-adjust: exact; print-color-adjust: exact; }

@page {
  size: A4;
  margin: 20mm 18mm 18mm 18mm;
  @top-left {
    content: "QuantMind · 看懂模型，才敢用模型";
    font-family: "Noto Sans CJK SC", sans-serif;
    font-size: 7.4pt;
    color: #8b8b8b;
    letter-spacing: 0.2pt;
  }
  @top-right {
    content: "13 模型大白话手册 · v1.0";
    font-family: "Noto Sans CJK SC", sans-serif;
    font-size: 7.4pt;
    color: #8b8b8b;
  }
  @bottom-center {
    content: counter(page) " / " counter(pages);
    font-family: "Noto Sans CJK SC", sans-serif;
    font-size: 8pt;
    color: #8b8b8b;
  }
}

@page cover {
  size: A4;
  margin: 0;
  @top-left { content: none; }
  @top-right { content: none; }
  @bottom-center { content: none; }
}

html { font-size: 10.2pt; }

body {
  margin: 0;
  font-family: "Noto Serif CJK SC", "Noto Serif CJK TC", serif;
  font-size: 10.2pt;
  line-height: 1.72;
  color: #1d1d1b;
}

/* ── Cover ─────────────────────────────────────────────────────── */
.cover {
  page: cover;
  width: 210mm;
  height: 296mm;
  padding: 23mm 20mm 15mm;
  background: #101820;
  color: #f7f2e7;
  display: flex;
  flex-direction: column;
  position: relative;
  overflow: hidden;
}
.cover::before {
  content: "";
  position: absolute;
  top: -34mm; right: -34mm;
  width: 130mm; height: 130mm;
  border-radius: 50%;
  background: radial-gradient(circle at center, rgba(200,164,92,.24), rgba(200,164,92,0) 70%);
}
.cover::after {
  content: "";
  position: absolute;
  left: -44mm; bottom: -44mm;
  width: 150mm; height: 150mm;
  border-radius: 50%;
  background: radial-gradient(circle at center, rgba(166,58,43,.24), rgba(166,58,43,0) 70%);
}
.cover > * { position: relative; z-index: 1; }
.cover-mark {
  width: 16mm; height: 16mm;
  border: 1pt solid #c8a45c;
  border-radius: 50%;
  display: flex; align-items: center; justify-content: center;
  font-family: "Noto Serif CJK SC", serif;
  font-size: 11pt; letter-spacing: 2pt;
  color: #c8a45c;
  margin-bottom: 11mm;
}
.cover-kicker {
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 8pt;
  letter-spacing: 2.6pt;
  color: #c8a45c;
  margin-bottom: 8mm;
}
.cover h1.cover-title {
  break-before: avoid;
  page-break-before: avoid;
  break-after: avoid;
  font-family: "Noto Serif CJK SC", serif;
  font-size: 38pt;
  font-weight: 700;
  line-height: 1.22;
  letter-spacing: 0.5pt;
  margin: 0 0 9mm;
  padding: 0;
  border: none;
  color: #f7f2e7;
}
.cover-subtitle {
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 12.5pt;
  line-height: 1.85;
  color: #d8d0c0;
  margin: 0 0 10mm;
}
.cover-rule {
  width: 32mm; height: 1.4pt;
  background: #a63a2b;
  margin-bottom: 9mm;
}
.cover-note {
  font-size: 9.4pt;
  line-height: 1.95;
  color: #b8b0a0;
  margin: 0;
}
.cover-meta {
  margin-top: auto;
  display: flex;
  gap: 9mm;
  padding-top: 4mm;
  border-top: 0.4pt solid rgba(200,164,92,.36);
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 7.8pt;
  letter-spacing: 0.8pt;
  color: #c8a45c;
}
.cover-disclaimer {
  margin: 4mm 0 0;
  font-size: 6.8pt;
  line-height: 1.65;
  color: rgba(247,242,231,.46);
}

/* ── Headings ──────────────────────────────────────────────────── */
h1, h2, h3, h4 {
  font-family: "Noto Sans CJK SC", "Noto Sans CJK TC", sans-serif;
  color: #17202a;
  font-weight: 700;
}

h1 {
  break-before: page;
  page-break-before: always;
  break-after: avoid;
  page-break-after: avoid;
  font-size: 21pt;
  line-height: 1.34;
  letter-spacing: 0.3pt;
  margin: 0 0 8mm;
  padding-top: 5mm;
  border-top: 1.4pt solid #a63a2b;
}
h2 {
  break-after: avoid;
  page-break-after: avoid;
  font-size: 14.5pt;
  line-height: 1.45;
  margin: 9mm 0 4mm;
  padding-left: 3.2mm;
  border-left: 2.6pt solid #a63a2b;
}
h3 {
  break-after: avoid;
  page-break-after: avoid;
  font-size: 11.6pt;
  line-height: 1.5;
  margin: 6mm 0 2.5mm;
  color: #2a3850;
}
h4 {
  break-after: avoid;
  font-size: 10.4pt;
  margin: 4mm 0 2mm;
  color: #3a4a62;
}

p { margin: 0 0 3.7mm; text-align: left; line-break: strict; }
strong { font-weight: 700; color: #141414; }
em { font-style: normal; color: #a63a2b; }

ul, ol { margin: 2mm 0 4.2mm; padding-left: 6mm; }
li { margin-bottom: 1.2mm; text-align: left; line-break: strict; }
li > p { margin-bottom: 1.2mm; }

a { color: inherit; text-decoration: none; }

/* ── Code ──────────────────────────────────────────────────────── */
code {
  font-family: "Noto Sans Mono CJK SC", monospace;
  font-size: 8.6pt;
  background: #f1efe9;
  padding: 0.3mm 1.1mm;
  border-radius: 0.8mm;
  color: #7a2e24;
}
pre {
  background: #f7f4ed;
  border: 0.4pt solid #e2dbcd;
  border-radius: 1.2mm;
  padding: 3mm 4mm;
  margin: 3mm 0 4.5mm;
  font-family: "Noto Sans Mono CJK SC", monospace;
  font-size: 8.3pt;
  line-height: 1.58;
  white-space: pre-wrap;
  word-break: break-word;
  break-inside: avoid;
  page-break-inside: avoid;
}
pre code { background: none; padding: 0; color: #2b2b2b; font-size: inherit; }

/* ── Tables ────────────────────────────────────────────────────── */
table {
  width: 100%;
  border-collapse: collapse;
  margin: 3.5mm 0 5mm;
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 8.4pt;
  line-height: 1.45;
  break-inside: avoid;
  page-break-inside: avoid;
}
thead { display: table-header-group; }
th {
  background: #17202a;
  color: #ffffff;
  font-weight: 600;
  text-align: left;
  padding: 2mm 2.2mm;
  border: 0.4pt solid #17202a;
  vertical-align: middle;
}
td {
  padding: 1.7mm 2.2mm;
  border-bottom: 0.4pt solid #ddd6c8;
  vertical-align: top;
}
tr:nth-child(even) td { background: #faf8f2; }
tr { break-inside: avoid; page-break-inside: avoid; }

/* ── Callouts / quotes ─────────────────────────────────────────── */
blockquote {
  margin: 4.5mm 0 5mm;
  padding: 3.6mm 4.6mm;
  background: #faf6ec;
  border-left: 3pt solid #a63a2b;
  border-radius: 0 1.2mm 1.2mm 0;
  color: #33322e;
  font-size: 9.6pt;
  break-inside: avoid;
  page-break-inside: avoid;
}
blockquote p { margin: 0 0 1.6mm; }
blockquote p:last-child { margin-bottom: 0; }
blockquote strong:first-child { color: #a63a2b; }

.callout {
  margin: 5mm 0;
  padding: 4mm 4.8mm;
  background: #faf6ec;
  border: 0.4pt solid #e7dfcf;
  border-left: 3.2pt solid #a63a2b;
  border-radius: 0 1.4mm 1.4mm 0;
  font-size: 9.5pt;
  break-inside: avoid;
  page-break-inside: avoid;
}
.callout p { margin: 0 0 1.8mm; }
.callout p:last-child { margin-bottom: 0; }
.callout ol, .callout ul { margin: 1.5mm 0 0; }
.callout-title {
  font-family: "Noto Sans CJK SC", sans-serif;
  font-weight: 700;
  color: #a63a2b;
  font-size: 9.8pt;
  letter-spacing: 0.2pt;
}
.callout-warn {
  background: #fdf7e9;
  border-left-color: #b07a1e;
}
.callout-warn .callout-title { color: #8a5d12; }

/* ── TOC ───────────────────────────────────────────────────────── */
.toc-page {
  break-before: page;
  page-break-before: always;
}
h1.toc-title {
  break-before: avoid;
  page-break-before: avoid;
  font-size: 24pt;
  border-top: none;
  padding-top: 0;
  margin-bottom: 9mm;
  color: #17202a;
}
.toc-list {
  list-style: none;
  margin: 0;
  padding: 0;
}
.toc-h1 {
  font-family: "Noto Sans CJK SC", sans-serif;
  font-weight: 600;
  font-size: 10.3pt;
  line-height: 1.5;
  color: #17202a;
  margin: 3.2mm 0 1mm;
}
.toc-sub {
  list-style: none;
  margin: 0 0 1.6mm;
  padding-left: 6mm;
}
.toc-h2 {
  font-family: "Noto Sans CJK SC", sans-serif;
  font-size: 8.6pt;
  line-height: 1.55;
  color: #5e5e5e;
  margin: 0.7mm 0;
}
.toc a { color: inherit; }

/* ── Print refinements ─────────────────────────────────────────── */
p, li { orphans: 3; widows: 3; }
hr { border: none; border-top: 0.5pt solid #d8d0c0; margin: 6mm 0; }
img { max-width: 100%; }
p.final-disclaimer {
  margin: 4mm 0 0;
  padding-top: 2.5mm;
  border-top: 0.5pt solid #d8d0c0;
  font-size: 8.4pt;
  line-height: 1.6;
  color: #6b6b6b;
}
"""

HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>QuantMind 模型训练与预测手册：13 个模型的大白话讲解</title>
<style>
{css}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def add_pdf_outline(pdf_path: Path, titles: list[str]) -> None:
    """Add chapter-level bookmarks while preserving pages, links and fonts."""
    try:
        import pypdf
    except ImportError:
        print("pypdf not installed; skipping PDF outline", file=sys.stderr)
        return
    reader = pypdf.PdfReader(str(pdf_path))
    writer = pypdf.PdfWriter()
    writer.clone_document_from_reader(reader)
    added = 0
    for idx, title in enumerate(titles):
        dest = reader.named_destinations.get(f"/sec-{idx}")
        if dest is None:
            continue
        page_index = reader.get_destination_page_number(dest)
        writer.add_outline_item(title, page_index)
        added += 1
    tmp = pdf_path.with_suffix(".outline.tmp.pdf")
    with open(tmp, "wb") as handle:
        writer.write(handle)
    tmp.replace(pdf_path)
    print(f"outline: {added} bookmarks")


def main() -> int:
    sources: list[tuple[str, str]] = []
    for name in PARTS:
        path = HERE / name
        if not path.exists():
            raise SystemExit(f"missing source: {path}")
        sources.append((name, path.read_text(encoding="utf-8")))

    entries = collect_headings(sources)
    toc_html = build_toc(entries)

    md = MarkdownIt("gfm-like", {"html": True, "typographer": False})
    rendered_parts: list[str] = []
    for _, text in sources:
        rendered_parts.append(md.render(text))
    body = "\n".join(rendered_parts)
    body = body.replace("{{TOC}}", toc_html)
    body = add_heading_ids(body, entries)

    html_doc = HTML_TEMPLATE.format(css=CSS, body=body)
    html_path = HERE / "handbook.html"
    html_path.write_text(html_doc, encoding="utf-8")

    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chromium:
        raise SystemExit("chromium not found")
    cmd = [
        chromium,
        "--headless",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--no-pdf-header-footer",
        "--run-all-compositor-stages-before-draw",
        "--virtual-time-budget=8000",
        f"--print-to-pdf={OUT_PDF}",
        html_path.as_uri(),
    ]
    print("running:", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr, file=sys.stderr)
        return proc.returncode
    print(proc.stdout.strip())
    add_pdf_outline(OUT_PDF, [entry["title"] for entry in entries])
    print(f"PDF: {OUT_PDF}")
    print(f"HTML: {html_path}")
    print(f"headings: {len(entries)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
