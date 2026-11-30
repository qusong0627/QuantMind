#!/usr/bin/env python3
"""通达信 Windows 物理键盘模拟（核按钮 F9/F10/F11/F12）——受控、可审计。

设计原则：
- 只用 Windows 物理输入（keybd_event），不用 SendMessage；后者对 Qt/Win32 子控件常静默无效。
- F9/F10 必须能确认目标股票：窗口标题必须含 --code（6 位）或 --name；否则拒绝。
- F9/F10 默认只在 09:15–09:25（集合竞价）允许；盘中按涨跌停价报单会撞价格笼子，需显式
  --allow-outside-auction 才放行。
- 真实按键必须带 --yes；默认 dry-run 只打印目标窗口和将发送的键。
- 每次按键写 JSONL 审计（时间/键/代码/窗口标题/hwnd/结果），绝不打印 token。

用法：
  python tdx_keybot.py --list --filter 通达信
  python tdx_keybot.py --key F9 --code 600000 --dry-run
  python tdx_keybot.py --key F9 --code 600000 --yes
  python tdx_keybot.py --key F11 --yes
  python tdx_keybot.py --serve --host 127.0.0.1 --port 8560 --token YOUR_TOKEN

服务接口：
  GET  /health
  POST /press   {"key":"F9","code":"600000","name":"浦发银行","dry_run":false}
  Header: Authorization: Bearer <token>

注意：这是 GUI 自动化，不是券商 API。下单前请确认：
- 通达信已登录交易账户、已设「特快」免确认、仓位策略为小仓（测试期不要全仓）；
- 当前页面是该股票的分时/K线页；
- 集合竞价 09:15–09:25 内；09:20–09:25 不可撤单；
- 真单成败仍以券商回报为准，本脚本只保证“按键已送入前台窗口”。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if sys.platform != "win32":
    # 允许在 Linux/macOS 上 --help 和纯参数校验；真实按键必须 Windows。
    user32 = None
    WNDENUMPROC = None
else:
    from ctypes import wintypes

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
    # 64 位 Windows 必须显式声明 HWND/LPARAM 宽度，否则 ctypes 默认按 32 位 int
    # 截断窗口句柄，SetForegroundWindow/keybd_event 会静默失败。
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None
    user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    user32.MapVirtualKeyW.restype = wintypes.UINT
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.DWORD, ctypes.c_size_t]
    user32.mouse_event.restype = None
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = wintypes.LPARAM
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SetWindowTextW.restype = wintypes.BOOL

VK = {"F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B}
ALLOWED = set(VK)
AUCTION_START = 9 * 60 + 15
AUCTION_END = 9 * 60 + 25
SW_RESTORE = 9
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_SHOWWINDOW = 0x0040
# 通达信个股页标题形如：
#   通达信金融终端(量化模拟)V7.73 - [分析图表-盛剑科技]
#   通达信金融终端V7.73 - [分时-浦发银行]
#   通达信金融终端V7.73 - [K线-浦发银行]
# 版面/全景图/自选/报价页不能被 F9/F10 接受。
STOCK_PAGE_RE = re.compile(r"\[(?:分析图表|分时|K线|行情|走势)[-－]\s*([^\]]+)\]")


class KeybotError(RuntimeError):
    pass


def _require_windows() -> None:
    if sys.platform != "win32":
        raise KeybotError("真实按键/窗口枚举只支持 Windows；Linux 上只能用 --help")


def _title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def list_windows(filter_text: str = "", window_class: str = "") -> list[dict]:
    _require_windows()
    out: list[dict] = []
    needle = str(filter_text or "").lower()
    want_class = str(window_class or "")

    @WNDENUMPROC
    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = _title(hwnd)
        if not title:
            return True
        cls = _class(hwnd)
        if want_class and cls != want_class:
            return True
        if needle and needle not in title.lower():
            return True
        out.append({"hwnd": int(hwnd), "title": title, "class": cls,
                    "foreground": int(user32.GetForegroundWindow()) == int(hwnd)})
        return True

    user32.EnumWindows(cb, 0)
    return out


def _find_window(window_substr: str, code: str = "", name: str = "",
                 window_class: str = "") -> dict:
    matches = list_windows(window_substr, window_class)
    if code:
        matches = [w for w in matches if code in w["title"]]
    if name:
        matches = [w for w in matches if name in w["title"]]
    if not matches:
        raise KeybotError(
            f"找不到窗口：substr={window_substr!r} class={window_class!r} "
            f"code={code!r} name={name!r}；先用 --list 查看窗口标题/类名")
    if len(matches) > 1:
        # 同一标题多个窗口时选前台/第一个，但要求标题仍含代码/名称
        matches.sort(key=lambda w: (not w["foreground"], w["hwnd"]))
    return matches[0]


def _foreground(hwnd: int) -> bool:
    # Alt 解锁前台保护，再置顶 + SetForegroundWindow；这是 QMT launcher 实测过的路径。
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    time.sleep(0.15)
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.45)
    return int(user32.GetForegroundWindow()) == int(hwnd)


def _key(vk: int) -> None:
    # 函数键/回车必须带扫描码：keybd_event(vk, 0, ...) 在部分 Win32/Qt 程序里
    # 只产生 WM_KEYDOWN 的 VK、没有正确 scan，通达信会当没按。
    scan = int(user32.MapVirtualKeyW(int(vk), 0))
    user32.keybd_event(vk, scan, 0, 0)
    time.sleep(0.03)
    user32.keybd_event(vk, scan, 2, 0)
    time.sleep(0.06)


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _click_chart(hwnd: int) -> None:
    """点击窗口内 40%/45% 位置，确保分时/K线子控件拿到键盘焦点。"""
    rect = _RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w = max(1, rect.right - rect.left)
    h = max(1, rect.bottom - rect.top)
    x = rect.left + int(w * 0.40)
    y = rect.top + int(h * 0.45)
    user32.SetCursorPos(x, y)
    time.sleep(0.10)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    time.sleep(0.05)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    time.sleep(0.30)


def _set_dialog_quantity(title: str, volume: int) -> bool:
    """把闪电买入/卖出弹窗里最宽的 Edit（数量框）设为 volume。"""
    dlg = user32.FindWindowW("#32770", title)
    if not dlg or volume <= 0:
        return False
    edits: list[tuple[int, int]] = []

    @WNDENUMPROC
    def cb(hwnd, _lparam):
        if _class(hwnd) == "Edit":
            rect = _RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            edits.append((rect.right - rect.left, int(hwnd)))
        return True

    user32.EnumChildWindows(dlg, cb, 0)
    if not edits:
        return False
    # 数量框比价格框/可用数量框宽；取最宽的 Edit
    _, target = max(edits, key=lambda x: x[0])
    user32.SetWindowTextW(target, str(int(volume)))
    return True


def _click_dialog_button(title: str, button_text: str) -> bool:
    """在 #32770 弹窗（闪电买入/闪电卖出）里找文字按钮并真实鼠标点击。"""
    dlg = user32.FindWindowW("#32770", title)
    if not dlg:
        return False
    found: list[int] = []

    @WNDENUMPROC
    def cb(hwnd, _lparam):
        norm = _title(hwnd).replace(" ", "").replace("　", "")
        if _class(hwnd) == "Button" and norm == button_text:
            found.append(int(hwnd))
        return True

    user32.EnumChildWindows(dlg, cb, 0)
    if not found:
        return False
    user32.SetForegroundWindow(dlg)
    time.sleep(0.2)
    rect = _RECT()
    user32.GetWindowRect(found[0], ctypes.byref(rect))
    # 卖出按钮右侧被“取消”覆盖，点中心会命中取消；点左侧 1/4 区域才命中“卖出”
    x = rect.left + max(1, (rect.right - rect.left) // 4)
    y = (rect.top + rect.bottom) // 2
    user32.SetCursorPos(x, y)
    time.sleep(0.10)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    time.sleep(0.05)
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    time.sleep(0.30)
    return True


def open_stock(code: str, *, window_substr: str = "通达信金融终端",
               window_class: str = "TdxW_MainFrame_Class",
               audit_path: str = "tdx_keybot_audit.jsonl") -> dict:
    """在通达信主窗口输入 6 位代码 + Enter，导航到该股票分时/分析图页。

    只接受 6 位数字；不发送任何买卖键。激活后标题必须变成 [分析图表-股票名]/
    [分时-股票名] 才算成功，否则报错。
    """
    _require_windows()
    digits = re.sub(r"\D", "", str(code or ""))
    if len(digits) != 6:
        raise KeybotError(f"--open-code 必须是 6 位数字，收到 {code!r}")
    target = _find_window(window_substr, window_class=window_class)
    if not _foreground(target["hwnd"]):
        raise KeybotError("SetForegroundWindow 失败，拒绝输入代码")
    for ch in digits:
        _key(ord(ch))
    _key(0x0D)  # Enter
    time.sleep(0.8)
    title = _title(target["hwnd"])
    m = STOCK_PAGE_RE.search(title)
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "action": "open_code", "code": digits, "hwnd": target["hwnd"],
        "title": title, "page_stock": m.group(1).strip() if m else "",
        "result": "ok" if m else "not_stock_page",
    }
    _audit(audit_path, rec)
    if not m:
        raise KeybotError(f"输入 {digits} 后仍不是股票页：{title!r}；请手工打开目标股票分时/K线页")
    return rec


