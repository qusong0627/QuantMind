#!/usr/bin/env bash
# 市场事件数据日更（断点续跑；重复执行安全）。
# 建议收盘后 17:00-19:00 运行；zzshare 任务串行，避免同 token 并发。
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
VENV_PY="${ZZSHARE_VENV_PY:-/home/zbox/.venvs/zzshare/bin/python}"
LOG_DIR="${ROOT}/data/quantcustom/events/_logs"
mkdir -p "${LOG_DIR}"
LOG="${LOG_DIR}/daily-$(date +%Y%m%d).log"

export ZZSHARE_TOKEN="${ZZSHARE_TOKEN:-$(cat "${HOME}/.config/zzshare/token" 2>/dev/null || true)}"
# zz-limit 日更只看最近 30 天；2019-04 起的历史回填用独立命令补
ZZ_LIMIT_START="${ZZ_LIMIT_START:-$(date -d '30 days ago' +%Y%m%d)}"
cd "${ROOT}"

{
  echo "== $(date '+%F %T') derived"
  python3 backend/scripts/backfill_market_events.py derived || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') delisted"
  python3 backend/scripts/backfill_market_events.py delisted || echo "[warn] step failed: $?"
  python3 backend/scripts/backfill_market_events.py delisted-merge || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') lhb"
  python3 backend/scripts/backfill_market_events.py lhb || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') ths"
  "${VENV_PY}" backend/scripts/backfill_market_events.py ths || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') plates-proxy"
  python3 backend/scripts/backfill_market_events.py plates-proxy || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') zz-limit"
  "${VENV_PY}" backend/scripts/backfill_market_events.py zz-limit --start "${ZZ_LIMIT_START}" || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') sentiment"
  "${VENV_PY}" backend/scripts/backfill_market_events.py sentiment || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') zz-plates"
  "${VENV_PY}" backend/scripts/backfill_market_events.py zz-plates || echo "[warn] step failed: $?"
  echo "== $(date '+%F %T') done"
} 2>&1 | tee -a "${LOG}"
