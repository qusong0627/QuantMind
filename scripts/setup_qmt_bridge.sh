#!/usr/bin/env bash
# ============================================================================
# QMT 实盘桥 · 平台侧一键配置 / 自检
#
# 目标：新用户不用手找 Redis、手配白名单、手动导包。一条命令完成：
#   1) 探测宿主 LAN IP，写 .env（REDIS_LAN_* / QMT_EXEC_*）
#   2) 启动 compose profile qmt-bridge 的 redis-lan-bridge（Windows → 平台 Redis）
#   3) 校验 LAN IP:6379 已监听
#   4) 从容器导出开箱包 dist/qmt-bridge-kit.zip（账号/Redis 已预填）
#
# 用法：
#   bash scripts/setup_qmt_bridge.sh --account 88888888 \
#       --windows-ip 192.168.1.100 [--type STOCK|CREDIT] [--host-ip 192.168.1.10]
#
#   bash scripts/setup_qmt_bridge.sh --check     # 只体检，不写配置、不启动
#
# 选项：
#   --account <资金账号>     QMT 登录的资金账号（必填，--check 可省）
#   --type STOCK|CREDIT      账号类型（默认 STOCK；信用账户必须 CREDIT）
#   --windows-ip <ip[,ip]>   Windows QMT 机器 IP（写入 Redis 白名单）
#   --host-ip <ip>           宿主 LAN IP（默认自动探测）
#   --redis-port <port>      平台 Redis 端口（默认 6379）
#   --redis-db <db>          平台 Redis 库（默认 5）
#   --redis-password <pwd>   桥 Redis 密码（默认空）
#   --allow-orders           开箱包 rpc_allow_order_methods=True（默认 False，先验只读）
#   --no-start               只写配置 + 导包，不启动 redis-lan-bridge
#   --check                  只体检（监听 / qmt/health / 配置现状）
#
# 前置：当前用户在 docker 组（`docker info` 可用）；QMT 与平台在同一局域网。
# ============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
ENV_FILE="${ROOT}/.env"
COMPOSE_PROFILE="qmt-bridge"
BRIDGE_SERVICE="redis-lan-bridge"
BRIDGE_CONTAINER="quantmind-redis-lan-bridge"
QMT_CONTAINER="quantmind"

ACCOUNT=""
ACCOUNT_TYPE="STOCK"
WINDOWS_IP=""
HOST_IP=""
REDIS_PORT="6379"
REDIS_DB="5"
REDIS_PASSWORD=""
ALLOW_ORDERS=0
NO_START=0
CHECK_ONLY=0

log()  { printf '\033[36m[setup-qmt]\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m[ok]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[warn]\033[0m %s\n' "$*"; }
fail() { printf '\033[31m[fail]\033[0m %s\n' "$*" >&2; exit 1; }

usage() { sed -n '2,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        --account)        ACCOUNT="${2:-}"; shift 2 ;;
        --type)           ACCOUNT_TYPE="${2:-}"; shift 2 ;;
        --windows-ip)     WINDOWS_IP="${2:-}"; shift 2 ;;
        --host-ip)        HOST_IP="${2:-}"; shift 2 ;;
        --redis-port)     REDIS_PORT="${2:-}"; shift 2 ;;
        --redis-db)       REDIS_DB="${2:-}"; shift 2 ;;
        --redis-password) REDIS_PASSWORD="${2:-}"; shift 2 ;;
        --allow-orders)   ALLOW_ORDERS=1; shift ;;
        --no-start)       NO_START=1; shift ;;
        --check)          CHECK_ONLY=1; shift ;;
        -h|--help)        usage; exit 0 ;;
        *)                fail "未知参数：$1（--help 查看用法）" ;;
    esac
done

ACCOUNT_TYPE="$(printf '%s' "$ACCOUNT_TYPE" | tr '[:lower:]' '[:upper:]')"
case "$ACCOUNT_TYPE" in
    STOCK|CREDIT) ;;
    *) fail "--type 只能 STOCK 或 CREDIT（收到 $ACCOUNT_TYPE）" ;;
esac

detect_host_ip() {
    local ip=""
    if command -v ip >/dev/null 2>&1; then
        ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
    fi
    if [ -z "$ip" ] && command -v hostname >/dev/null 2>&1; then
        ip="$(hostname -I 2>/dev/null | tr ' ' '\n' | awk '$0 ~ /^(10|192\.168)\./ {print; exit}')"
    fi
    printf '%s' "$ip"
}

[ -n "$HOST_IP" ] || HOST_IP="$(detect_host_ip)"
[ -n "$HOST_IP" ] || fail "无法自动探测宿主 LAN IP，请显式传 --host-ip <ip>"

