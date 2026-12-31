#!/usr/bin/env bash
# Exercise the public API, Redis broker, Celery worker and PostgreSQL in isolation.
set -euo pipefail

if [[ $# != 2 ]]; then
    printf 'Usage: %s <QuantDB root> <new report directory>\n' "$0" >&2
    exit 2
fi

export QM_AUDIT_REPO
QM_AUDIT_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export QM_AUDIT_QUANTDB
QM_AUDIT_QUANTDB="$(realpath -e "$1")"
test -d "$QM_AUDIT_QUANTDB/1_kline_data"
test -d "$QM_AUDIT_QUANTDB/6_ml_datasets/features_daily"
mkdir -- "$2"
export QM_AUDIT_OUTPUT
QM_AUDIT_OUTPUT="$(realpath -e "$2")"
export QM_AUDIT_STAGE
QM_AUDIT_STAGE="$(mktemp -d /tmp/quantmind-topk-audit.XXXXXXXX)"
export QM_AUDIT_SECRET
QM_AUDIT_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
project="qm-topk-audit-${QM_AUDIT_STAGE##*.}"
project="${project,,}"
compose=(docker compose -p "$project" --env-file /dev/null
    -f "$QM_AUDIT_REPO/backend/tests/verification/topk-audit.compose.yml")

cleanup() {
    local result=$?
    if (( result != 0 )); then
        "${compose[@]}" logs --no-color >"$QM_AUDIT_OUTPUT/compose.log" 2>&1 || true
        printf '验收失败，日志 %s/compose.log\n' "$QM_AUDIT_OUTPUT" >&2
    fi
    if "${compose[@]}" down --volumes --remove-orphans; then
        rm -r -- "$QM_AUDIT_STAGE"
    else
        printf '隔离环境清理失败，项目 %s，临时目录 %s\n' "$project" "$QM_AUDIT_STAGE" >&2
        result=1
    fi
    exit "$result"
}
trap cleanup EXIT

mkdir "$QM_AUDIT_STAGE/db" "$QM_AUDIT_STAGE/public"
ln -s "$QM_AUDIT_QUANTDB" "$QM_AUDIT_STAGE/public/quantdb"
chmod o+x "$QM_AUDIT_STAGE"

for image in "${QM_AUDIT_IMAGE:-quantmind-oss:latest}" \
    "${QM_AUDIT_SANDBOX_IMAGE:-quantmind-sandbox:latest}" postgres:15-alpine redis:7-alpine; do
    if ! docker image inspect -- "$image" >/dev/null 2>&1; then
        printf '验收需要本机镜像 %s\n' "$image" >&2
        exit 1
    fi
done

audit=(python -m backend.tests.verification.quantdb_topk_reconciliation)
"${compose[@]}" run --rm --no-deps audit "${audit[@]}" prepare
"${compose[@]}" up -d --wait --wait-timeout 90 db redis
# Match main_oss.py bootstrap. Some unrelated ALTERs depend on runtime-created tables.
"${compose[@]}" exec -T db sh -ec '
    PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" \
        -d "$POSTGRES_DB" -v ON_ERROR_STOP=0 --quiet -f /audit-init.sql
' >"$QM_AUDIT_OUTPUT/database-init.log" 2>&1
"${compose[@]}" run --rm --no-deps audit \
    python -m backend.services.engine.qlib_app.resource_budget initialize --legacy-drained
"${compose[@]}" up -d --wait --wait-timeout 120 engine worker
"${compose[@]}" run --rm --no-deps audit "${audit[@]}" run
