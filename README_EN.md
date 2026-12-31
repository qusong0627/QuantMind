<div align="center">

# QuantMind OSS

<p align="center">
  <strong>Dual-Engine Quant Platform (Qlib + Pandas) · QuantBot Conversational Hub (WeChat / QQ / Feishu) · 13-Model Factory · Local Paper-Trading Loop</strong>
</p>

<p align="center">
  <a href="README.md">简体中文</a> •
  <strong>English</strong> •
  <a href="README_ZH-Hant.md">繁體中文</a>
</p>

<p align="center">
  <a href="#overview">Overview</a> •
  <a href="#system-architecture">Architecture</a> •
  <a href="#core-features">Core Features</a> •
  <a href="#quick-deployment">Quick Deployment</a> •
  <a href="#product-preview">Product Preview</a> •
  <a href="#local-development">Local Development</a> •
  <a href="#community">Community</a> •
  <a href="https://quantmindai.cn/tutorial/" target="_blank">Video Tutorials</a>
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
  <a href="https://quantmindai.cn/tutorial/" target="_blank"><img src="https://img.shields.io/badge/Video_Tutorials-▶_Watch_Now-E50914?style=for-the-badge&logo=youtube&logoColor=white" alt="Video Tutorials"></a>
</p>

</div>

---

## Overview

**QuantMind** is an open-source, all-in-one AI-native quantitative research and paper-trading platform built on a **Qlib + Pandas dual-engine** architecture, with **QuantBot** as its natural-language entry point to unify the full quantitative workflow:

```text
Data Foundation -> Factor Mining -> Model Training -> Batch Inference -> Dual-Engine Backtesting (Qlib / Pandas) -> Paper Trading -> Monitoring & Review
```

- **Dual-Engine Collaboration**: The **Qlib engine** is built for standard multi-factor and machine-learning strategy research; the **Pandas engine** focuses on lightweight, rapid backtesting (reading Parquet / QuantDB data directly without precompiled Qlib binary formats, with a fast TopK strategy ready out of the box).
- **Multi-Channel Remote Interaction**: QuantBot connects to IM platforms including **WeChat / WeCom / QQ / Feishu / DingTalk**, letting you trigger stock screening, backtesting, post-market reviews, and PDF research report delivery with a single message from your phone.

---

## System Architecture

<p align="center">
  <img src="docs/images/architecture.svg" alt="QuantMind System Architecture" width="100%">
</p>

---

## Core Features

| Module | Capabilities |
| --- | --- |
| **Qlib + Pandas Dual Engine** | Supports both Microsoft **Qlib** and a lightweight **Pandas** backtesting engine; handles TopK and other multi-factor strategies, commission/slippage/price-limit simulation, and multi-dimensional return attribution |
| **QuantBot & Remote IM** | Conversational hub for quant workflows with built-in skills for research, review, stock screening, backtesting, and training; binds to WeChat, QQ, Feishu, DingTalk, and other channels for remote commands and result delivery |
| **Remote MCP (`:8010`)** | Built on Streamable HTTP with AK/SK authentication, exposing training, inference, factor mining, and backtesting as standard MCP tools for external agents |
| **Data Foundation & Live Dashboard** | QuantDB (Parquet + DuckDB) loads 300+ features in seconds; market analysis connects to remote Redis real-time snapshots with three views: Treemap / Heatmap Wall / Capital Quadrant |
| **Factor Mining & 13 Models** | Integrates **RD-Agent (AutoAlpha 2.0)** for autonomous factor evolution; includes LightGBM / XGBoost / CatBoost / GRU / LSTM / ALSTM / Transformer / TabNet / TCN / NativeTFT and more, with training on local or AutoDL GPU nodes |
| **Batch Inference & Quality Loop** | Daily market-wide cross-sectional scoring, Top-N recommendations, and signal blending; supports daily realized Rank IC backfilling, SHAP feature importance, and PSI drift monitoring |
| **Paper Trading & Risk Control** | Local T+1 matching engine faithfully simulating China A-share price limits, suspensions, board lots, fees/taxes, and slippage; executes a preflight check before startup |

---

## Quick Deployment

**Ubuntu 22.04 / 24.04** + Docker is recommended (**on Windows, please use WSL2**). See the full guide in **[docs/部署指南.md](docs/部署指南.md)** *(Chinese)*.

### 1. One-Click Online Deployment

```bash
curl -fsSL https://git.quantmindai.cn/qusong0627/QuantMind/raw/branch/master/deploy/full-deploy.sh | sudo bash
```

> **Important**: **Web browser access mode is no longer supported.** After deployment, please download and use the desktop client to connect to your server: <https://oss.quantmindai.cn/desktop-download.html>. API Gateway `:8000` · Swagger Docs `:8000/docs`.

### 2. Smooth Upgrade

```bash
cd /opt/quantmind && sudo bash deploy/update.sh --force
```

### 3. Data Preparation (Choose One)

- **QuantDB Online Sync (Recommended)**: Go to **Profile → Data Platform** to configure your API Key, or run:
  ```bash
  docker exec quantmind python backend/scripts/quantdb_daily_sync.py
  ```
