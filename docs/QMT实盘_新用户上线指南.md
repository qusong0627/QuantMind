# QMT 实盘 · 新用户上线指南（3 步）

> 目标：新部署不需要手工找 Redis、配白名单、导包。平台侧一条脚本，Windows 侧一个开箱包。
> 适用：大 QMT（投研版/交易版）内置 Python + big-convert RPC；与平台在同一局域网。

## 架构（一张图）

```
Windows 交易机                         平台（Linux, Docker）
┌─────────────────────┐                ┌──────────────────────────────┐
│ 大 QMT 策略编辑器    │  Redis 6379    │ redis-lan-bridge (host 网络) │
│ BIGQMT_REDIS_DRYRUN │ ─────────────▶ │  宿主 LAN IP:6379/6380        │
│   ↕ 命名管道 RPC     │   db5 + IP白名单│      ↓ 127.0.0.1:6379         │
│ big-convert 服务端   │                │ quantmind-redis (db5)        │
└─────────────────────┘                │      ↑ trade 服务 / qmt_exec │
                                       └──────────────────────────────┘
```

- 平台 Redis **只绑 127.0.0.1**，Windows 必须经 `redis-lan-bridge` 转发（源 IP 白名单，空 = 全拒）。
- QMT 账号/持仓走伴生桥 8550 的 `/account/query?source=qmt`；下单走 Redis RPC（`QMT_EXEC_*`）。
- 平台 `broker:config:qmt_exec` 存账号/桥 Redis 配置；`broker:selected:CN=qmt_exec` 决定实盘执行券商。

## 前置

- 平台：Docker 可用，当前用户在 `docker` 组；已完成 `.env` 基础配置。
- Windows：大 QMT 已登录（实盘模式），内置 Python 组件已下载；与平台同一局域网。
- 心理准备：QMT 端**必须在策略编辑器里加载运行** `BIGQMT_REDIS_DRYRUN.py`，不要用 `python.exe` 直接跑。

## 第 1 步：平台侧一键配置

```bash
bash scripts/setup_qmt_bridge.sh \
  --account 88888888 \
  --type STOCK \
  --windows-ip 192.168.1.100
```

脚本会：
1. 自动探测宿主 LAN IP（也可 `--host-ip` 显式指定）；
2. 写 `.env`：`REDIS_LAN_BIND_IPS/PORTS/ALLOW`、`QMT_EXEC_REDIS_HOST=redis/6379/db5`、`QMT_EXEC_ACCOUNT_ID/TYPE`；
3. 启动 `redis-lan-bridge`（compose profile `qmt-bridge`）并校验 `宿主IP:6379` 已监听；
4. 从容器导出 `dist/qmt-bridge-kit.zip`（账号/Redis 已预填）。

> 只体检不写配置：`bash scripts/setup_qmt_bridge.sh --check`
> 先不开下单：默认 `rpc_allow_order_methods=False`；确认只读链路后再 `--allow-orders` 重导。

## 第 2 步：Windows QMT 交易机

1. 解压 `dist/qmt-bridge-kit.zip`，把**里面的文件**拷到 QMT 的 `python` 目录（`bin.x64\Lib` 不存在时先在 QMT 界面下载「Python 组件」）。
2. 核对 `bigqmt_signal_trader_local_config.py`（脚本已预填）：
   ```python
   BIGQMT_ACCOUNT_ID   = "88888888"          # 与平台页面 account_id 完全一致
   BIGQMT_ACCOUNT_TYPE = "STOCK"             # 信用账户必须 CREDIT，否则资产全 0
   BIGQMT_REDIS_CONFIG = {
       "host": "192.168.1.10",              # 平台宿主 LAN IP
       "port": 6379, "db": 5,                # 平台 Redis（经 LAN 转发桥）
       "password": "",
       "rpc_allow_order_methods": False,     # 先 False 验只读；确认风控后改 True
       "rpc_process_in_listener": True,
       "rpc_background_threads": True,
       ...
   }
   ```
