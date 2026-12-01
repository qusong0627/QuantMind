#!/usr/bin/env python3
"""Parse the TDX keyword dictionary into a structured function inventory.

Source: QuietlyChan/tdx-indicator-formula  server/src/complete/keyword.ts
        (a VSCode extension's completion dictionary: label + Chinese detail +
         usage docs for every 通达信 formula function)

Output: a CSV and a markdown table grouped by category, with the 17 documented
future functions flagged so they can never be used by accident.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

SRC = Path("/tmp/tif/server/src/complete/keyword.ts")
OUT_CSV = Path("/data/l2_study/tdx_functions.csv")
OUT_MD = Path("/data/l2_study/tdx_functions.md")

# 官方函数列表.md 中标注「属于未来函数」的 17 个
FUTURE = {
    "DHIGH", "DOPEN", "DLOW", "DCLOSE", "DVOL",
    "BACKSET", "BARSNEXT", "REFX", "REFXV", "XMA",
    "PEAK", "PEAKBARS", "TROUGH", "TROUGHBARS", "ZIG", "ZIGA",
}

CATS = [
    ("行情", ("最高价", "最低价", "开盘价", "收盘价", "成交量", "成交额", "均价")),
    ("引用/周期", ("引用", "周期", "天数", "位置", "距离", "上次", "下一次")),
    ("统计", ("平均", "标准差", "方差", "偏差", "回归", "相关", "协方差", "求和", "求和")),
    ("逻辑", ("条件", "判断", "成立", "满足", "金叉", "有效")),
    ("形态/绘图", ("画", "线", "柱", "文字", "图标", "颜色", "填充")),
    ("财务", ("财务", "每股", "收益", "资产", "负债", "现金")),
    ("字符串", ("字符串", "文本")),
]


def classify(detail: str) -> str:
    for name, keys in CATS:
        if any(k in detail for k in keys):
            return name
    return "其它"


def main():
    text = SRC.read_text(encoding="utf-8", errors="ignore")
    pat = re.compile(
        r'\{\s*label:\s*"([^"]+)",\s*detail:\s*"([^"]*)",\s*'
        r'documentation:\s*`(.*?)`,\s*\}', re.S)
    rows = []
    for m in pat.finditer(text):
        label, detail, doc = m.group(1), m.group(2), m.group(3)
        usage = " ".join(doc.split())
        rows.append({
            "function": label,
            "detail": detail,
            "category": classify(detail),
            "future": "YES" if label.upper() in FUTURE else "",
            "doc": usage[:300],
        })
    print(f"[parsed] {len(rows)} functions, "
          f"{sum(1 for r in rows if r['future'])} future-function aliases")

    import pandas as pd
    df = pd.DataFrame(rows).sort_values(["category", "function"])
    df.to_csv(OUT_CSV, index=False)

    lines = ["# 通达信公式函数总表（自动整理）", "",
             f"- 来源：`QuietlyChan/tdx-indicator-formula` 的补全字典",
             f"- 共 **{len(df)}** 个函数条目（含别名）",
             f"- 其中 **{int((df.future=='YES').sum())}** 条被官方标注为未来函数",
             "", "## 未来函数黑名单（见到即判历史回测不可信）", "",
             "`" + "` `".join(sorted({r['function'] for r in rows if r['future']})) + "`",
             ""]
    for cat, _ in CATS + [("其它", ())]:
        sub = df[df.category == cat]
        if sub.empty:
            continue
        lines.append(f"## {cat}（{len(sub)}）")
        lines.append("")
        lines.append("| 函数 | 说明 | 未来函数 |")
        lines.append("|---|---|---|")
        for _, r in sub.iterrows():
            lines.append(f"| `{r['function']}` | {r['detail']} | "
                         f"{'⚠️' if r['future'] else ''} |")
        lines.append("")
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(f"[out] {OUT_CSV}  {OUT_MD}")

    print("\n[份额]")
    print(df.category.value_counts().to_string())


if __name__ == "__main__":
    main()