- **ModelScope Offline Package**: After deployment, open **Admin Console → Data Management → 01 Data Initialization** to download the dataset ([LightGBM_Alpha300](https://www.modelscope.cn/datasets/qusong0627/LightGBM_Alpha300), stored in `/data/quantdb`). **Full data (~78 GB) is only required for model training; all other features can use Minimal Data** (defaults `6_ml_datasets` to the most recent 1 month; WSL2 is recommended on Windows). See [Deployment Guide](docs/部署指南.md) for WSL2 setup and uninstall commands.

### 4. QuantBot Skills & IM Channels

```bash
bash scripts/quantbot_init.sh                   # Import the skill pool and write the quant persona
docker exec -it qwenpaw qwenpaw channels config # Optionally configure WeChat / QQ / Feishu / DingTalk
```

> **Security Notice**: QuantBot's default port `8088` runs in login-free mode. Restrict allowed source IPs via firewall/security group rules, or set `QWENPAW_BIND=127.0.0.1`.

---

## Product Preview

### 1. Market Monitoring & Asset Dashboard
<p align="center"><img src="docs/images/Dashboard.png" alt="Market Monitoring & Asset Dashboard" width="90%"></p>

### 2. Live Market Analysis Dashboard
<p align="center"><img src="docs/images/MarketAnalysis.png" alt="Live Market Analysis Dashboard" width="90%"></p>

### 3. Research Platform
<p align="center"><img src="docs/images/ResearchPlatform.png" alt="Research Platform" width="90%"></p>

### 4. Stock Terminal
<p align="center"><img src="docs/images/StockTerminal.png" alt="Stock Terminal" width="90%"></p>

### 5. AI-IDE Strategy Workspace
<p align="center"><img src="docs/images/AI-IDE.png" alt="AI-IDE Strategy Workspace" width="90%"></p>

### 6. Model Training Factory
<p align="center"><img src="docs/images/ModelTraining.png" alt="Model Training Factory" width="90%"></p>

### 7. Batch Inference & Stock Screening Center
<p align="center"><img src="docs/images/ModelInference.png" alt="Batch Inference & Stock Screening Center" width="90%"></p>

### 8. Dual-Engine Backtesting Center (Qlib + Pandas)
<p align="center"><img src="docs/images/QuickBacktest.png" alt="Dual-Engine Backtesting Center" width="90%"></p>

### 9. Paper Trading
<p align="center"><img src="docs/images/SimulationTrading.png" alt="Paper Trading" width="90%"></p>

### 10. Intelligent Factor Mining
<p align="center"><img src="docs/images/FactorMining.png" alt="Intelligent Factor Mining" width="90%"></p>

---

## Local Development

```bash
# Backend tests
python backend/run_tests.py unit

# Frontend development (Electron / Web)
cd electron && npm install
npm run dev          # Desktop app
npm run dev:web      # Web mode
npm run typecheck    # Type checking
```

Backend services are orchestrated uniformly by `backend/main_oss.py`:
- `api` (`:8000`): Authentication, strategies, models, data platform, and live market dashboard
- `engine` (`:8001`): Qlib / Pandas dual-engine backtesting, training & inference, factor mining, and report archiving
- `trade` (`:8002`): Orders, positions, simulated matching, and risk control
- `stream` (`:8003`): Real-time market data and WebSocket push
- `mcp` (`:8010`): Remote MCP tool adapter layer (AK/SK authentication)

```text
quantmind/
├── backend/    # FastAPI backend microservices and Qlib / Pandas dual engine
├── electron/   # Electron + React + TypeScript frontend
├── skills/     # QuantBot quantitative skill packages
├── deploy/     # One-click deployment and update scripts
├── docs/       # Documentation and screenshots
└── docker-compose.yml
```

> Further Reading *(Chinese)*: [Deployment Guide](docs/部署指南.md) · [2.0 Feature Guide](docs/QuantMind2.0功能指南.md) · [MCP Design](docs/MCP_OSS_第一阶段设计.md) · [Source Bundle Deployment](docs/deployment/source-bundle.md)

---

## Disclaimer & Acknowledgments

> **This project is for learning, research, and technical demonstration only and does not constitute investment advice.** Any live-trading integration code in this repository is provided as a reference implementation and is disabled by default. Investing involves risk; proceed with caution.

Acknowledgments: [Microsoft Qlib](https://github.com/microsoft/qlib) · [Microsoft RD-Agent](https://github.com/microsoft/RD-Agent) · [QwenPaw](https://github.com/agentscope-ai/QwenPaw) · [LightGBM](https://github.com/microsoft/LightGBM) / [CatBoost](https://github.com/catboost/catboost) / [XGBoost](https://github.com/dmlc/xgboost) · [FastAPI](https://fastapi.tiangolo.com/) · [PyTorch](https://pytorch.org/)

---

## Community

<p align="center">
  <img src="docs/images/1097406397.png" alt="QuantMind Community QR Code" width="220">
  <br/>
  <b>QQ Group: 1097406397</b>
</p>