env_get() {
    local key="$1"
    [ -f "$ENV_FILE" ] || return 0
    awk -v k="$key" 'index($0,k"=")==1 {v=substr($0,length(k)+2)} END{if(v!="") print v}' "$ENV_FILE"
}

env_set() {
    local key="$1" val="$2" tmp
    [ -f "$ENV_FILE" ] || fail "找不到 $ENV_FILE"
    tmp="$(mktemp "${ENV_FILE}.tmp.XXXXXX")"
    awk -v k="$key" -v v="$val" '
        BEGIN { done = 0 }
        index($0, k "=") == 1 {
            if (!done) { print k "=" v; done = 1 }
            next
        }
        { print }
        END { if (!done) print k "=" v }
    ' "$ENV_FILE" > "$tmp"
    mv "$tmp" "$ENV_FILE"
}

port_listening() {
    local ip="$1" port="$2"
    if command -v ss >/dev/null 2>&1; then
        if ss -ltn 2>/dev/null | grep -q "${ip}:${port}"; then
            return 0
        fi
        return 1
    fi
    timeout 2 bash -c "exec 3<>/dev/tcp/${ip}/${port}" 2>/dev/null
}

check_bridge_health() {
    local url token body
    url="$(env_get TDX_BRIDGE_URL)"
    token="$(env_get TDX_BRIDGE_TOKEN)"
    if [ -z "$url" ]; then
        warn "未配置 TDX_BRIDGE_URL，跳过 QMT 桥 /qmt/health 检查"
        return 0
    fi
    body="$(curl -s -m 8 -H "Authorization: Bearer ${token}" "${url%/}/api/v1/qmt/health" 2>/dev/null || true)"
    if [ -z "$body" ]; then
        warn "QMT 桥 /qmt/health 无响应（Windows 伴生桥未启动或地址/token 不对）"
        return 1
    fi
    if printf '%s' "$body" | grep -q '"online": *true'; then
        ok "QMT 伴生桥 online=true"
        if printf '%s' "$body" | grep -q '"strategy_state": *"ok"'; then
            ok "QMT 策略 strategy_state=ok"
        else
            warn "QMT 策略 strategy_state 非 ok（检查 QMT 策略编辑器是否运行 BIGQMT_REDIS_DRYRUN.py）"
        fi
        return 0
    fi
    warn "QMT 伴生桥 online=false"
    return 1
}

run_check() {
    local failures=0
    log "配置自检（${ENV_FILE}）"
    log "宿主 LAN IP: ${HOST_IP}；QMT Redis: ${HOST_IP}:${REDIS_PORT}/db${REDIS_DB}"
    log "REDIS_LAN_BIND_IPS=$(env_get REDIS_LAN_BIND_IPS)"
    log "REDIS_LAN_ALLOW=$(env_get REDIS_LAN_ALLOW)"
    log "QMT_EXEC_ACCOUNT_ID=$(env_get QMT_EXEC_ACCOUNT_ID)"
    log "QMT_EXEC_ACCOUNT_TYPE=$(env_get QMT_EXEC_ACCOUNT_TYPE)"

    if port_listening "$HOST_IP" "$REDIS_PORT"; then
        ok "LAN 转发桥已监听 ${HOST_IP}:${REDIS_PORT}"
    else
        warn "LAN 转发桥未监听 ${HOST_IP}:${REDIS_PORT}（docker compose --profile ${COMPOSE_PROFILE} up -d ${BRIDGE_SERVICE}）"
        failures=$((failures + 1))
    fi
    if port_listening "$HOST_IP" 6380; then
        ok "LAN 转发桥已监听 ${HOST_IP}:6380"
    else
        warn "LAN 转发桥未监听 ${HOST_IP}:6380（端口 6380 也建议开，兼容旧配置）"
    fi
    check_bridge_health || failures=$((failures + 1))

    log "Windows 侧确认：BIGQMT_ACCOUNT_ID=$(env_get QMT_EXEC_ACCOUNT_ID)，"
    log "  BIGQMT_REDIS_CONFIG host=${HOST_IP} port=${REDIS_PORT} db=${REDIS_DB}，"
    log "  并在 QMT 策略编辑器加载运行 BIGQMT_REDIS_DRYRUN.py。"
    if [ "$failures" -gt 0 ]; then
        fail "自检发现 ${failures} 项未通过（见上）"
    fi
    ok "自检通过"
}

if [ "$CHECK_ONLY" = "1" ]; then
    run_check
    exit 0
fi

[ -n "$ACCOUNT" ] || fail "缺少 --account <QMT 资金账号>（--check 模式可省略）"
[ -n "$WINDOWS_IP" ] || fail "缺少 --windows-ip <Windows QMT 机器 IP>（Redis 白名单必须显式放行）"

