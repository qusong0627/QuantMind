"""迅投（QMT）接口文档同步与变更检测。

抓 6 份文档页 → 抽标题结构 → 与上次快照 diff，用于「技能跟上官方文档更新」。

用法（宿主或容器均可，纯 HTTP）：

    python -m backend.scripts.qmt_api.doc_sync            # 抓取 + 与上次快照对比
    python -m backend.scripts.qmt_api.doc_sync --list   # 只看当前函数清单
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser

BASE = "https://dict.thinktrader.net/innerApi"
PAGES = {
    "data": "data_function.html",
    "system": "system_function.html",
    "trading": "trading_function.html",
    "callback": "callback_function.html",
    "quote": "quote_function.html",
    "enum": "enum_constants.html",
}
QUERY = "?id=5M2071"


def _default_state() -> str:
    """优先容器挂载的 /data，其次仓库内 data/。"""
    env = os.environ.get("QM_DOC_STATE")
    if env:
        return env
    if os.path.isdir("/data"):
        return "/data/qmt_docs_state"
    return "data/qmt_docs_state"


DEFAULT_STATE = _default_state()


@dataclass(frozen=True)
class Heading:
    level: int
    text: str


class _HeadingParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[Heading] = []
        self._level = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("h1", "h2", "h3", "h4"):
            self._level = int(tag[1])
            self._buf = []

    def handle_endtag(self, tag):
        if tag in ("h1", "h2", "h3", "h4") and self._level:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            if text:
                self.items.append(Heading(self._level, text))
            self._level = 0

    def handle_data(self, data):
        if self._level:
            self._buf.append(data)


def fetch_page(page: str, timeout: float = 40.0) -> str:
    url = f"{BASE}/{PAGES[page]}{QUERY}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def parse_headings(html: str) -> list[Heading]:
    parser = _HeadingParser()
    parser.feed(html)
    return parser.items


def function_names(headings: list[Heading]) -> list[str]:
    """取函数名：标题形如 ``ContextInfo.get_market_data_ex - 获取行情数据``。

    VuePress 会把锚点渲染成 ``# `` 前缀，先剥掉再匹配。
    """
    names = []
    for item in headings:
        text = re.sub(r"^\s*#+\s*", "", item.text)
        match = re.match(r"(?:ContextInfo\.)?([A-Za-z_][\w\.]*)\s*[-—]", text)
        if match:
            names.append(match.group(1))
    return sorted(dict.fromkeys(names))


def snapshot(page: str, headings: list[Heading]) -> dict:
    return {
        "page": page,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "functions": function_names(headings),
        "headings": [f"{'#' * h.level} {h.text}" for h in headings],
    }


def load_previous(state_dir: str, page: str) -> dict | None:
    path = os.path.join(state_dir, f"{page}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save(state_dir: str, page: str, data: dict) -> str:
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, f"{page}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    return path


def diff(previous: dict | None, current: dict) -> dict:
    if not previous:
        return {"new": current["functions"], "removed": [], "first_run": True}
    before, after = set(previous["functions"]), set(current["functions"])
    return {
        "new": sorted(after - before),
        "removed": sorted(before - after),
        "first_run": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="迅投文档同步/变更检测")
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--pages", default=",".join(PAGES))
    parser.add_argument("--list", action="store_true", help="只打印当前函数清单")
    parser.add_argument("--out", default="", help="变更报告 JSON 输出路径")
    args = parser.parse_args()

    report = {"date": date.today().isoformat(), "pages": {}}
    changed = False
    for page in [p.strip() for p in args.pages.split(",") if p.strip()]:
        html = fetch_page(page)
        headings = parse_headings(html)
        current = snapshot(page, headings)
        if args.list:
            print(f"== {page} ({len(current['functions'])} functions)")
            print("\n".join(current["functions"]))
            continue
        previous = load_previous(args.state, page)
        delta = diff(previous, current)
        report["pages"][page] = {"count": len(current["functions"]), **delta}
        save(args.state, page, current)
        if delta["new"] or delta["removed"]:
            changed = True
            print(f"== {page}: +{len(delta['new'])} / -{len(delta['removed'])}")
            for name in delta["new"]:
                print(f"  + {name}")
            for name in delta["removed"]:
                print(f"  - {name}")
        else:
            print(f"== {page}: {len(current['functions'])} functions, no change")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
        print(f"saved {args.out}")
    if changed:
        print("文档有变更：跑 probe 复核受影响函数，再更新 reference/fields.md")


if __name__ == "__main__":
    main()
