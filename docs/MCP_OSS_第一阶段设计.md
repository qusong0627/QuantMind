# QuantMind OSS MCP 第一阶段设计

> 范围：模型训练、推理、因子挖掘、策略回测 4 条链路。
> 目标：让用户自带 Agent（Claude Desktop / Cursor / WorkBuddy 等）通过远程 MCP 调用 OSS 版自有算力，而不是把企业版 85 个工具整体搬过来。
> 状态：设计稿 + 首批实现。已完成动态地址、MCP 服务骨架、20 个核心工具与前端配置页；尚未做真实上游联调。
>
> 已落地（2026-12-03）：
> - `GET /api/v1/system/mcp-endpoint` 动态地址推导（4.4 节）
> - `POST /api/v1/open/auth/introspect` 与 `quant.read` / `task.run` scope
> - `backend/services/mcp/` 骨架、任务适配、20 个工具、`/health`
> - `main_oss.py` 第 5 服务、compose 8010 端口与 MCP 环境变量
> - 用户中心「MCP 配置」页签与 `McpSettings.tsx`
>
> 行为收敛（2026-12-04，代码为准）：
> - **幂等只对「上游确定未受理」的错误释放收据**：`INVALID_ARGUMENT` / `CONCURRENCY_LIMITED` /
>   `PRECONDITION_FAILED` / `RATE_LIMITED` / scope 类错误才 `drop`；超时、上游不可用、内部错误
>   一律保留收据，重试返回 `CONFLICT` 并提示先 `qm_task_list` 核对，避免同一作业被提交两次（8.4 节）。
> - **取消语义改为「受理即 true」**：`cancelled=true` 只代表上游受理了取消请求，是否停止看 `status`
>   轮询；已终态 / 不存在 / 不可取消的任务返回 `cancelled=false` 与真实状态，不再伪造 `running`（8.3 节）。
> - **任务归属前置于上游**：`qm_task_status` / `qm_task_cancel` 先查登记表 owner，跨用户直接
>   `TASK_NOT_FOUND`；登记表缺失（重启/过期）仍放行，由上游按身份过滤兜底。
> - **并发额度不再被未轮询任务占死**：`pending` 超过 `MCP_PENDING_STALE_S`（默认 1800s）不再计数。
> - **`qm_factor_job_submit(kind=materialize)` 不再 422**：materialize 请求体已剔除上游
>   `extra="forbid"` 不接受的 `kind` / `data_source`。
> - **`qm_run_inference` 默认可用**：lookback 缺 `anchor_date` 时取今天（Asia/Shanghai），
>   `range` 缺日期区间前置于 MCP 拦截。
> - **参数不再被静默忽略**：`equity_curve_points` 真正采样资金/回撤曲线并置 `meta.truncated`；
>   `symbol` 统一经 `StockCodeUtil` 归一；布尔参数兼容 `"false"` 等字符串；训练 `market` 同步进
>   `context.market`。
> - **`MCP_PUBLIC_PORT` 留空即跟随 `MCP_PORT`**，避免只改端口后页面仍显示 8010。


---

## 1. 结论先行

1. **不复制企业版 `backend/services/mcp` 全量代码**。企业版依赖 OAuth 2.1、门户任务卡/Nexus、8 个企业 scope、85 个工具和网关换票体系；OSS 只需要其中的“注册表 + 统一信封 + 上游扇出 + 任务适配 + 治理”模式。
2. **MCP 作为 OSS 单容器内的第 5 个服务进程**，端口 `8010`，由 `backend/main_oss.py` 统一拉起和看护；不新增容器、不新增镜像层。
3. **鉴权复用现有 `api_keys` + AK/SK**，新增两个 MCP scope：`quant.read`、`task.run`。不引入 OAuth。
4. **上游调用走“内部服务身份头”**：MCP 用 `X-Internal-Call` + `X-User-Id` + `X-Tenant-Id` 直连 API(8000) / Engine(8001)。OSS 两个服务都已信任这套头，避免改造现有 JWT 体系。
5. **任务 ID 直接编码类型和上游 ID**：`task_{abbr}_{upstream_id}`，不依赖 Redis 也能查状态/取消；Redis 只做列表索引和幂等收据。这比企业版的 ULID + 登记表简单得多，适合 OSS。
6. **第一阶段只做轮询，不做 SSE / OAuth / 门户任务卡 / 计费**；这些放 P2。

---

## 2. OSS 现状与可复用点

| 能力 | OSS 现状 | 结论 |
|---|---|---|
| 服务编排 | `backend/main_oss.py` 用 `mp.Process` 拉起 api/engine/trade/stream，带健康看护 | 增加 `mcp` 模式即可 |
| API Key | `api_keys` 表、`/api/v1/api-keys` CRUD、`/api/v1/open/auth/token` AK/SK 换票 | 复用，扩展 scope |
| 身份传播 | API `get_current_user` 与 Engine `auth_middleware` 都信任 `X-Internal-Call` + `X-User-Id` | MCP 直接走内部头 |
| 模型训练 | `POST /api/v1/models/run-training`、`GET /training-runs/{id}`、`POST /training-runs/{id}/cancel`，状态落 `admin_training_jobs` | 直接包 |
| 推理 | `POST /api/v1/models/inference/batch`(202)、`GET /inference/batch/{id}`、`POST /inference/run`(同步)、`GET /inference/latest`、`GET /inference/runs` | 直接包 |
| 因子挖掘 | `POST /api/v1/alpha-agent/evolve`、`GET /tasks/{id}`、`POST /tasks/{id}/cancel`；另有 `alpha_factor_jobs` durable 作业 | 直接包 |
| 回测 | `POST /api/v1/qlib/backtest?async_mode=true`、`GET /qlib/backtest/{id}/status`、`GET /qlib/results/{id}`、`GET /qlib/history/me`、`POST /qlib/task/{id}/stop` | 直接包 |
| MCP | 无 | 新建 |

