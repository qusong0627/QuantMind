<div align="center">

# QuantMind (量化大脑) OSS

<p align="center">
  <strong>Qlib + Pandas 双引擎量化平台 · QuantBot 对话式总入口（微信/QQ/飞书） · 13 种模型工场 · 本地模拟交易闭环</strong>
</p>

<p align="center">
  <a href="#项目简介">项目简介</a> •
  <a href="#系统架构">系统架构</a> •
  <a href="#核心特性">核心特性</a> •
  <a href="#快速部署">快速部署</a> •
  <a href="#产品预览">产品预览</a> •
  <a href="#本地开发">本地开发</a> •
  <a href="#交流社区">交流社区</a> •
  <a href="https://quantmindai.cn/tutorial/" target="_blank">视频教程</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/TypeScript-5.x-3178C6?style=flat-square&logo=typescript&logoColor=white" alt="TypeScript">
  <img src="https://img.shields.io/badge/Engine-Qlib_%2B_Pandas-FF6F00?style=flat-square" alt="Qlib + Pandas">
  <img src="https://img.shields.io/badge/PyTorch-2.x-EE4C2C?style=flat-square&logo=pytorch&logoColor=white" alt="PyTorch">
  <img src="https://img.shields.io/badge/Docker-Ready-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/License-AGPL%20v3-green?style=flat-square" alt="License">
</p>

<p align="center">
  <a href="https://quantmindai.cn/tutorial/" target="_blank"><img src="https://img.shields.io/badge/视频教程-▶_立即观看-E50914?style=for-the-badge&logo=youtube&logoColor=white" alt="视频教程"></a>
</p>

</div>

---

## 项目简介

**QuantMind（量化大脑）** 是开源的一体化 AI 原生量化研究与模拟交易平台，采用 **Qlib + Pandas 双引擎**架构，并以 **QuantBot** 作为自然语言总入口，打通完整量化闭环：

```text
数据底座 -> 因子挖掘 -> 模型训练 -> 批量推理 -> 双引擎回测（Qlib / Pandas） -> 模拟交易 -> 监控复盘
```

- **双引擎协同**：**Qlib 引擎** 面向标准多因子与机器学习策略研究；**Pandas 引擎** 面向轻量级快速回测（直接读取 Parquet / QuantDB 数据，无需预编译 Qlib 二进制格式，默认快速 TopK 开箱即用）。
- **多渠道远程交互**：QuantBot 可绑定 **微信 / 企业微信 / QQ / 飞书 / 钉钉** 等 IM，手机发一句话即可远程触发选股、回测、复盘与 PDF 研报推送。

---

## 系统架构

<p align="center">
  <img src="docs/images/architecture.svg" alt="QuantMind 系统架构图" width="100%">
</p>

---

## 核心特性

| 模块 | 核心能力 |
| --- | --- |
| **Qlib + Pandas 双引擎** | 兼容微软 **Qlib** 与轻量 **Pandas** 双回测引擎；支持 TopK 等多因子策略、费率/滑点/涨跌停模拟及多维收益归因 |
| **QuantBot 与远程 IM** | 对话式量化总入口，预置投研/复盘/选股/回测/训练等技能；支持绑定微信、QQ、飞书、钉钉等渠道远程下达指令并推送结果 |
| **远程 MCP (`:8010`)** | 基于 Streamable HTTP 与 AK/SK 鉴权，将训练、推理、因子挖掘、回测封装为标准 MCP 工具供外部 Agent 调用 |
| **数据底座与实时大屏** | QuantDB（Parquet + DuckDB）秒级载入 300+ 维特征；市场分析接入远端 Redis 实时快照，提供矩形树图 / 热力墙 / 资金象限三视图 |
| **因子挖掘与 13 种模型** | 集成 **RD-Agent (AutoAlpha 2.0)** 自主因子演化；内置 LightGBM / XGBoost / CatBoost / GRU / LSTM / ALSTM / Transformer / TabNet / TCN / NativeTFT 等，支持本地或 AutoDL GPU 节点训练 |
| **批量推理与质量闭环** | 每日全市场截面打分、Top-N 推荐与信号融合；支持每日真实 Rank IC 回填、SHAP 特征重要性与 PSI 漂移监控 |
| **模拟交易与风控** | 本地 T+1 撮合，完整还原 A 股涨跌停、停牌、整手、税费与滑点；启动前执行准备度预检（Preflight Check） |

---

## 快速部署

推荐使用 **Ubuntu 22.04 / 24.04** + Docker（**Windows 平台请使用 WSL2**）。完整说明见 **[docs/部署指南.md](docs/部署指南.md)**。

### 1. 一键在线部署

```bash
curl -fsSL https://git.quantmindai.cn/qusong0627/QuantMind/raw/branch/master/deploy/full-deploy.sh | sudo bash
```

> **重要提示**：已**不再支持 Web 浏览器访问模式**，部署完成后请下载并使用桌面客户端连接服务器（下载地址：<https://oss.quantmindai.cn/desktop-download.html>）。API 网关 `:8000` · Swagger 文档 `:8000/docs`。

### 2. 平滑更新

```bash
cd /opt/quantmind && sudo bash deploy/update.sh --force
```