3. 在 QMT **策略编辑器**里加载运行 `BIGQMT_REDIS_DRYRUN.py`；启动成功应看到：
   ```
   [bigqmt_shell] local account config loaded=True
   [bigqmt_rpc] started channel=bigqmt:rpc:req:88888888
   [bigqmt_signal_trader] init ok
   ```
   > 面板以 `finished` 结尾 = 没在策略里跑，服务端不会监听。

## 第 3 步：平台页面启用与验收

1. 「模拟交易设置 → 券商接入 → 大 QMT(执行端)」：填 `enabled=true`、资金账号、类型（与 Windows 一致）、
   `redis_host=redis`、`redis_port=6379`、`redis_db=5`，保存。
2. 页面「测试连接」调用 `get_asset/get_positions`（完整超时）；若 QMT 高负载下偶发慢，
   以账户同步实际落库为准，不要被 5s 合成 ping 的假阴性误导。
3. 验收：
   - 账户同步：平台「实盘 → 迅投 QMT」出现快照（总资产/现金/持仓，30s 内新鲜）；
   - 委托查询：`GET /api/v1/real-trading/broker-records?kind=orders&source=qmt_exec` 返回 `success:true`；
   - 自检：`bash scripts/setup_qmt_bridge.sh --check` 全绿。
4. 切执行券商：`PUT /api/v1/broker-config/selected/CN {"broker":"qmt_exec"}`（或页面「设为交易券商」）。

## 第 4 步：小额真单探针（必做）

- 把 Windows 配置的 `rpc_allow_order_methods` 改为 `True`，重新加载策略；
- 平台下一笔**小额**真单（如 100 股），确认：下单 → 成交回报 → 撤单/平仓 round-trip；
- 平仓类探针必须用 `--from-file` 精确数量，不要全量 `can_use` 平仓；
- 探针通过后再让策略正式走 QMT。

## 常见故障

| 现象 | 根因 | 处理 |
|---|---|---|
| Windows 报 `Error 10061 connecting to <宿主IP>:6379` | LAN 转发桥没跑 / 白名单没放行 | `docker compose --profile qmt-bridge up -d redis-lan-bridge`；`ss -ltn \| grep 6379`；检查 `REDIS_LAN_ALLOW` 含 Windows IP |
| `account snapshot is empty (positions worker off / QMT offline)` | QMT 策略没跑 / 刚重启 | QMT 策略编辑器重载 `BIGQMT_REDIS_DRYRUN.py` |
| 平台 `STRATEGY_UNHEALTHY: 交易查询通道卡死` | 看门狗判策略 account_ok=false（账号/类型错、QMT 未登录实盘） | 核对 `BIGQMT_ACCOUNT_ID/TYPE`；信用账户必须 CREDIT；QMT 需在实盘模式 |
| `/broker-config/qmt_exec/test` 5s TIMEOUT，但账户/委托能查 | 合成 ping 的超时钉死 5s，高负载下假阴性 | 以账户同步/`broker-records` 为准；已改为测试走 `get_asset`（完整超时） |
| RPC 超时 / 版本不匹配 | Windows kit 与平台 `xtquant-big-convert` 版本不一致 | 用平台容器重新导出 kit（同一版本，如 0.3.31），覆盖 Windows 侧文件后重载 |
| QMT 全推 `tap_state=disabled` | 备源行情未装配（行情主源 TDX，正常） | 不影响交易；需要时在 QMT 策略里开 Tap |

## 安全/合规

- 实盘仍受双开关约束：后端 `ENABLE_REAL_TRADING=true` + 前端构建 `VITE_ENABLE_REAL_TRADING=true`；
- `rpc_allow_order_methods` 默认 False，确认风控后再开；
- 程序化交易报告义务见根目录 `DISCLAIMER.md`，本工具不代为报告。