### 2.1 必须注意的 OSS 差异

- `QlibBacktestRequest.user_id` 默认值是 `"default"`，且有 `field_validator` 拒绝占位值。**MCP 提交回测时必须显式回填认证身份** `user_id` / `tenant_id`，否则 422。
- `alpha-agent/evolve` 的 `loop_n` 默认 5、最大 20，且每轮消耗 LLM token。MCP 必须把默认值降到 1、上限压到 3~5，并在工具描述里要求用户确认费用。
- `api_keys.permissions` 为空时 `resolve_effective_scopes` 会返回全部 OpenAPI scope。新增 MCP scope 后要明确：空权限是否自动获得 MCP 权限（建议前端创建 MCP Key 时显式写入 `quant.read` + `task.run`）。
- `/api/v1/api-keys/init` 创建的是 `trade.read/trade.write` 的 QMT 默认 Key，**不能直接给 MCP 用**。MCP 配置页应走 `POST /api/v1/api-keys` 显式建 Key。
- 引擎 `auth_middleware` 对 `/api/v1/qlib/`、`/api/v1/alpha-agent/` 等前缀要求 `user_id` 非空；内部头必须同时带 `X-Internal-Call`、`X-User-Id`、`X-Tenant-Id`。

---

## 3. 总体架构

```
┌──────────────────────────────┐
│ Claude Desktop / Cursor / …  │
│  X-Access-Key / X-Secret-Key │
└──────────────┬───────────────┘
               │ Streamable HTTP / JSON-RPC 2.0
               ▼
┌──────────────────────────────┐        ┌─────────────────────────────┐
│ MCP Service  :8010           │        │ 现有 API Key 体系            │
│ - registry / tools           │───────▶│ POST /api/v1/open/auth/...   │
│ - auth / scope               │        │ 校验 AK/SK → user/tenant/scope│
│ - task adapter               │        └─────────────────────────────┘
│ - envelope / errors          │
└──────┬───────────────┬───────┘
       │ 内部头         │ 内部头
       ▼               ▼
┌──────────────┐  ┌──────────────┐
│ API  :8000   │  │ Engine :8001 │
│ 训练 / 推理   │  │ 因子 / 回测   │
│ 模型库 / Key  │  │ qlib / alpha │
└──────────────┘  └──────────────┘
       │               │
       └───────┬───────┘
               ▼
        PostgreSQL / Redis / Celery
```

设计原则：

1. **MCP 是协议适配层，不是第二个业务后端**。业务真源仍在 API / Engine。
2. **客户端不传身份头 / 上游 URL**。所有身份由服务端认证结果决定。
3. **所有工具返回统一信封** `{ok, data, meta}`，`meta` 带 `degraded`、`missing_sources`、`poll_after_ms`。
4. **长任务一律异步**，提交即返回 `task_id`，用 `qm_task_status` 轮询。

---

## 4. 服务形态与部署

### 4.1 作为第 5 个进程

修改 `backend/main_oss.py`：

- `get_service_ports()` 增加 `"mcp": int(os.getenv("MCP_PORT", "8010"))`。
- `get_workers_config()` 增加 `"mcp": 1`（必须单 worker，任务/限频状态在进程内 + Redis）。
- 新增 `run_mcp_service(port)` → `uvicorn.run("backend.services.mcp.main:app", ...)`。
- `run_all_services()` 的 `services` 列表增加：
  ```python
  if os.getenv("MCP_ENABLED", "true").lower() != "false":
      services.append(("mcp", run_mcp_service, (ports["mcp"],)))
  ```
- `run_single_service()` 支持 `SERVICE_MODE=mcp`。
- 健康检查统一走 `GET /health`，MCP 必须实现该路径（现有看护逻辑用 `/health`，不是 `/healthz`）。

### 4.2 Compose / 环境变量

`docker-compose.yml` 的 `quantmind` 服务：