def _auction_window_now() -> bool:
    now = datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return AUCTION_START <= hm < AUCTION_END


def press_key(key: str, code: str = "", name: str = "", *, window_substr: str = "通达信金融终端",
              window_class: str = "TdxW_MainFrame_Class",
              dry_run: bool = True, yes: bool = False, allow_outside_auction: bool = False,
              click_chart: bool = False, confirm_enter: bool = False,
              confirm_click: bool = False, volume: int = 0,
              audit_path: str = "tdx_keybot_audit.jsonl") -> dict:
    _require_windows()
    key = str(key or "").upper()
    if key not in ALLOWED:
        raise KeybotError(f"只允许 {sorted(ALLOWED)}，收到 {key!r}")
    if key in ("F9", "F10") and not (code or name):
        raise KeybotError("F9/F10 必须给 --code 或 --name，防止买错股票")
    if key in ("F9", "F10") and not dry_run and not allow_outside_auction and not _auction_window_now():
        raise KeybotError(
            "F9/F10 默认只在 09:15–09:25 集合竞价允许；盘中按涨跌停价会撞价格笼子。"
            "如确认要测试，加 --allow-outside-auction")

    target = _find_window(window_substr, code=code, name=name, window_class=window_class)
    page = STOCK_PAGE_RE.search(target["title"])
    if key in ("F9", "F10") and not page:
        raise KeybotError(
            f"F9/F10 只允许在个股分时/K线页；当前标题 {target['title']!r} 不是股票页。"
            "请先打开目标股票的分时/K线页（标题应含 [分析图表-股票名] / [分时-股票名]）")
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "key": key, "code": code, "name": name, "dry_run": bool(dry_run),
        "hwnd": target["hwnd"], "title": target["title"], "class": target["class"],
        "window_class_filter": window_class,
        "page_stock": page.group(1).strip() if page else "",
        "click_chart": bool(click_chart),
        "confirm_enter": bool(confirm_enter),
        "confirm_click": bool(confirm_click),
        "volume": int(volume or 0),
        "auction_window": _auction_window_now(), "result": "planned",
    }
    if dry_run:
        rec["result"] = "dry_run"
        _audit(audit_path, rec)
        return rec
    if not yes:
        raise KeybotError("真实按键必须加 --yes（或服务端 dry_run=false 且 token 正确）")

    if not _foreground(target["hwnd"]):
        rec["result"] = "abort_foreground"
        _audit(audit_path, rec)
        raise KeybotError("SetForegroundWindow 失败（可能被其他窗口占用），已拒绝按键")
    # 置顶/激活后重新读标题，确保没有跳到别的页面/对话框
    title_now = _title(target["hwnd"])
    if key in ("F9", "F10") and not STOCK_PAGE_RE.search(title_now):
        rec["result"] = "abort_not_stock_page"
        rec["title_after"] = title_now
        _audit(audit_path, rec)
        raise KeybotError(f"激活后不再是股票分时/K线页：{title_now!r}")
    if code and code not in title_now:
        rec["result"] = "abort_title_changed"
        rec["title_after"] = title_now
        _audit(audit_path, rec)
        raise KeybotError(f"激活后窗口标题不再含代码 {code}：{title_now!r}")
    if name and name not in title_now:
        rec["result"] = "abort_title_changed"
        rec["title_after"] = title_now
        _audit(audit_path, rec)
        raise KeybotError(f"激活后窗口标题不再含名称 {name}：{title_now!r}")

    if click_chart and key in ("F9", "F10"):
        _click_chart(target["hwnd"])
        rec["clicked_chart"] = True
    vk = VK[key]
    _key(vk)
    if confirm_click and key in ("F9", "F10"):
        # 闪电买入/卖出是 #32770 弹窗：F9/F10 只开窗，点“买入/卖出”按钮才提交
        time.sleep(0.8)
        title = {"F9": "闪电买入", "F10": "闪电卖出"}[key]
        btn = {"F9": "买入", "F10": "卖出"}[key]
        if volume and volume > 0:
            rec["volume_set"] = _set_dialog_quantity(title, volume)
        ok = _click_dialog_button(title, btn)
        rec["dialog_click"] = {"title": title, "button": btn, "ok": ok}
        if not ok:
            _key(0x0D)
            rec["enter_fallback"] = True
    elif confirm_enter and key in ("F9", "F10", "F11"):
        # 闪电买入/卖出、撤单确认框：F9/F10/F11 只开弹窗，回车是默认「买入/卖出/确定」
        time.sleep(0.8)
        if volume and volume > 0 and key in ("F9", "F10"):
            title = {"F9": "闪电买入", "F10": "闪电卖出"}[key]
            rec["volume_set"] = _set_dialog_quantity(title, volume)
        _key(0x0D)
        rec["enter_sent"] = True
    time.sleep(0.1)
    rec["result"] = "sent"
    rec["title_after"] = title_now
    _audit(audit_path, rec)
    return rec


