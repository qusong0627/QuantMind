# QuantMind 部署指南

> 🤖 **AI 代理 / 自动化部署**：按 **[docs/AI部署指南.md](../docs/AI部署指南.md)** 执行（非交互命令 + 验收判据 + 失败处理 + 报告模板）。

## 选择部署方式

| 方式 | 适用场景 | 入口 |
| --- | --- | --- |
| 完整部署 | 从 CDN 下载完整业务数据、模型与 Qlib 数据包，一键迁移；开箱即用 | `full-deploy.sh` |
| 在线源码部署 | 新服务器可稳定访问代码和镜像仓库，部署后另行准备数据 | `deploy.sh` |
| 一键更新 | 已部署服务器更新代码和核心服务 | `update.sh` |
| AutoDL GPU 训练 | 主节点已就绪，把模型训练卸到 AutoDL 显卡实例（免 Docker） | `autodl/README.md` |

所有脚本支持 Ubuntu 22.04 / 24.04，默认项目目录为 `/opt/quantmind`。完整说明（含 AutoDL 节点）见 **[docs/部署指南.md](../docs/部署指南.md)**。

## 完整部署

完整部署包 CDN 目录默认是 `https://cdn.quantmind.cloud/quantmind-offline`，应包含：

```text
SHA256SUMS
images.tar.zst
data-system.tar.zst
postgres-all.sql.zst
quantmind_qwenpaw-*.tar.zst
README.txt
```

> 本文件对应 **`next` 开发预览分支**，以下命令默认安装 **next**；需要稳定版把
> `next` 换成 `master`（`QUANTMIND_REF` 不传时脚本默认仍是 `master`）。

```bash
# next（本文件对应的开发预览分支）
curl -fsSL https://gitee.com/qusong0627/QuantMind/raw/next/deploy/full-deploy.sh \
  | sudo QUANTMIND_REF=next bash

# 稳定版 master（Gitee 默认分支）
curl -fsSL https://gitee.com/qusong0627/QuantMind/raw/master/deploy/full-deploy.sh \
  | sudo QUANTMIND_REF=master bash
```

> **数据初始化**：完整包已含基础业务数据；若需补齐 QuantDB 全量历史，部署完成后到
> 【管理后台】→【数据管理】点击【初始化数据】（**ModelScope** 数据集
> `qusong0627/LightGBM_Alpha300`，约 56 GB / 7.4 万文件），或按
> [docs/部署指南.md §数据准备](../docs/部署指南.md) 解压到 `/opt/quantmind/data/quantdb`。

可覆盖完整部署包地址、代码分支或 Docker 加速地址：

```bash
sudo QUANTMIND_OFFLINE_BASE_URL='https://example.com/quantmind-offline' \
  QUANTMIND_REF='next' \
  QUANTMIND_DOCKER_MIRROR='https://你的镜像加速域名' \
  bash deploy/full-deploy.sh
```

脚本默认保留已有 Qlib、业务目录、数据库和 QwenPaw 卷。确认需要覆盖时再传入：

```bash
QUANTMIND_REPLACE_QLIB=true \
QUANTMIND_REPLACE_BUSINESS_DATA=true \
QUANTMIND_REPLACE_DATABASE=true \
QUANTMIND_REPLACE_QWENPAW_DATA=true
```

## 离线包制作与依赖指纹

`full-deploy.sh` 用「依赖指纹」在速度与新鲜度之间自动决策：镜像构建时把
requirements 指纹写入 Label `qm.req.sha`，部署时与当前代码算出的指纹比对——
一致直接复用成品镜像（秒级）；不一致（如依赖新增了包）自动重建对齐。

**制作镜像时必须打指纹戳**（否则部署侧视为无指纹、每次触发重建）：

```bash
QM_REQ_SHA=$(bash deploy/req-fingerprint.sh) \
QM_GIT_COMMIT=$(git rev-parse HEAD) \
QM_GIT_BRANCH=$(git rev-parse --abbrev-ref HEAD) \
QM_GIT_DIRTY=$(test -n "$(git status --porcelain)" && echo true || echo false) \
docker compose build quantmind dsh
docker save quantmind-oss:latest quantmind-dsh:latest <其余镜像...> | zstd -T0 -o images.tar.zst
```

> `quantmind-dsh:latest` 也必须打进 `images.tar.zst`，且与 `quantmind-oss` 同 commit 构建：
> 其构建上下文含 `docker/dsh/profile`（dsh 版本、ds-bot 与插件清单）和 loopback 补丁。
> `full-deploy` / `update.sh` 会按 `qm.git.commit` 校验，不一致时联网重建；纯离线机
> 会因重建失败而停工，所以出片时必须带上 dsh 镜像。