```yaml
ports:
  - "${MCP_PORT:-8010}:${MCP_PORT:-8010}"   # MCP（默认 0.0.0.0；只想本机用时改成 "127.0.0.1:${MCP_PORT:-8010}:${MCP_PORT:-8010}"）
environment:
  - MCP_ENABLED=${MCP_ENABLED:-true}
  - MCP_PORT=${MCP_PORT:-8010}
  # 可选：固定公网地址/域名；不填则按请求 Host 动态推导
  - MCP_PUBLIC_BASE_URL=${MCP_PUBLIC_BASE_URL:-}
  - MCP_PUBLIC_PORT=${MCP_PUBLIC_PORT:-}      # 留空跟随 MCP_PORT
  - MCP_PUBLIC_MODE=${MCP_PUBLIC_MODE:-auto}   # auto | port | path
  - MCP_API_BASE_URL=http://127.0.0.1:8000
  - MCP_ENGINE_BASE_URL=http://127.0.0.1:8001
  - MCP_READ_TIMEOUT_MS=${MCP_READ_TIMEOUT_MS:-15000}
  - MCP_HEAVY_TIMEOUT_MS=${MCP_HEAVY_TIMEOUT_MS:-30000}
  - MCP_REPORT_TIMEOUT_MS=${MCP_REPORT_TIMEOUT_MS:-60000}
  - MCP_SUBMIT_TIMEOUT_MS=${MCP_SUBMIT_TIMEOUT_MS:-60000}
  - MCP_INFERENCE_SYNC_TIMEOUT_MS=${MCP_INFERENCE_SYNC_TIMEOUT_MS:-300000}
  - MCP_TASK_REGISTRY_TTL_S=${MCP_TASK_REGISTRY_TTL_S:-604800}
  - MCP_MAX_TASK_CONCURRENCY=${MCP_MAX_TASK_CONCURRENCY:-3}
  - MCP_PENDING_STALE_S=${MCP_PENDING_STALE_S:-1800}
  - MCP_RATE_LIMIT_PER_MIN=${MCP_RATE_LIMIT_PER_MIN:-60}
  - MCP_REDIS_DB=${MCP_REDIS_DB:-0}
```

`.env.example` 同步增加。**不需要新容器/新镜像**；代码通过现有 bind mount 或镜像内代码生效。

### 4.3 暴露方式

- `docker-compose.yml` 默认映射 `"${MCP_PORT:-8010}:${MCP_PORT:-8010}"`（绑定 `0.0.0.0`），便于桌面端或局域网 Agent 直连；如仅限本机访问，可改为 `127.0.0.1:${MCP_PORT:-8010}:${MCP_PORT:-8010}`。
- 需要公网远程客户端时，前面加 Nginx/Caddy + TLS，只反代 `/mcp` 与 `/health`，不要直接把 8010 裸露到公网。
- 不做 OAuth 之前，AK/SK 会出现在客户端配置里，公网访问必须启用 TLS。

### 4.4 MCP 地址动态解析（读取前端配置的 IP）

**需求**：MCP 配置页展示的连接地址不能写死 `127.0.0.1`/`localhost`，必须跟随后端当前实际地址变化。用户在登录页/桌面端配置的是哪台服务器，MCP 地址就用哪台服务器的 IP；服务器换 IP（DHCP、内网迁移、公网映射）后，页面刷新即可得到新地址。

**原则**：前端 localStorage 里的服务器地址，后端读不到；所以采用“**后端按请求 Host 推导 + 前端本地兜底 + 显式环境变量覆盖**”三层策略。

#### 4.4.1 后端：新增只读端点

在 `backend/services/api/routers/system.py` 增加：

```
GET /api/v1/system/mcp-endpoint
```

返回：

```json
{
  "url": "http://192.168.1.10:8010/mcp",
  "scheme": "http",
  "host": "192.168.1.10",
  "port": 8010,
  "source": "request_host",   // request_host | env_override
  "headers": ["X-Access-Key", "X-Secret-Key"],
  "hint": "客户端与服务器不在同一内网时，请改为可访问的域名或公网 IP"
}
```

解析逻辑（伪代码）：

```python
def resolve_mcp_endpoint(request) -> dict:
    override = os.getenv("MCP_PUBLIC_BASE_URL", "").strip()
    if override:
        return {"url": override.rstrip("/"), "source": "env_override", ...}

    # 反向代理优先，其次原始 Host
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or "127.0.0.1:8000"
    )
    proto = (
        request.headers.get("x-forwarded-proto")
        or request.url.scheme
        or "http"
    ).split(",")[0].strip()

    hostname = host.split(",")[0].strip()
    # 保留 IPv6 方括号；去掉 Host 里的端口
    if hostname.startswith("["):
        hostname = hostname.split("]")[0] + "]"
    else:
        hostname = hostname.rsplit(":", 1)[0] if ":" in hostname else hostname

    mode = os.getenv("MCP_PUBLIC_MODE", "auto").strip().lower()
    port = os.getenv("MCP_PUBLIC_PORT", "8010").strip()

    # auto：反向代理（有 X-Forwarded-Host）默认同源 /mcp；直连默认 :8010
    if mode == "auto":
        mode = "path" if request.headers.get("x-forwarded-host") else "port"

    if mode == "path":
        url = f"{proto}://{hostname}/mcp"
    else:
        url = f"{proto}://{hostname}:{port}/mcp"
    return {"url": url, "source": "request_host", ...}
```

部署口径：