case "$ACCOUNT" in
    *[!0-9A-Za-z_-]*) fail "--account 含非法字符：$ACCOUNT" ;;
esac

command -v docker >/dev/null 2>&1 || fail "找不到 docker（先安装 Docker / 加入 docker 组）"
docker info >/dev/null 2>&1 || fail "docker 不可用：把当前用户加入 docker 组后重新登录（sudo usermod -aG docker $USER）"

# 白名单 = 宿主自身 + Windows 机（去重、去空白）
ALLOW_LIST="$HOST_IP,${WINDOWS_IP}"
ALLOW_LIST="$(printf '%s' "$ALLOW_LIST" | tr ',' '\n' | sed 's/^ *//;s/ *$//' | awk 'NF && !seen[$0]++' | paste -sd, -)"

log "写入 ${ENV_FILE}（原文件先备份）"
cp -a "$ENV_FILE" "${ENV_FILE}.bak.$(date '+%Y%m%d-%H%M%S')"
env_set REDIS_LAN_BIND_IPS "$HOST_IP"
env_set REDIS_LAN_BIND_PORTS "6379,6380"
env_set REDIS_LAN_ALLOW "$ALLOW_LIST"
env_set QMT_EXEC_REDIS_HOST "redis"
env_set QMT_EXEC_REDIS_PORT "6379"
env_set QMT_EXEC_REDIS_DB "5"
env_set QMT_EXEC_ACCOUNT_ID "$ACCOUNT"
env_set QMT_EXEC_ACCOUNT_TYPE "$ACCOUNT_TYPE"
ok "配置已写入（LAN ${HOST_IP}，白名单 ${ALLOW_LIST}，账号 ${ACCOUNT}/${ACCOUNT_TYPE}）"

if [ "$NO_START" != "1" ]; then
    log "启动 ${BRIDGE_CONTAINER}（compose profile ${COMPOSE_PROFILE}）"
    docker compose --profile "$COMPOSE_PROFILE" up -d "$BRIDGE_SERVICE"

    for _ in $(seq 1 30); do
        if port_listening "$HOST_IP" "$REDIS_PORT"; then
            break
        fi
        sleep 1
    done
    port_listening "$HOST_IP" "$REDIS_PORT" \
        || fail "LAN 转发桥未监听 ${HOST_IP}:${REDIS_PORT}——检查 ${HOST_IP} 是否为宿主网卡 IP、REDIS_LAN_ALLOW 与端口占用（docker logs ${BRIDGE_CONTAINER}）"
    ok "LAN 转发桥已监听 ${HOST_IP}:${REDIS_PORT}"
fi

log "导出 QMT 开箱包（账号/Redis 已预填）"
KIT_ARGS=(--out /app/dist/qmt-bridge-kit --account "$ACCOUNT" --account-type "$ACCOUNT_TYPE"
          --redis-host "$HOST_IP" --redis-port "$REDIS_PORT" --redis-db "$REDIS_DB"
          --redis-password "$REDIS_PASSWORD" --force)
if [ "$ALLOW_ORDERS" = "1" ]; then
    KIT_ARGS+=(--allow-orders)
fi
docker exec "$QMT_CONTAINER" python3 backend/scripts/export_qmt_bridge_kit.py "${KIT_ARGS[@]}"
mkdir -p "${ROOT}/dist"
docker cp "${QMT_CONTAINER}:/app/dist/qmt-bridge-kit.zip" "${ROOT}/dist/qmt-bridge-kit.zip" >/dev/null
ok "开箱包：${ROOT}/dist/qmt-bridge-kit.zip"

cat <<EOF

============================================================================
下一步（Windows QMT 交易机）：
  1. 把 dist/qmt-bridge-kit.zip 解压，把里面的文件拷到 QMT 的 python 目录；
  2. 打开 bigqmt_signal_trader_local_config.py 核对：
       BIGQMT_ACCOUNT_ID   = "${ACCOUNT}"
       BIGQMT_ACCOUNT_TYPE = "${ACCOUNT_TYPE}"
       BIGQMT_REDIS_CONFIG = host="${HOST_IP}" port=${REDIS_PORT} db=${REDIS_DB}
  3. 在 QMT 策略编辑器里加载运行 BIGQMT_REDIS_DRYRUN.py（不是 python.exe 直接跑）；
  4. 启动成功的面板应出现：[bigqmt_rpc] started channel=bigqmt:rpc:req:${ACCOUNT}
     与 [bigqmt_signal_trader] init ok。
  5. 平台「券商接入 → 大 QMT」填资金账号/类型并启用保存。

验收：
  bash scripts/setup_qmt_bridge.sh --check
  # 账户同步、委托查询走平台页面；实盘执行前先做一笔小额真单探针。
============================================================================
EOF