**部署真相戳（T7-3）**：`deploy/{update,full-deploy,deploy}.sh` 构建时会自动注入
`QM_GIT_COMMIT/QM_GIT_BRANCH/QM_GIT_DIRTY`，写入镜像 Label（`docker inspect` 可核对
`qm.git.*`、`qm.torch.device`）与 `/app/deploy_stamp.json`。手工构建建议同样传入
（不传=unknown；容器启动日志与 `/api/v1/system/deploy-truth` 会如实报告身份，
不伪造成某版）：

```bash
QM_REQ_SHA=$(bash deploy/req-fingerprint.sh) \
QM_GIT_COMMIT=$(git rev-parse HEAD) \
QM_GIT_BRANCH=$(git rev-parse --abbrev-ref HEAD) \
QM_GIT_DIRTY=$(test -n "$(git status --porcelain)" && echo true || echo false) \
docker compose build quantmind
```

指纹只覆盖 `requirements.txt`、`requirements/{production,ai}.txt`、
`docker/Dockerfile.oss` 与 `TORCH_DEVICE` 取值。**出片纪律（P2-6 起）**：
images.tar.zst 内的 `quantmind-oss:latest` 必须与随包代码**同一 commit** 构建
（上面示例已含 QM_GIT_COMMIT），否则部署侧身份闸门判定不一致会强制重建——
纯离线机将直接失败停工（fail-closed，见下节）。requirements/Dockerfile 变更后
必须重打 images.tar.zst；联网部署机会自动重建补齐（保持服务可用）。

## 不可变发布（P2-6）

生产发布路径 = `docker-compose.yml` + `docker-compose.prod.yml` 覆盖层：三个应用
容器（quantmind / celery-worker / celery-beat）**不再挂载任何代码或出厂文件**，
容器里跑的代码 = 镜像里烘焙的代码，与 `qm.git.commit` Label 和
`/app/deploy_stamp.json` 可逐位核对——结构上消灭「热修 / 并行改动 / 挂载 inode
陈旧」导致的运行态与镜像身份脱节。本地开发不受影响（裸 `docker-compose.yml`
仍是全量挂载热更新）。

发布流程 = **构建（注戳）→ 晋级（:latest）→ 重启 → 断言**：

- `update.sh`：镜像身份（`qm.git.commit`）== 检出 HEAD 才允许复用，不等即重建；
  重启后断言三个容器零代码挂载且运行态戳==检出，**不过则自动回滚上一镜像并重启**，
  不执行任何 SQL；`--no-build` 仅在镜像身份==检出时允许。
- `full-deploy.sh` / `deploy.sh`：同一断言；构建前额外比对镜像身份与检出
  HEAD（不一致强制重建），失败即停（全新安装语境无上一镜像可回滚）。

验证探针：

```bash
docker inspect --format '{{ index .Config.Labels "qm.git.commit" }}' quantmind-oss:latest
docker inspect --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' quantmind   # 只应有数据类路径
docker exec quantmind cat /app/deploy_stamp.json
```

要求 docker compose ≥ 2.24.4（卷替换标签 `!override`）；过旧时脚本会明确报错并给出
升级指引。应急回退挂载模式（仅排障用）：`update.sh --mounts` 或
`QUANTMIND_BIND_MOUNTS=true`。回归测试：`backend/tests/test_release_immutable.py`
（覆盖层零代码挂载、剥离↔烘焙映射、挂载过滤器行为）。

## 在线源码部署

```bash
sudo bash deploy/deploy.sh
```

常用参数：

```bash
sudo bash deploy/deploy.sh --ref NEXT
sudo bash deploy/deploy.sh --force
```

在线脚本会安装运行时、配置 Docker 镜像加速、同步代码、首次生成 `.env`、构建核心镜像并启动 Compose 服务。

## 可选：Pine 策略库 / 批量回测（宿主 worker）

这两项的执行面需要 pynecore + bwrap，且**不在容器里跑**（镜像基座 Python 3.10，
pynecore 要求 ≥3.11）。装完 Docker 服务后，在仓库根用**仓库属主用户**执行一次：

```bash
bash scripts/setup_pine_lab.sh      # 建 pine_lab/.venv（pynecore），检查 bwrap
bash scripts/setup_host_workers.sh  # 幂等安装 cron：转写 / 对话 / 批量回测
```

- 不装：回测中心页面照常打开，K线/榜单/自定义 Pine 都可用；点「转写并回测 / 批量回测」
  会停在排队或如实报「PyneCore 运行时未安装」
- 已装：三条 worker 每分钟消费队列；批量回测由「策略排行」页发起，进度写
  `<数据根>/lab_batch/status/<run_id>.json`