| 场景 | 请求 Host | 返回 |
|---|---|---|
| Electron 直连内网服务器 | `192.168.1.10:8000` | `http://192.168.1.10:8010/mcp` |
| 浏览器访问内网服务器 | `192.168.1.10:8000` | `http://192.168.1.10:8010/mcp` |
| Nginx 同域反代 `/mcp` | `qm.example.com` + `X-Forwarded-Host` | `https://qm.example.com/mcp` |
| 固定公网域名 | 任意 | `MCP_PUBLIC_BASE_URL` 原样返回 |
| 端口映射到 18010 | 任意 | 设 `MCP_PUBLIC_PORT=18010` |

#### 4.4.2 前端：动态拼装，不固化 IP

`McpSettings.tsx` 的取值顺序：

1. 调 `GET ${SERVICE_ENDPOINTS.API_GATEWAY}/system/mcp-endpoint`（即后端按当前请求 Host 推导）。
2. 后端不可用时本地兜底：
   - Electron：`getDynamicServerUrl()`（`quantmind_server_url_v2`）→ `new URL(url).hostname` → 拼 `:MCP_PORT/mcp`；
   - Web：`window.location.protocol + '//' + window.location.hostname + ':8010/mcp'`；若已知走同域反代，则用 `window.location.origin + '/mcp'`。
3. 页面不提供手动地址输入框；跨网段/固定域名请由管理员设置 `MCP_PUBLIC_BASE_URL`，或通过反向代理统一入口。

```ts
// 前端工具函数（示意）
export function resolveMcpUrl(apiBase: string | null, port = 8010): string {
  // 1) Electron 动态服务器地址
  const dynamic = getDynamicServerUrl();
  if (dynamic) {
    const u = new URL(dynamic);
    return `${u.protocol}//${u.hostname}:${port}/mcp`;
  }
  // 2) Web 当前访问地址
  if (typeof window !== 'undefined' && window.location.hostname) {
    const proto = window.location.protocol === 'https:' ? 'https:' : 'http:';
    return `${proto}//${window.location.hostname}:${port}/mcp`;
  }
  // 3) 最后兜底
  return `http://127.0.0.1:${port}/mcp`;
}
```

页面刷新、登录页保存新服务器地址、`setDynamicServerUrl()` 调用后，都应重新拉取/重算。

#### 4.4.3 注意事项

- **不要持久化推导结果**：每次从当前 Host/服务器配置重算，避免换 IP 后仍显示旧地址。
- **反向代理要传头**：Nginx 必须带 `proxy_set_header Host $host;`、`X-Forwarded-Host $host;`、`X-Forwarded-Proto $scheme;`，否则后端只能看到内部 `127.0.0.1:8000`。
- **IPv6**：`Host` 可能是 `[::1]:8000`，解析时保留方括号。
- **同域 `/mcp` 与独立端口二选一**：`MCP_PUBLIC_MODE=path` 时 Nginx 需要把 `/mcp` 反代到 `127.0.0.1:8010/mcp`；`port` 模式则直接暴露 8010。
- **跨网段**：后端推导出的是“服务器自己的地址”，如果客户端在另一网段/NAT 后，需要由管理员设置 `MCP_PUBLIC_BASE_URL` 为公网地址或域名，或通过反向代理统一入口。页面应给出提示，不能假装自动推导一定可达。
- **安全**：该端点只返回地址与请求头名，不返回任何密钥；仍要求登录后访问。

---

## 5. 鉴权与权限设计

### 5.1 凭据

第一阶段只支持 API Key（AK/SK）：

```
X-Access-Key: qm_live_xxx
X-Secret-Key: sk_xxx
```

不引入 OAuth 2.1；不把 AK/SK 写进 URL。

### 5.2 身份解析

方案 A（推荐）：

- 在 API 服务新增 `POST /api/v1/open/auth/introspect`：
  - 入参 `{access_key, secret_key}`
  - 校验 `is_active`、`expires_at`、`verify_secret`
  - 返回 `{user_id, tenant_id, scopes, expires_at}`
- MCP 按 `sha256(AK)` + `HMAC(SK)` 缓存 60 秒；缓存过期或 Key 变更时重新 introspect。
- 优点：Key 逻辑只在 API 服务一处；撤销/改权限 60 秒内生效；MCP 不需要 JWT 密钥。

方案 B（不想加接口时）：

- MCP 直接只读查询 `api_keys` 表，复用 `ApiKeyService.verify_secret`。
- 缺点：MCP 与 API 模型耦合；但 OSS 单容器可接受。

**不采用**把 `qm_open` JWT 直接当上游 Bearer：现有 `get_current_user` / `get_optional_user` 只认普通用户 JWT，改造面更大。

### 5.3 Scope

在 `backend/shared/scope_catalog` 或新建 `backend/shared/mcp_scopes.py` 增加：

| scope | 含义 | 适用工具 |
|---|---|---|
| `quant.read` | 读取模型、因子、推理结果、回测记录 | 所有查询类工具 |
| `task.run` | 提交/取消本人算力任务 | 训练、推理、挖掘、回测提交与取消 |

工具所需 scope：

- 纯读工具：`quant.read`
- 提交/取消工具：`quant.read` + `task.run`（提交前通常要读模型/因子上下文）
- `qm_guide` / `qm_whoami`：仅身份，不需要业务 scope

`tools/list` 按 scope 过滤；`tools/call` 再校验一次，防止客户端绕过列表。

### 5.4 上游身份头

MCP 的 `UpstreamClient` 统一发送：

```
X-Internal-Call: <INTERNAL_CALL_SECRET>
X-User-Id: <identity.user_id>
X-Tenant-Id: <identity.tenant_id>
X-Request-Id: <trace_id>
```

服务端忽略客户端传入的 `X-User-Id` / `X-Tenant-Id` / `X-Internal-Call` / `Authorization` 等敏感头，并在转发上游时由 `UpstreamClient` 按认证结果强制覆盖构造上述内部头。

---

## 6. 代码结构

新建 `backend/services/mcp/`，只保留第一阶段需要的模块：

```
backend/services/mcp/
├── __init__.py
├── main.py              # uvicorn 入口
├── server.py            # JSON-RPC / Streamable HTTP / 健康检查
├── config.py            # 环境变量
├── auth.py              # AK/SK introspect + 缓存
├── registry.py          # ToolSpec / scopes / sources
├── errors.py            # 统一错误码 + 上游状态映射
├── shaper.py            # 信封 / meta / 代码格式 / 分页
├── upstream.py          # API/Engine 内部头客户端、扇出
├── governance.py        # 限频、审计日志
├── task.py              # 任务 ID 编码、状态归一、取消、列表、幂等收据
└── tools/
    ├── __init__.py
    ├── _helpers.py      # 公共参数解析与格式化辅助
    ├── meta.py          # qm_guide / qm_whoami
    ├── tasks.py         # qm_task_status / cancel / list
    ├── training.py      # qm_training_context / qm_train_model / qm_model_registry / qm_model_attribution
    ├── inference.py     # qm_run_inference / qm_inference_signals
    ├── factor.py        # qm_run_factor_mining / qm_factor_library / qm_factor_dictionary / qm_factor_job_*
    └── backtest.py      # qm_run_backtest / qm_backtest_report / qm_backtest_history