### 3. 数据准备（二选一）

- **QuantDB 在线同步（推荐）**：登录 **【个人中心】→【数据平台】** 配置 API Key，或执行：
  ```bash
  docker exec quantmind python backend/scripts/quantdb_daily_sync.py
  ```
- **ModelScope 离线包**：部署后在 **【管理后台】→【数据管理】→【01 数据初始化】** 拉取（数据集：[LightGBM_Alpha300](https://www.modelscope.cn/datasets/qusong0627/LightGBM_Alpha300)，落盘 `/data/quantdb`）。**如需训练模型请下载完整数据（约 78GB）；其他功能（行情/投研/回测/推理/模拟交易）下载【最小数据】即可**（模型训练数据集默认仅拉取最近 1 个月，Windows 优先使用 WSL2）；安装与卸载命令见 [部署指南](docs/部署指南.md)。

### 4. QuantBot 技能与 IM 渠道

```bash
bash scripts/quantbot_init.sh                   # 导入技能池并写入量化人格
docker exec -it qwenpaw qwenpaw channels config # 按需配置微信 / QQ / 飞书 / 钉钉
```

> 安全提示：QuantBot 默认端口 `8088` 为免登录模式，请通过防火墙/安全组限制来源 IP，或配置 `QWENPAW_BIND=127.0.0.1`。

---

## 产品预览

### 1. 市场监控与资产看板
<p align="center"><img src="docs/images/Dashboard.png" alt="市场监控与资产看板" width="90%"></p>

### 2. 市场分析实时大屏
<p align="center"><img src="docs/images/MarketAnalysis.png" alt="市场分析实时大屏" width="90%"></p>

### 3. 投研平台
<p align="center"><img src="docs/images/ResearchPlatform.png" alt="投研平台" width="90%"></p>

### 4. 个股终端
<p align="center"><img src="docs/images/StockTerminal.png" alt="个股终端" width="90%"></p>

### 5. AI-IDE 策略开发工作区
<p align="center"><img src="docs/images/AI-IDE.png" alt="AI-IDE 策略开发工作区" width="90%"></p>

### 6. 模型训练工场
<p align="center"><img src="docs/images/ModelTraining.png" alt="模型训练工场" width="90%"></p>

### 7. 批量推理与选股中心
<p align="center"><img src="docs/images/ModelInference.png" alt="批量推理与选股中心" width="90%"></p>

### 8. 双引擎回测中心（Qlib + Pandas）
<p align="center"><img src="docs/images/QuickBacktest.png" alt="双引擎回测中心" width="90%"></p>

### 9. 模拟交易
<p align="center"><img src="docs/images/SimulationTrading.png" alt="模拟交易" width="90%"></p>

### 10. 智能因子挖掘
<p align="center"><img src="docs/images/FactorMining.png" alt="智能因子挖掘" width="90%"></p>

---

## 本地开发

```bash
# 后端测试
python backend/run_tests.py unit

# 前端开发（Electron / Web）
cd electron && npm install
npm run dev          # 桌面端
npm run dev:web      # Web 模式
npm run typecheck    # 类型检查
```

后端统一由 `backend/main_oss.py` 编排：
- `api` (`:8000`)：认证、策略、模型、数据平台与实时市场大屏
- `engine` (`:8001`)：Qlib / Pandas 双引擎回测、训练推理、因子挖掘与报告归档
- `trade` (`:8002`)：订单、持仓、模拟撮合与风控
- `stream` (`:8003`)：实时行情与 WebSocket 推送
- `mcp` (`:8010`)：远程 MCP 工具适配层（AK/SK 鉴权）

```text
quantmind/
├── backend/    # FastAPI 后端微服务与 Qlib / Pandas 双引擎
├── electron/   # Electron + React + TypeScript 前端
├── skills/     # QuantBot 量化技能包
├── deploy/     # 一键部署与更新脚本
├── docs/       # 文档与截图
└── docker-compose.yml
```

> 延伸文档：[部署指南](docs/部署指南.md) · [2.0 功能指南](docs/QuantMind2.0功能指南.md) · [MCP 设计](docs/MCP_OSS_第一阶段设计.md) · [源码包部署](docs/deployment/source-bundle.md)

---

## 免责声明与致谢

> **本项目仅供学习研究与技术演示，不构成任何投资建议。** 仓库内实盘对接代码仅为参考实现，默认不启用；股市有风险，入市需谨慎。

致谢：[Microsoft Qlib](https://github.com/microsoft/qlib) · [Microsoft RD-Agent](https://github.com/microsoft/RD-Agent) · [QwenPaw](https://github.com/agentscope-ai/QwenPaw) · [LightGBM](https://github.com/microsoft/LightGBM) / [CatBoost](https://github.com/catboost/catboost) / [XGBoost](https://github.com/dmlc/xgboost) · [FastAPI](https://fastapi.tiangolo.com/) · [PyTorch](https://pytorch.org/)

---

## 交流社区

<p align="center">
  <img src="docs/images/1097406397.png" alt="QuantMind 交流群二维码" width="220">
  <br/>
  <b>QQ 交流群：1097406397</b>
</p>