def _audit(path: str, rec: dict) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------- HTTP service ----------------

class _Handler(BaseHTTPRequestHandler):
    server_version = "TDXKeybot/1.0"

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = getattr(self.server, "token", "")
        auth = self.headers.get("Authorization", "")
        return bool(token) and auth == f"Bearer {token}"

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/health":
            try:
                wins = list_windows(getattr(self.server, "window_substr", "通达信金融终端"),
                                    getattr(self.server, "window_class", "TdxW_MainFrame_Class"))
                self._json(200, {"status": "ok", "time": datetime.now().isoformat(timespec="seconds"),
                                 "auction_window": _auction_window_now(),
                                 "windows": wins[:10], "count": len(wins)})
            except Exception as exc:
                self._json(500, {"status": "error", "error": str(exc)})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/press":
            self._json(404, {"error": "not found"})
            return
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(payload, dict):
                raise KeybotError("body must be a JSON object")
            rec = press_key(
                payload.get("key", ""),
                code=str(payload.get("code") or ""),
                name=str(payload.get("name") or ""),
                window_substr=getattr(self.server, "window_substr", "通达信金融终端"),
                window_class=getattr(self.server, "window_class", "TdxW_MainFrame_Class"),
                dry_run=bool(payload.get("dry_run", False)),
                yes=bool(payload.get("yes", True)),  # service auth is the confirmation
                allow_outside_auction=bool(payload.get("allow_outside_auction", False)),
                audit_path=getattr(self.server, "audit_path", "tdx_keybot_audit.jsonl"),
            )
            self._json(200, {"status": "ok", **rec})
        except Exception as exc:
            self._json(400, {"status": "error", "error": str(exc)})

    def log_message(self, _fmt, *_args):
        return