```

**不放进 OSS 的企业版模块**：`oauth.py`、`portal_assignments.py`、`assignment_store.py`、`session_binding.py`、`progress.py`、`execution_ledger.py`、`fields_dict.py` 及 85 个工具的大部分。

---

## 7. 工具清单（P1 核心）

共 20 个核心工具，按 4 条链路 + 元工具 + 任务工具组织。

### 7.1 元工具

| 工具 | scope | 说明 |
|---|---|---|
| `qm_guide` | 身份 | 本地静态：4 条链路的分步向导、代码后缀式约定、异步轮询约定、费用提醒 |
| `qm_whoami` | 身份 | 返回 user_id / tenant_id / scopes / Key 过期时间 |

### 7.2 任务工具

| 工具 | scope | 上游 | 说明 |
|---|---|---|---|
| `qm_task_status` | task.run | 按 kind 分发 | 刷新状态；终态回填结果摘要 |
| `qm_task_cancel` | task.run | 按 kind 分发 | 只对可取消 kind 转发；不信任上游 200 |
| `qm_task_list` | task.run | Redis 索引 + 各域 history | 最近 7 天本人任务；可按 kind/status 过滤 |

### 7.3 模型训练

| 工具 | scope | 上游 | 说明 |
|---|---|---|---|
| `qm_training_context` | quant.read | `GET /api/v1/models/feature-catalog`、`/training-sources`、`/qlib-data-range` 并发 | 可用因子（默认前 50 条，`market/category/keyword/limit/offset` 过滤分页，超限 `meta.truncated`）、数据区间、训练源 |
| `qm_train_model` | quant.read + task.run | `POST /api/v1/models/run-training` | 异步提交，返回 `task_id`；描述里要求先读 context |
| `qm_model_registry` | quant.read | `GET /api/v1/models`、`GET /models/{id}/quality`、`GET /models/default` | 模型列表/详情/质量；带 `model_id` 时校验归属 |
| `qm_model_attribution` | quant.read | `GET /models/{id}`、`GET /models/{id}/shap-summary?include_dictionary=true` | 训练完成后的 SHAP 归因：贡献度前 N（默认 30，上限 200）、方向稳定性、模型指标与中文名/公式；`shap.status` 非 completed 时给出原因，不编造数据 |

### 7.4 推理

| 工具 | scope | 上游 | 说明 |
|---|---|---|---|
| `qm_run_inference` | quant.read + task.run | `POST /models/inference/batch`（默认）；可选 `POST /inference/run` | 默认批量异步；单次同步仅在小范围时使用 |
| `qm_inference_signals` | quant.read | `GET /inference/latest`、`/inference/runs`、`/inference/runs/{id}` | 最新分数/批次明细/个股历史；明确“分数不是买卖信号” |

### 7.5 因子挖掘

| 工具 | scope | 上游 | 说明 |
|---|---|---|---|
| `qm_run_factor_mining` | quant.read + task.run | `POST /api/v1/alpha-agent/evolve` | `loop_n` 默认 1、上限 3；提交前要求用户确认 LLM 费用 |
| `qm_factor_library` | quant.read | `GET /alpha-agent/factors`、`/factors/{id}`、`/factor-categories`、`/universes` | 因子列表/详情/类别/股票池 |
| `qm_factor_dictionary` | quant.read | `GET /api/v1/models/factor-dictionary`（已发布目录）、`/alpha-agent/factor-categories`（兜底） | 因子字典分页检索：key/中文名/分类/释义/公式/方向；未发布目录时回退 L1 类别 |
| `qm_factor_job_submit` | quant.read + task.run | `POST /alpha-agent/factor-jobs` | durable 回测/验证/物化/批量；返回 `job_id` |
| `qm_factor_job_get` | quant.read | `GET /alpha-agent/factor-jobs/{job_id}` | 轮询作业状态 |
| `qm_factor_job_cancel` | quant.read + task.run | `POST /alpha-agent/factor-jobs/{job_id}/cancel` | 终态返回现状，不报假成功 |

### 7.6 回测

| 工具 | scope | 上游 | 说明 |
|---|---|---|---|
| `qm_run_backtest` | quant.read + task.run | `POST /api/v1/qlib/backtest?async_mode=true` | 必须至少给 `strategy_type` / `strategy_params` / `model_id` / `strategy_id` 之一；自动回填 `user_id/tenant_id` |
| `qm_backtest_report` | quant.read | `GET /qlib/results/{id}`、`/results/{id}/trades` | 业绩、成交、资金曲线；默认不返回全量 trades |
| `qm_backtest_history` | quant.read | `GET /qlib/history/me` | 历史回测分页 |

### 7.7 P1.5 可选（不进第一阶段核心）

- `qm_inference_precheck`：`GET /models/inference/precheck`
- `qm_factor_job_list`：`GET /alpha-agent/factor-jobs`
- `qm_factor_dictionary`：~~本地静态因子字典（OSS 有 `config/features` / feature catalog）~~
  已落地（2026-12-05）：读已发布 QuantDB 训练目录 `/api/v1/models/factor-dictionary`，
  支持 market / source_dataset / category / keyword / limit+offset，返回 key、中文名、分类、
  释义、公式、方向；市场或因子源未发布目录时回退 `/alpha-agent/factor-categories`（仅分类与样本因子名）。
- `qm_optimize_strategy`：`POST /qlib/optimize`
- `qm_optimize_get`：`GET /qlib/optimization/{id}`

---

## 8. 任务适配层

### 8.1 任务 ID 设计

P1 采用**可解析 ID**，而不是企业版的 ULID + 登记表：

```
task_{abbr}_{upstream_id}
```

当前 `backend/services/mcp/task.py`（`KINDS`）已注册 6 种任务类型（`qlib_optimization` 暂未实现）：

| kind | abbr | 上游 ID | 示例 |
|---|---|---|---|
| model_training | tr | runId | `task_tr_train_20261203_ab12cd34` |
| inference_batch | ib | batch_id | `task_ib_batch_xxx` |
| inference_single | is | run_id | `task_is_run_xxx` |
| alpha_factor_mining | fm | task_id | `task_fm_xxx` |
| factor_job | fj | job_id | `task_fj_xxx` |
| qlib_backtest | bt | backtest_id | `task_bt_xxx` |

好处：

- 状态/取消只需解析前缀，Redis 丢了也能查；
- 不需要为每个任务写一条 PG 账本；
- 上游 ID 本来就会在结果里出现，OSS 不要求隐藏。

Redis 只保留：

- `mcp:tasks:{owner}` zset：供 `qm_task_list`；
- `mcp:idem:{owner}:{tool}:{key}`：幂等收据，TTL 7 天；
- `mcp:rl:{subject}:{window}`：限频。

### 8.2 状态归一

统一 6 态：`pending / running / succeeded / failed / cancelled / not_found`。

| kind | 上游状态 | 映射 |
|---|---|---|
| model_training | pending, provisioning, running, waiting_callback, completed, failed, cancelled | pending/running/running/running/succeeded/failed/cancelled |
| inference_batch | pending, running, completed, partial, failed | pending/running/succeeded/succeeded(带 warning)/failed |
| alpha_factor_mining | pending, queued, running, stopping, completed, failed, cancelled | pending/pending/running/running/succeeded/failed/cancelled |
| factor_job | queued, running, stopping, completed, failed, cancelled | pending/running/running/succeeded/failed/cancelled |
| qlib_backtest | pending, queued, running, completed, failed, cancelled, not_found | pending/pending/running/succeeded/failed/cancelled/not_found |
| 未知状态 | — | running（保留 `raw_status`，避免误判终态） |

特判：

- qlib 状态端点 404 → `not_found`；返回 200 但没有 `status` 字段 → `not_found`，不能当 running。
- `partial` 推理有结果，映射 `succeeded`，但 `meta.notes` 标“部分日期失败”。

### 8.3 取消

- `model_training`：`POST /models/training-runs/{id}/cancel`，可取消。
- `alpha_factor_mining`：`POST /alpha-agent/tasks/{id}/cancel`，可取消。
- `factor_job`：`POST /alpha-agent/factor-jobs/{id}/cancel`，可取消。
- `qlib_backtest`：`POST /qlib/task/{id}/stop`，可取消；但上游对不存在的任务也可能返回 200，**只对登记表/可解析 ID 且 owner 匹配的任务转发**。
- `inference_batch` / `inference_single`：无取消端点，`cancellable=false`，返回**上游真实状态**与原因（不再硬编码 `running`）。
- 终态任务再取消：`cancelled=false` + 当前状态，不转发取消请求，不报假成功。
- `cancelled=true` 只表示上游已受理取消请求；是否真正停止由 `qm_task_status` 轮询到 `cancelled` 终态确认。

### 8.4 幂等与并发

- 任务型工具入参注入 `idempotency_key`。
- Redis 收据：`sha256(tool + key + args)`；同键同参返回原回执；同键不同参返回 `CONFLICT`。
- 提交结果不明（超时 / 上游不可用 / 内部错误）时**保持原键**并提示查任务；只有「上游确定未受理」的错误
  （`INVALID_ARGUMENT`、`CONCURRENCY_LIMITED`、`PRECONDITION_FAILED`、`RATE_LIMITED`、scope 类）
  才释放收据，允许同键修正后重试。收据写失败不得覆盖已成功的 `task_id`。
- 并发：`MCP_MAX_TASK_CONCURRENCY` 默认 3，按 `mcp:tasks:{owner}` 中 pending/running 计数；上游自身的回测名额/alpha 并发上限继续生效，MCP 不重复实现。
- 提交防抖：同一 Key 同时在途提交最多 2 个。

---

## 9. 上游调用与整形

### 9.1 超时

| 场景 | 超时 |
|---|---|
| 普通查询 | 15s |
| 重查询（因子列表、回测报告） | 30s |
| 训练/推理/挖掘/回测提交 | 60s（异步提交应快速返回） |
| 单次推理同步 | 300s |
| 回测结果查询 | 60s |

### 9.2 错误映射

沿用企业版错误码子集：

`AUTH_MISSING_CREDENTIAL`、`AUTH_INVALID_KEY`、`SCOPE_DENIED`、`TOOL_NOT_FOUND`、`INVALID_ARGUMENT`、`NOT_FOUND`、`CONFLICT`、`UPSTREAM_TIMEOUT`、`UPSTREAM_UNAVAILABLE`、`UPSTREAM_ERROR`、`RATE_LIMITED`、`CONCURRENCY_LIMITED`、`TASK_NOT_CANCELLABLE`、`TASK_NOT_FOUND`、`INTERNAL_ERROR`。

上游 429 要区分“真限频”和“名额已满”：正文含“名额已满/已有…运行/排队上限”映射 `CONCURRENCY_LIMITED`，否则 `RATE_LIMITED`。

### 9.3 出参约定

- 统一 `{ok, data, meta}`。
- `meta`：`as_of`、`code_format="suffix"`、`degraded`、`missing_sources`、`row_count`、`poll_after_ms`、`task`。
- 股票代码：入参接受 `600519.SH` / `SH600519` / `600519`，出参一律后缀式；转换走 `StockCodeUtil`。
- 金额：OSS 各接口口径不完全统一，第一阶段**不做全局换算**，在工具描述里标明“元/亿元”并按上游原样返回；后续再抽 `units`。

---

## 10. 治理与安全

- 限频：按 `user_id + access_key` 固定窗口，默认 60 次/分钟；Redis 计数，Redis 不可用降级进程内。
- 审计：第一阶段写结构化日志（trace_id、user_id、tool、status、耗时、上游调用数）；P1.5 再加 `mcp_tool_audit` 表。
- 参数脱敏：日志只记录参数摘要，不记录 `secret_key`、策略源码、因子表达式全文。
- 不暴露：admin 路由、用户管理、文件系统、shell、任意 URL 代理。
- 分页硬上限：`limit <= 200`、`page_size <= 200`，防止一次拉爆上下文。
- 成本护栏：因子挖掘 `loop_n` 默认 1、上限 3；训练/推理/回测提交前在工具描述中要求用户确认数据范围和费用。

---

## 11. 前端接入

OSS 已在 `electron/src/features/user-center/components/McpSettings.tsx` 落地「MCP 配置」页签：

1. 创建 MCP Key：
   - `POST /api/v1/api-keys`
   - `permissions: ["quant.read", "task.run"]`
   - `name: "MCP 客户端"`
   - secret 只显示一次。
2. 展示连接配置（`url` 来自 `GET /api/v1/system/mcp-endpoint`，即当前前端配置的服务器 IP / 当前访问 Host，见 4.4 节，不写死）：
   ```json
   {
     "mcpServers": {
       "quantmind": {
         "url": "http://192.168.1.10:8010/mcp",
         "headers": {
           "X-Access-Key": "<AK>",
           "X-Secret-Key": "<SK>"
         }
       }
     }
   }
   ```
3. 只显示当前推导地址；服务器换 IP 后刷新页面自动更新。
4. Key 列表、撤销、轮换 secret。
5. 健康状态：`GET <推导出的 MCP origin>/health` 显示工具数与版本；失败时提示可能是防火墙/端口未映射，而不是直接把地址判死。

---

## 12. 实施阶段

### P0：骨架（1–2 天）

- 新建 `backend/services/mcp/` 骨架：`server.py`、`registry.py`、`config.py`、`auth.py`、`errors.py`、`shaper.py`、`upstream.py`。
- `initialize` / `tools/list` / `tools/call` / `ping`。
- `/health`。
- 接入 `main_oss.py` 第 5 服务。
- `qm_guide`、`qm_whoami`。
- AK/SK introspect + scope 过滤。
- 单元测试：协议、鉴权、scope、错误映射。

### P1：四条链路（3–5 天）

- `task.py`（任务适配与幂等收据）。
- 训练：`qm_training_context`、`qm_train_model`、`qm_model_registry`。
- 推理：`qm_run_inference`、`qm_inference_signals`。
- 因子：`qm_run_factor_mining`、`qm_factor_library`、`qm_factor_job_submit/get/cancel`。
- 回测：`qm_run_backtest`、`qm_backtest_report`、`qm_backtest_history`。
- 任务：`qm_task_status/cancel/list`。
- 端到端冒烟：每条链路至少一次真实提交到终态。

### P1.5：加固（2–3 天）

- 限频、审计表、幂等收据压测。
- 模型归属校验、跨用户隔离测试。
- 回测空参数拦截、训练因子校验、挖掘 `loop_n` 上限。
- 前端 MCP 配置页。

### P2：体验增强

- SSE + `progressToken`（单 worker，进程内 `ProgressBus`）。
- OAuth 2.1（可选，复用 `open/auth/token` 的账号体系）。
- PG 执行账本 / 任务恢复。
- stdio 桥 + 静态工具清单。
- 更多工具（行情、研究、模拟盘）。

---

## 13. 验收标准

1. `tools/list` 在仅有 `quant.read` 的 Key 下只返回读工具；有 `quant.read + task.run` 时返回全部 20 个。
2. 无效/停用/过期 Key 返回 401；scope 不足返回 403。
3. 训练、推理、因子挖掘、回测各成功提交一次，`qm_task_status` 轮询到 `succeeded` 并取回结果摘要。
4. 取消：训练、挖掘、因子作业、回测可取消；推理返回 `cancellable=false` + 原因。
5. 幂等：同键同参重试返回同一 `task_id`；同键不同参返回 `CONFLICT`。
6. 跨用户：A 的 Key 查不到 B 的 `task_id`，返回 `not_found` 或 404。
7. 回测空参数/占位 `user_id` 被 MCP 前置拦截或回填，不产生 422。
8. 上游不可用返回 `UPSTREAM_UNAVAILABLE`，不把空数据当成功。
9. 审计日志无 SK、无策略源码全文。
10. 容器重启后 `qm_task_status` 对已提交任务仍可查询（依赖可解析 task_id + 上游持久化）。
11. MCP 配置页地址随前端服务器 IP 变化：把后端从 `192.168.1.10:8000` 换到 `192.168.1.20:8000` 后，刷新页面显示 `http://192.168.1.20:8010/mcp`；配置 `MCP_PUBLIC_BASE_URL` 时优先返回该固定地址。

