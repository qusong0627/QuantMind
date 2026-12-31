#!/usr/bin/env bash
# Confirm the Pandas sandbox before a deployment restarts services.
set -euo pipefail

project_dir="${QUANTMIND_PROJECT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
default_image=quantmind-sandbox:latest
allow_build=true
case "${1:-}" in
    "") ;;
    --no-build) allow_build=false ;;
    *) printf 'Usage: %s [--no-build]\n' "$0" >&2; exit 2 ;;
esac

cd "$project_dir"
settings="$(docker compose config --format json | python3 -c '
import json
import sys

env = (json.load(sys.stdin)["services"]["quantmind"].get("environment") or {})
print(str(env.get("PANDAS_BACKTEST_ENABLED", "true")).strip().lower())
print(env.get("STRATEGY_RUNTIME_IMAGE") or "quantmind-sandbox:latest")
')"
enabled="${settings%%$'\n'*}"
image="${settings#*$'\n'}"
case "$enabled" in
    1|true|yes|on) ;;
    *) printf '[strategy-sandbox] Pandas 回测已禁用，跳过镜像检查\n'; exit 0 ;;
esac

if ! docker image inspect -- "$image" >/dev/null 2>&1; then
    if [[ "$image" != "$default_image" ]] || ! $allow_build; then
        printf '[strategy-sandbox] 缺少镜像 %s。请先导入此镜像，再重新部署。\n' "$image" >&2
        exit 1
    fi
    printf '[strategy-sandbox] 构建缺失的默认镜像 %s\n' "$default_image"
    PIP_INDEX_URL="${QUANTMIND_PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}" \
        PIP_FALLBACK_INDEX_URL="${QUANTMIND_PIP_FALLBACK_INDEX_URL:-https://mirrors.aliyun.com/pypi/simple/}" \
        docker build --build-arg PIP_INDEX_URL --build-arg PIP_FALLBACK_INDEX_URL \
            --tag "$default_image" --file docker/Dockerfile.sandbox .
fi

if ! docker run --rm --pull never --network none --entrypoint python "$image" \
    -I -c 'import pandas, pyarrow, duckdb, pydantic, redis, sqlalchemy'; then
    printf '[strategy-sandbox] 镜像 %s 无法运行 Pandas 回测依赖。请重新构建或导入可用镜像。\n' "$image" >&2
    exit 1
fi
printf '[strategy-sandbox] 镜像 %s 可用\n' "$image"