def serve(host: str, port: int, token: str, window_substr: str, window_class: str,
          audit_path: str) -> None:
    _require_windows()
    if not token:
        raise SystemExit("--serve 必须给 --token 或 TDX_KEYBOT_TOKEN")
    srv = ThreadingHTTPServer((host, port), _Handler)
    srv.token = token
    srv.window_substr = window_substr
    srv.window_class = window_class
    srv.audit_path = audit_path
    print(f"tdx_keybot listening on http://{host}:{port}  "
          f"window_substr={window_substr!r} window_class={window_class!r}")
    srv.serve_forever()


def main() -> None:
    p = argparse.ArgumentParser(description="通达信 Windows 物理键盘模拟（F9/F10/F11/F12）")
    p.add_argument("--list", action="store_true", help="列出可见窗口")
    p.add_argument("--filter", default="", help="--list 的标题过滤")
    p.add_argument("--key", choices=sorted(ALLOWED), help="要发送的键")
    p.add_argument("--open-code", default="", help="先输入 6 位代码+Enter 导航到该股票页，再可选按键")
    p.add_argument("--code", default="", help="目标股票 6 位代码（F9/F10 必填其一）")
    p.add_argument("--name", default="", help="目标股票名称（标题匹配用）")
    p.add_argument("--window-substr", default="通达信金融终端", help="窗口标题必须包含的子串")
    p.add_argument("--window-class", default="TdxW_MainFrame_Class",
                   help="窗口类名（默认 TdxW_MainFrame_Class，避开 Chrome 里的“通达信”字样）")
    p.add_argument("--dry-run", action="store_true", help="只打印目标窗口，不按键")
    p.add_argument("--yes", action="store_true", help="确认真实按键")
    p.add_argument("--allow-outside-auction", action="store_true",
                   help="允许 F9/F10 在 09:15–09:25 之外发送（会撞价格笼子，谨慎）")
    p.add_argument("--click-chart", action="store_true",
                   help="发 F9/F10 前先点一下图表区，确保分时/K线子控件有焦点")
    p.add_argument("--confirm-enter", action="store_true",
                   help="F9/F10/F11 打开闪电买入/卖出/撤单弹窗后，再发一次回车确认")
    p.add_argument("--confirm-click", action="store_true",
                   help="F9/F10 打开闪电买入/卖出弹窗后，枚举子控件并点击“买入/卖出”按钮")
    p.add_argument("--volume", type=int, default=0,
                   help="下单股数（如 200）；F9/F10 确认前把弹窗数量框显式设为该值")
    p.add_argument("--audit", default="tdx_keybot_audit.jsonl", help="审计 JSONL 路径")
    p.add_argument("--serve", action="store_true", help="启动 HTTP 服务")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8560)
    p.add_argument("--token", default=os.getenv("TDX_KEYBOT_TOKEN", ""))
    args = p.parse_args()

    if sys.platform != "win32" and not args.list and not args.key and not args.serve:
        print("Windows-only script; --help works everywhere.", file=sys.stderr)
        return
    try:
        if args.list:
            for w in list_windows(args.filter, args.window_class):
                mark = "*" if w["foreground"] else " "
                print(f'{mark} hwnd={w["hwnd"]:>10} class={w["class"]:<24} {w["title"]}')
            return
        if args.serve:
            serve(args.host, args.port, args.token, args.window_substr,
                  args.window_class, args.audit)
            return
        if args.open_code:
            opened = open_stock(args.open_code, window_substr=args.window_substr,
                                window_class=args.window_class, audit_path=args.audit)
            print(json.dumps(opened, ensure_ascii=False, indent=2))
            if not args.key:
                return
            if not args.name:
                args.name = opened["page_stock"]
            # 通达信标题只有股票名，没有 6 位代码；避免 press_key 再按 code 校验失败
            args.code = ""
        if not args.key:
            p.error("需要 --key，或 --list / --serve / --open-code")
        rec = press_key(args.key, args.code, args.name, window_substr=args.window_substr,
                        window_class=args.window_class,
                        dry_run=args.dry_run or not args.yes, yes=args.yes,
                        allow_outside_auction=args.allow_outside_auction,
                        click_chart=args.click_chart,
                        confirm_enter=args.confirm_enter,
                        confirm_click=args.confirm_click,
                        volume=args.volume,
                        audit_path=args.audit)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
    except KeybotError as exc:
        print(f"[拒绝] {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