---

## 14. 风险与待定

| 风险/待定 | 影响 | 建议 |
|---|---|---|
| `quant.read`/`task.run` 与 `ALL_SCOPES`（已定案） | 避免存量空权限 Key 自动获得算力权限 | 已纳入 `ALL_SCOPES`，但空 `permissions` 的旧 Key 仅授予 `OPENAPI_SCOPES`（见 `openapi_auth.py:resolve_effective_scopes`）；MCP Key 必须显式写入 `quant.read`/`task.run` |
| MCP 直连 API/Engine 还是走网关 | 直连简单；走网关要改 `get_optional_user` 信任内部头 | **直连**，避免改鉴权中间件 |
| 回测 `user_id` 默认值 | 不填必 422 | MCP 统一回填认证身份 |
| 因子挖掘费用 | `loop_n` 默认 5 会烧 token | MCP 默认 1、上限 3，提交前确认 |
| 推理 `partial` 状态 | 直接映射 succeeded 会掩盖部分失败 | `succeeded` + `raw_status=partial` + warning |
| 单 worker | 进程内限频/任务状态不能多副本 | 第一阶段单 worker；多副本需 Redis 化 |
| 端口暴露 | AK/SK 明文在客户端配置 | Compose 默认映射 `0.0.0.0`（仅本机用可改 `127.0.0.1`）；公网远程访问必须走 TLS 反代 |
| 上游状态语义不稳定 | 状态误判 | 每 kind 单测 + 未知状态归 running |
| 企业版代码迁移 | 直接搬会拖入 OAuth/门户/85 工具 | 只复用模式，重写 slim 版 |

---

## 15. 与“整体移植企业版 MCP”的对比

| 维度 | 方案 A：OSS slim 重写（推荐） | 方案 B：移植企业版包再裁剪 |
|---|---|---|
| 代码量 | ~2–3k 行 | 企业版 ~30+ 文件、85 工具，裁剪成本高 |
| 依赖 | 仅 OSS 现有模块 | 需补 `scope_catalog`、`stock_payload`、portal、OAuth 等 |
| 鉴权 | 复用 AK/SK + 内部头 | 需适配企业版 Bearer/JWT 换票 |
| 风险 | 低，按需实现 | 高，容易带入不需要的企业逻辑 |
| 后续扩展 | 按工具增量加 | 已有大量工具可复用 |
| 建议 | **第一阶段采用** | 等 OSS 需要 20+ 工具时再考虑 |