- 只用批量回测：`bash scripts/setup_lab_batch_worker.sh`
- 便携包没有 cron/bwrap：Windows 用 WSL2 或 Docker 版

## 一键更新

```bash
cd /opt/quantmind
sudo bash deploy/update.sh
```

```bash
sudo bash deploy/update.sh --ref NEXT
sudo bash deploy/update.sh --force
sudo bash deploy/update.sh --no-build
sudo bash deploy/update.sh --mounts   # 应急：退回 bind-mount 模式（仅排障）
```

更新脚本只同步代码和核心容器，不会默认删除 PostgreSQL、Redis、`data/`、`models/` 或 `db/qlib_data/`，并会自动导入 `data/upgrade_*.sql` 数据库升级补丁（补丁需保持幂等，可重复执行）。

## 验证与排障

```bash
cd /opt/quantmind
docker compose ps
docker compose logs --tail=200 quantmind
curl http://127.0.0.1:8000/health
```

| 服务 | 默认端口 |
| --- | --- |
| Web | 3000 |
| API / Engine / Trade / Stream | 8000 / 8001 / 8002 / 8003 |
| Data Gateway | 8004 |
| Huntly / RSSHub / QuantBot(dsh) | 8090 / 1200 / 8088 |

`update.sh` 在升级结束时会自动做**端点体检**（api/engine/trade/stream/rsshub/dsh/huntly，
全部在 quantmind 容器内经 compose 网络探测），失败项逐行打印、仅告警不阻断——
精简/便携部署可合法缺 rsshub/dsh/huntly。

### 安装后检查清单（新装/迁移）

| 项 | 做法 | 失败表现 |
| --- | --- | --- |
| **.env 是模板副本？** | 部署脚本检测到 `.env` 与 `.env.example` 逐字节一致会自动备份为 `.env.template-copy.<ts>` 并告警；请核对 `HUNTLY_*`、`TDX_BRIDGE_URL/TOKEN`、`DEEPSEEK_API_KEY` | 资讯中心「Huntly signin failed 500」、桥 `Illegal header value b'Bearer '` |
| **QuantBot 打不开** | `.env` 的 `DSH_TRUSTED_HOSTS` 应为浏览器访问的 `host[:port]`（部署脚本会按 `hostname -I` 自动填 LAN IP；域名/多网卡需手动追加） | "dsh web authentication required; reopen the URL printed by dsh web" |
| **模型管理为空** | `models` 必须是真实目录或**软链**（数据盘迁移场景：`rmdir models && ln -s /path/to/models models`），改挂载后 `docker compose up -d --no-deps --force-recreate quantmind celery-worker celery-beat`；模型目录结构 `models/users/<tenant>/<user>/mdl_*` | 文件在盘上但列表 0 条（注册表 `qm_user_models` 与挂载都可能是原因） |
| **FinBERT 不可用** | `sudo bash deploy/install-model-deps.sh`（CPU 版，默认）；权重 `models/finbert-zh-base` 391M，开关 `data/finbert/enabled` | 资讯设置里「缺少 PyTorch 推理框架」「权重未安装」 |
| **Huntly 登录 500** | 已有 Huntly 库（自建账号）时：`docker exec quantmind python3 /app/scripts/ensure_huntly_service.py`（幂等建服务账号并验证 signin；密码为空会生成并提示写入 `.env`） | 资讯中心加载失败 |
| **Windows QMT 管道不通** | `docker compose --profile qmt-bridge up -d redis-lan-bridge`（`REDIS_LAN_ALLOW` 必须显式填 Windows 机 IP；DHCP 漂移后同步改） | QMT 心跳/账户同步超时、`redis-lan-bridge 拒绝非白名单来源` |

## AutoDL 远程 GPU 训练

不要把整套平台装进 AutoDL。主节点继续跑 Docker，AutoDL 只做 **`native_python` 训练 Worker**（实例一般不能嵌套 Docker）。

1. AutoDL 上执行 `deploy/autodl/setup-autodl-native.sh`，或一条命令下载执行 `deploy/autodl/quick-setup.sh`（详见 [`autodl/README.md`](autodl/README.md)）。
2. 主节点写 `config/training_nodes.yaml`（gitignore），`exec_mode: native_python`，数据目录 `/root/autodl-fs/quantdb`。
3. `.env` 设置 `TRAINING_MASTER_HOST=<协调机公网IP>`，重启 `quantmind`。
4. 桌面客户端模型训练页选择该节点。

端到端步骤、端口变更与排障见 **[docs/部署指南.md 第十一节](../docs/部署指南.md)**。
