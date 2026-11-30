"""Windows-side self-test for tdx_keybot: list TDX windows + dry-run F9/F11.

Run on the Windows desktop (double-click run_keybot_selftest.bat). It does NOT
press any key. Writes selftest_windows.txt next to this script.

The real TDX window observed 2026-11-30:
  class = TdxW_MainFrame_Class
  title = 通达信金融终端(量化模拟)V7.73 - [分析图表-盛剑科技]
So we filter by class (not just the word 通达信, which also matches Chrome) and
parse the stock name from the bracketed title.
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import tdx_keybot  # noqa: E402

OUT = HERE / "selftest_windows.txt"
TDX_CLASS = "TdxW_MainFrame_Class"
TDX_TITLE = "通达信金融终端"
STOCK_RE = re.compile(r"\[(?:分析图表|分时|K线|行情)[-－]?\s*([^\]]+)\]")


def parse_stock_name(title: str) -> str:
    m = tdx_keybot.STOCK_PAGE_RE.search(title or "")
    return m.group(1).strip() if m else ""


def main() -> int:
    lines: list[str] = []
    lines.append(f"platform={sys.platform}")
    lines.append(f"python={sys.version}")
    try:
        wins = tdx_keybot.list_windows("", TDX_CLASS)
        lines.append(f"tdx_class_windows={len(wins)}")
        for w in wins:
            lines.append(json.dumps(w, ensure_ascii=False))
        if not wins:
            lines.append("NO_TDX_WINDOW: 请先打开通达信；默认类名 TdxW_MainFrame_Class")
            stock = ""
        else:
            title = wins[0]["title"]
            stock = parse_stock_name(title)
            lines.append(f"title_before={title!r}")
            lines.append(f"parsed_stock_name={stock!r}")
            if not stock:
                lines.append("NO_STOCK_PAGE: 当前不是个股分时/K线页；尝试输入 600000+Enter 打开")
                try:
                    opened = tdx_keybot.open_stock(
                        "600000", window_substr=TDX_TITLE, window_class=TDX_CLASS,
                        audit_path=str(HERE / "tdx_keybot_audit.jsonl"))
                    lines.append("open_code_600000=" + json.dumps(opened, ensure_ascii=False))
                    stock = opened.get("page_stock", "")
                    title = opened.get("title", title)
                except Exception as exc:
                    lines.append(f"open_code_600000_ERROR={exc}")
            # 只激活窗口，不按 F9/F10；验证 Alt 解锁 + SetForegroundWindow 是否可用
            try:
                ok = tdx_keybot._foreground(wins[0]["hwnd"])
                lines.append(f"foreground_ok={ok}")
                lines.append(f"foreground_title={tdx_keybot._title(wins[0]['hwnd'])!r}")
            except Exception:
                lines.append("FOREGROUND_ERROR:\n" + traceback.format_exc())
    except Exception:
        lines.append("LIST_ERROR:\n" + traceback.format_exc())
        stock = ""

    if stock:
        try:
            rec = tdx_keybot.press_key(
                "F9", code="", name=stock,
                window_substr=TDX_TITLE, window_class=TDX_CLASS,
                dry_run=True, audit_path=str(HERE / "tdx_keybot_audit.jsonl"),
            )
            lines.append("dry_run_F9=" + json.dumps(rec, ensure_ascii=False))
        except Exception as exc:
            lines.append(f"dry_run_F9_ERROR={exc}")
    else:
        lines.append("dry_run_F9_SKIPPED=NO_STOCK_PAGE")

    try:
        rec = tdx_keybot.press_key(
            "F11", code="", name="",
            window_substr=TDX_TITLE, window_class=TDX_CLASS,
            dry_run=True, audit_path=str(HERE / "tdx_keybot_audit.jsonl"),
        )
        lines.append("dry_run_F11=" + json.dumps(rec, ensure_ascii=False))
    except Exception as exc:
        lines.append(f"dry_run_F11_ERROR={exc}")

    text = "\n".join(lines) + "\n"
    OUT.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
