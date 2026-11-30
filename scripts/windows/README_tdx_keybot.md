# 通达信 Windows 键盘模拟（核按钮）使用说明

> 脚本：`scripts/windows/tdx_keybot.py`（Windows-only，Python 3.10+，只用 `ctypes`，无第三方依赖）
> 目标：把通达信原生 **F9 涨停买 / F10 跌停卖 / F11 全撤 / F12 交易界面** 变成可受控调用的本地/局域网接口。
> 这是 **GUI 自动化**，不是券商 API；真单成败仍以券商回报为准。
>
> 2026-11-30 实测窗口：`class=TdxW_MainFrame_Class`，标题
> `通达信金融终端(量化模拟)V7.73 - [分析图表-盛剑科技]`。
> **标题显示的是股票名，不是 6 位代码**：F9/F10 用 `--name 盛剑科技`；默认按类名过滤，
> 避免误匹配 Chrome 里的“TDX Bridge · 通达信交易桥”。

## 1. 通达信先设置好

1. `Ctrl+D` →【系统设置】→【输入】→【核按钮】选 `F9涨停买 F10跌停卖 F11撤单 F12交易界面`；
2. **取消勾选**「按 F10 键优先切换到 F10 界面」；
3. 登录交易账户 → `F12` → 右上角【系统】→【交易系统设置】→【快捷交易】：
   - 委托确认 = **特快**（按键直接报单，无弹窗）；
   - 买入委托量 = 1/4 或更小（测试期不要全仓）；
   - 卖出委托量 = 按需（全仓核卖只在你确认后使用）。
4. 打开目标股票的**分时/K线页**，确认窗口标题含股票代码（例如 `600000 浦发银行 - 通达信金融终端`）。

## 2. 先只读，不按键

```bat
python scripts\windows\tdx_keybot.py --list --window-class TdxW_MainFrame_Class
```

会列出通达信主窗口的 `hwnd/class/title`（Chrome 里的“通达信交易桥”不会混进来）。

```bat
python scripts\windows\tdx_keybot.py --key F9 --name 盛剑科技 --dry-run
```

`--dry-run` 只打印将激活的窗口和将发送的键，不按键。检查：
- `title` 是否是目标股票页（`[分析图表-盛剑科技]`）；
- `hwnd` 是否唯一；
- `auction_window` 是否 true（F9/F10 默认只在 09:15–09:25 放行）。

> 通达信标题显示股票名，不是代码；用 `--name`。如果某版本标题含 6 位代码，也可以用 `--code`。

## 3. 真实按键（先模拟账户）

```bat
python scripts\windows\tdx_keybot.py --open-code 600000
python scripts\windows\tdx_keybot.py --key F12 --yes
python scripts\windows\tdx_keybot.py --key F11 --yes
python scripts\windows\tdx_keybot.py --key F9 --name 浦发银行 --yes
```

`--open-code 600000` 会在通达信主窗口输入 `600000` + Enter，导航到该股票页（只输代码，不买卖）；
导航后标题必须变成 `[分析图表-浦发银行]` / `[分时-浦发银行]` 才算成功。
`--open-code 600000 --key F9` 可把“导航 + 按键”合成一次调用；F9 仍受集合竞价/页面闸门限制。

**一键真实测试（只发 F12/F11，不发 F9/F10）**：双击 `run_keybot_real_f12_f11.bat`。
它会先发 F12 打开交易界面，暂停确认后发 F11 全撤；结果写 `realtest_windows.txt`，
审计写 `tdx_keybot_audit.jsonl`。确认是量化模拟账户、且没有待撤委托再跑。

安全闸门：
- F9/F10 必须给 `--code` 或 `--name`，且激活后窗口标题必须仍含该代码/名称，否则拒绝；
- **F9/F10 只允许在个股分时/K线页**：标题必须匹配 `[分析图表-股票名]`、`[分时-股票名]`、`[K线-股票名]`、
  `[行情-股票名]`；`[版面-全景图]`、自选/报价页会被拒绝；
- F9/F10 默认只在工作日 09:15–09:25 允许；盘中按涨跌停价会撞 2% 价格笼子，需显式
  `--allow-outside-auction`（不建议）；
- 必须 `SetForegroundWindow` 成功，否则拒绝；
- 每次按键写 `tdx_keybot_audit.jsonl`（时间/键/代码/标题/hwnd/结果）。

**第一次真实测试请用模拟账户 + 1/4 仓位，不要用实盘全仓。**

## 4. 局域网服务（给 Linux 侧调用）

```bat
set TDX_KEYBOT_TOKEN=换成一个长随机串
python scripts\windows\tdx_keybot.py --serve --host 0.0.0.0 --port 8560
```

```bash
curl -s http://<win-ip>:8560/health
curl -s -X POST http://<win-ip>:8560/press \
  -H "Authorization: Bearer $TDX_KEYBOT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"key":"F9","code":"600000","dry_run":true}'
```

- 默认只绑 `127.0.0.1`；要跨机必须 `--host 0.0.0.0`，并用 Windows 防火墙限制来源 IP。
- 服务端 `/press` 的 `yes` 默认 true（token 即确认）；建议调用方先 `dry_run=true` 验证窗口，
  再发真实按键。
- 服务只做“按键已送入前台窗口”，不查委托、不确认成交；成交回报走 QMT/券商。
- **自动化时先解析股票名**：Linux 侧先用桥 `get_stock_info`/`get_more_info` 拿 `Name`，再
  `/press {"key":"F9","name":"盛剑科技"}`；只传 `code` 在“标题只有名称”的通达信版本上会拒绝。

## 5. 什么时候不该用 F9/F10

| 场景 | 做法 |
|---|---|
| 09:15–09:20 集合竞价抢筹 | F9 涨停买可用（可撤单） |
| 09:20–09:25 集合竞价 | F9 可用，但**不可撤单**，确认后再按 |
| 09:30–14:57 连续竞价 | **不要用 F9/F10**；用右键买一/卖一「闪电下单」，规避 2% 价格笼子 |
| 14:57–15:00 收盘竞价 | 按交易所规则，谨慎 |
| 要撤所有未成交 | F11，任何时候可用 |
| 只想打开交易界面 | F12，不报单 |

## 6. 已知限制

- 需要 Windows **交互式桌面已登录且未锁屏**；RDP 断开/锁屏时 `keybd_event` 可能无效。
- 通达信不同券商版本的窗口标题/类名不同；先用 `--list` 确认，必要时改 `--window-substr`。
- 如果目标股票页标题不含代码，用 `--name` 匹配，或先手工切到该页。
- 脚本不判断“当前页是不是分时/K线页”；如果停在 F10 资料页/对话框，按键可能被别的控件吃掉。
  第一次运行务必 `--dry-run` + 人工看一眼。
- 这是 GUI 自动化，可能不符合券商/交易所对程序化交易的要求；程序化交易报告义务见平台
  `programmatic_trading_disclosure.py`。实盘前请自行确认合规边界。
