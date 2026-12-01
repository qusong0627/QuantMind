#!/usr/bin/env bash
# QuantMind 完整在线部署（从 CDN 下载「完整业务数据 + 预训练模型 + 镜像包」并一键部署）
#
# 默认 CDN 地址：
#   https://www.quantmindai.cn/downloads
# 可用 QUANTMIND_OFFLINE_BASE_URL 覆盖默认地址。
# 可选环境变量：
#   QUANTMIND_MANIFEST_SHA256  SHA256SUMS 清单的 SHA-256（可选）
#   QUANTMIND_DOCKER_MIRROR  Docker 镜像加速地址
#   QUANTMIND_REPO_URL    代码仓库地址（默认自建 Gitea）
#   QUANTMIND_REF         要部署的 Git 分支或 tag（默认 master）
#   QUANTMIND_REPLACE_QLIB=true       覆盖已有 Qlib 数据 data/qlib/cn_data（谨慎）
#   QUANTMIND_REPLACE_DATABASE=true   覆盖已有 PostgreSQL 业务数据（谨慎）
#   QUANTMIND_REPLACE_QWENPAW_DATA=true 覆盖已有 QwenPaw 持久化数据（谨慎）
#   QUANTMIND_REBUILD_IMAGE=true 无条件基于最新代码重建 quantmind 镜像。
#     默认（不设）走「依赖指纹闸门」自动决策：代码 requirements 指纹与镜像
#     Label qm.req.sha 一致 → 复用成品镜像（秒级启动）；不一致或镜像无指纹 →
#     自动重建对齐依赖，避免旧镜像缺新依赖导致运行时崩溃。
#   QUANTMIND_COMPOSE_OVERLAY  已验证 docker-compose.yml 的本地路径（可选）
#   QUANTMIND_DEPLOY_OVERLAY_DIR  受控 Dockerfile 覆盖目录（可选）
#   QUANTMIND_BIND_MOUNTS=true 应急回退 bind-mount 模式（P2-6：默认走
#     docker-compose.prod.yml 不可变发布）。离线包内的 quantmind-oss 镜像必须与
#     随包代码同 commit 出片（qm.git.commit == 检出 HEAD），否则会强制重建对齐。

set -euo pipefail

PROJECT_DIR="${QUANTMIND_PROJECT_DIR:-/opt/quantmind}"
DOWNLOAD_DIR="${QUANTMIND_DOWNLOAD_DIR:-/opt/quantmind-downloads}"
STAGING_DIR="${QUANTMIND_STAGING_DIR:-/opt/quantmind-staging}"
REPO_URL="${QUANTMIND_REPO_URL:-https://quantmindai.cn/gitea/qusong0627/QuantMind.git}"
REF="${QUANTMIND_REF:-master}"
COMPOSE_OVERLAY="${QUANTMIND_COMPOSE_OVERLAY:-}"
DEPLOY_OVERLAY_DIR="${QUANTMIND_DEPLOY_OVERLAY_DIR:-}"
OFFLINE_BASE_URL="${QUANTMIND_OFFLINE_BASE_URL:-https://www.quantmindai.cn/downloads}"
OFFLINE_BASE_URL="${OFFLINE_BASE_URL%/}"
MANIFEST_SHA256="${QUANTMIND_MANIFEST_SHA256:-}"
DOCKER_MIRROR="${QUANTMIND_DOCKER_MIRROR:-https://vmx3wfa8ih592aat3z.xuanyuan.run}"
PACKAGE_DIR="$DOWNLOAD_DIR/quantmind-offline"

log() { printf '[full-deploy] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

require_root() { [[ ${EUID} -eq 0 ]] || die '请使用 sudo bash deploy/full-deploy.sh'; }
require_ubuntu() {
    . /etc/os-release
    [[ ${ID:-} == ubuntu ]] || die '仅支持 Ubuntu'
}
require_url() { [[ -n "$1" ]] || die "缺少环境变量 $2"; }

download() {
    local url="$1" destination="$2" expected_sha="${3:-}"
    mkdir -p "$(dirname "$destination")"

    # 已下载且校验通过的包直接复用，避免重跑时 curl -C - 对完整文件
    # 返回 HTTP 416，也避免重复下载数 GB 的镜像包。
    if [[ -n "$expected_sha" && -f "$destination" ]] \
        && echo "${expected_sha}  ${destination}" | sha256sum --check --status; then
        log "复用已校验下载包: $(basename "$destination")"
        return 0
    fi
    log "下载 $(basename "$destination")"
    curl --fail --location --continue-at - --retry 3 --retry-delay 3 \
        "$url" -o "$destination"
    [[ -s "$destination" ]] || die "下载结果为空: $destination"
    if [[ -n "$expected_sha" ]]; then
        echo "${expected_sha}  ${destination}" | sha256sum --check --status \
            || die "SHA-256 校验失败: $destination"
    fi
}

download_offline_package() {
    log '步骤 3/8：从 CDN 下载离线包与校验清单'
    mkdir -p "$PACKAGE_DIR"
    download "$OFFLINE_BASE_URL/SHA256SUMS" "$PACKAGE_DIR/SHA256SUMS" \
        "$MANIFEST_SHA256"

    local file
    for file in \
        images.tar.zst data-system.tar.zst postgres-all.sql.zst \
        images.list README.txt; do
        grep -Eq "^[0-9a-f]{64}  ${file}$" "$PACKAGE_DIR/SHA256SUMS" \
            || die "离线包校验清单缺少: $file"
        download "$OFFLINE_BASE_URL/$file" "$PACKAGE_DIR/$file" \
            "$(awk -v name="$file" '$2 == name { print $1 }' "$PACKAGE_DIR/SHA256SUMS")"
    done
    # QwenPaw 卷为可选工件：业务内容只在 data 卷（技能池/工作区）；
    # secrets/backups/shared 通常为空，部署时按需创建空卷即可。
    for file in \
        quantmind_qwenpaw-data.tar.zst quantmind_qwenpaw-secrets.tar.zst \
        quantmind_qwenpaw-backups.tar.zst quantmind_qwenpaw-shared.tar.zst; do
        if grep -Eq "^[0-9a-f]{64}  ${file}$" "$PACKAGE_DIR/SHA256SUMS"; then
            download "$OFFLINE_BASE_URL/$file" "$PACKAGE_DIR/$file" \
                "$(awk -v name="$file" '$2 == name { print $1 }' "$PACKAGE_DIR/SHA256SUMS")"
        fi
    done
    (cd "$PACKAGE_DIR" && sha256sum --check --status SHA256SUMS) \
        || die '离线包 SHA-256 校验失败'
}

install_runtime() {
    log '步骤 1/8：更新系统并安装依赖'
    apt-get update -y
    DEBIAN_FRONTEND=noninteractive apt-get install -y \
        ca-certificates curl git gnupg lsb-release zstd \
        python3-pip python3-pandas

    # 数据分析与 parquet 读取依赖：
    #   - python3-pandas 已通过 apt 安装（读 parquet 还需 pyarrow 引擎）
    #   - duckdb 用于直接查询 quantdb 的海量 parquet 数据
    #   - pyarrow 补齐 pandas 的 parquet 引擎
    # 离线环境可能无 PyPI 访问，安装失败仅告警，不中断整体部署。
    if [[ ${QUANTMIND_SKIP_ANALYSIS_TOOLS:-false} != true ]]; then
        log '步骤 1/8：安装 parquet 分析工具（pandas/duckdb/pyarrow）'
        python3 -m pip install --break-system-packages duckdb pyarrow \
            || python3 -m pip install duckdb pyarrow --user \
            || log '警告：parquet 分析工具安装失败（可能无外网），已跳过'
    fi

    log '步骤 2/8：安装 Docker 和 Docker Compose'
    if ! command -v docker >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io
    fi
    if ! docker compose version >/dev/null 2>&1; then
        # Ubuntu 源在不同版本中使用过两个包名。
        DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose-plugin 2>/dev/null \
            || DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose-v2
    fi
    systemctl enable --now docker
    docker compose version >/dev/null || die 'Docker Compose 不可用'

    configure_docker_mirror
}

configure_docker_mirror() {
    log "配置 Docker 镜像加速: $DOCKER_MIRROR"
    DOCKER_MIRROR="$DOCKER_MIRROR" python3 - <<'PY'
import json
import os
from pathlib import Path

path = Path("/etc/docker/daemon.json")
try:
    config = json.loads(path.read_text()) if path.exists() else {}
except json.JSONDecodeError as exc:
    raise SystemExit(f"Docker 配置文件格式错误: {exc}")

mirror = os.environ["DOCKER_MIRROR"]
mirrors = [mirror] + [item for item in config.get("registry-mirrors", []) if item != mirror]
config["registry-mirrors"] = mirrors
path.parent.mkdir(parents=True, exist_ok=True)
temporary = path.with_suffix(".json.quantmind-tmp")
temporary.write_text(json.dumps(config, indent=2) + "\n")
temporary.replace(path)
PY
    systemctl restart docker
}

# ── quantmind-oss 依赖指纹闸门 ────────────────────────────────────────────
# 目的：在「部署速度」与「代码/依赖新鲜度」之间取得平衡。
#   - 镜像构建时把 requirements.txt/production.txt/ai.txt + Dockerfile.oss
#     的内容哈希写入 LABEL qm.req.sha（见 docker/Dockerfile.oss 的 QM_REQ_SHA，
#     由 deploy/req-fingerprint.sh 计算）。
#   - build_and_start（步骤 8，代码已 checkout）比对「代码算出的期望指纹」与
#     「镜像自带指纹」：
#       一致   → 依赖未变，复用成品镜像（秒级启动，覆盖绝大多数「纯代码更新」）。
#       不一致 → 代码依赖已变（如新增 QMT）而镜像过期，强制重建对齐，
#                杜绝「新代码 bind-mount + 旧镜像缺依赖」在运行时 import 崩溃。
#   - 业务代码走 bind mount，纯代码更新永远不触发重建；只有 requirements/Dockerfile 变才重建。
# 注意：步骤 4 的镜像导入只负责「让镜像存在」，最终是否复用/重建统一由此处（步骤 8）决定，
#       所以步骤 4 即便复用了旧镜像也不会带病上线——步骤 8 会拦截。
requirements_fingerprint() {
    # 唯一实现在 deploy/req-fingerprint.sh（与打包/update/deploy 共用，避免口径漂移）。
    # checkout 的是无此 helper 的旧 REF 时返回空 → 调用方降级为「复用现有镜像 + 警告」。
    local helper="$PROJECT_DIR/deploy/req-fingerprint.sh"
    if [[ -f "$helper" ]]; then
        bash "$helper" "$PROJECT_DIR" 2>/dev/null || true
    fi
}

# 读取已存在镜像的依赖指纹；无该镜像返回 notloaded，有镜像无 Label 返回 none。
image_req_sha() {
    local image="$1"
    if ! docker image inspect "$image" >/dev/null 2>&1; then
        printf 'notloaded'
        return 0
    fi
    local sha
    sha="$(docker image inspect "$image" \
        --format '{{ index .Config.Labels "qm.req.sha" }}' 2>/dev/null || true)"
    case "$sha" in
        ""|none|"<no value>") printf 'none' ;;
        *) printf '%s' "$sha" ;;
    esac
}

import_images() {
    local archive="$PACKAGE_DIR/images.tar.zst"
    log '步骤 4/8：解压并导入 Docker 镜像'
    zstd --test --quiet "$archive" || die '镜像包 zstd 校验失败'

    local image
    local images_ready=true
    # 前端 nginx 镜像 quantmind-web:latest 也应打进离线包；缺失时 build_and_start
    # 会尝试本地构建（需要 node 基础镜像与 npm 网络），纯离线机请补进 images.tar.zst。
    for image in \
        quantmind-oss:latest \
        quantmind-web:latest \
        quantmind-data-gateway:latest \
        postgres:15-alpine redis:7-alpine \
        lcomplete/huntly:latest quantmind-dsh:latest \
        ghcr.io/gnzsnz/ib-gateway:latest \
        python:3.10-slim-bookworm; do
        if ! docker image inspect "$image" >/dev/null 2>&1; then
            images_ready=false
            break
        fi
    done
    # 镜像齐全即跳过导入（提速）。quantmind-oss 是否为最新依赖由步骤 8 指纹闸门裁决，
    # 此处复用旧镜像不会导致带病上线。
    if $images_ready; then
        log '复用已导入的 Docker 镜像（quantmind-oss 新鲜度将于步骤 8 依代码指纹校验）'
        return 0
    fi

    # 流式导入，不产生同等大小的中间 .tar 文件。
    zstd --decompress --stdout "$archive" | docker load

    for image in \
        quantmind-oss:latest \
        quantmind-data-gateway:latest \
        postgres:15-alpine redis:7-alpine \
        lcomplete/huntly:latest \
        ghcr.io/gnzsnz/ib-gateway:latest \
        python:3.10-slim-bookworm; do
        docker image inspect "$image" >/dev/null 2>&1 \
            || die "离线镜像包未包含必需镜像: $image"
    done

    # quantmind-dsh（QuantBot 默认后端）：离线包管线加入该镜像前的过渡——允许缺失，
    # 本地构建兜底（需网络；构建源见 repo docker/Dockerfile.dsh）。
    if ! docker image inspect quantmind-dsh:latest >/dev/null 2>&1; then
        log '警告：离线镜像包未包含 quantmind-dsh:latest，尝试本地构建（需网络）'
        docker compose -f "$PROJECT_DIR/docker-compose.yml" build dsh \
            || die 'quantmind-dsh 镜像缺失且本地构建失败：请更新离线包或排查构建'
    fi
}

restore_payload_data() {
    local archive="$PACKAGE_DIR/data-system.tar.zst"
    rm -rf "$STAGING_DIR"
    mkdir -p "$STAGING_DIR"

    log '步骤 6/8：恢复业务数据、模型与 Qlib 数据'
    zstd --test --quiet "$archive" || die '业务数据包 zstd 校验失败'
    zstd --decompress --stdout "$archive" | tar --extract --file - --directory "$STAGING_DIR"
    [[ -f "$STAGING_DIR/db/qlib_data/calendars/day.txt" ]] \
        || die '业务数据包结构异常：缺少 db/qlib_data/calendars/day.txt'
}

has_qlib_features() {
    local qlib_dir="$1"
    [[ -f "$qlib_dir/calendars/day.txt" && -d "$qlib_dir/features" ]] \
        && find "$qlib_dir/features" -type f -print -quit 2>/dev/null | grep -q .
}

checkout_code() {
    log '步骤 5/8：下载最新代码'
    # 目录已存在但非 Git 仓库：若是空目录允许 clone（git clone 支持空目标，
    # 常见于上次安装残留的空 /opt/quantmind）；非空则拒绝，避免覆盖已有数据。
    if [[ -e "$PROJECT_DIR" && ! -d "$PROJECT_DIR/.git" ]]; then
        if [[ -n "$(ls -A "$PROJECT_DIR" 2>/dev/null)" ]]; then
            die "部署目录已存在且不是 Git 仓库（非空）: $PROJECT_DIR"
        fi
    fi
    if [[ -d "$PROJECT_DIR/.git" ]]; then
        git -C "$PROJECT_DIR" fetch origin "$REF"
        git -C "$PROJECT_DIR" checkout --detach "origin/$REF" 2>/dev/null \
            || git -C "$PROJECT_DIR" checkout --detach "$REF"
    else
        git clone --branch "$REF" --depth 1 "$REPO_URL" "$PROJECT_DIR"
    fi

    # 发布分支尚未合并部署修复时，允许由受控的本地文件覆盖 Compose。
    # 该入口只覆盖此单一文件，避免把服务器上的任意目录复制进代码仓库。
    if [[ -n "$COMPOSE_OVERLAY" ]]; then
        [[ -f "$COMPOSE_OVERLAY" ]] || die "Compose 覆盖文件不存在: $COMPOSE_OVERLAY"
        cp "$COMPOSE_OVERLAY" "$PROJECT_DIR/docker-compose.yml"
        log "已应用 Compose 覆盖文件"
    fi
    if [[ -n "$DEPLOY_OVERLAY_DIR" ]]; then
        [[ -d "$DEPLOY_OVERLAY_DIR" ]] || die "部署覆盖目录不存在: $DEPLOY_OVERLAY_DIR"
        local relative_path
        for relative_path in \
            docker/Dockerfile.oss \
            docker/Dockerfile.web \
            docker/Dockerfile.data-gateway; do
            if [[ -f "$DEPLOY_OVERLAY_DIR/$relative_path" ]]; then
                install -D -m 0644 "$DEPLOY_OVERLAY_DIR/$relative_path" \
                    "$PROJECT_DIR/$relative_path"
            fi
        done
        log "已应用 Dockerfile 覆盖层"
    fi

}

install_payload_data() {
    for directory in data models; do
        [[ -d "$STAGING_DIR/$directory" ]] || die "业务数据包缺少: $directory"
        if [[ -e "$PROJECT_DIR/$directory" ]] \
            && [[ ${QUANTMIND_REPLACE_BUSINESS_DATA:-false} != true ]]; then
            log "检测到已有 $directory，保留现有数据"
        else
            rm -rf "$PROJECT_DIR/$directory"
            mv "$STAGING_DIR/$directory" "$PROJECT_DIR/$directory"
        fi
    done

    # Qlib A 股缓存统一放在规范目录 data/qlib/cn_data（容器内 /data/qlib/cn_data，
    # 与 backend/shared/qlib_paths.py 及前端 marketConfig 一致）。
    # 旧版部署包/旧脚本可能落在 db/qlib_data，检测到有效数据时自动迁移，
    # 避免「夜间同步写 A 目录、AI-IDE 读 B 目录」导致 Qlib 数据目录不存在。
    local qlib_target="$PROJECT_DIR/data/qlib/cn_data"
    local qlib_legacy="$PROJECT_DIR/db/qlib_data"
    if has_qlib_features "$qlib_target" \
        && [[ ${QUANTMIND_REPLACE_QLIB:-false} != true ]]; then
        log "检测到有效 Qlib 数据，复用现有目录: $qlib_target"
    elif has_qlib_features "$qlib_legacy" \
        && [[ ${QUANTMIND_REPLACE_QLIB:-false} != true ]]; then
        log "检测到旧位置 Qlib 数据，迁移到规范目录: $qlib_legacy -> $qlib_target"
        mkdir -p "$PROJECT_DIR/data/qlib"
        rm -rf "$qlib_target"
        mv "$qlib_legacy" "$qlib_target"
    else
        rm -rf "$qlib_target"
        mkdir -p "$PROJECT_DIR/data/qlib"
        mv "$STAGING_DIR/db/qlib_data" "$qlib_target"
    fi
    rm -rf "$STAGING_DIR"
}

restore_database() {
    local archive="$PACKAGE_DIR/postgres-all.sql.zst"
    log '步骤 7/8：恢复 PostgreSQL 业务数据'
    cd "$PROJECT_DIR"
    docker compose up -d db
    # 就绪检测（放宽窗口以覆盖首次 initdb / 冷启动还原大库，最多 60×3s=180s）。
    # pg_isready 早于 PG 可接受连接即返回非 0；用 -h localhost 规避 socket 路径差异。
    local attempt=0 ready=0
    while (( attempt < 60 )); do
        if docker exec quantmind-db sh -lc \
            'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB" -h localhost' >/dev/null 2>&1; then
            ready=1
            break
        fi
        attempt=$((attempt + 1))
        sleep 3
    done
    if [[ "$ready" != 1 ]]; then
        log "PostgreSQL 在 ${attempt}s 内未就绪，输出容器日志以定位根因："
        docker logs --tail 100 quantmind-db 2>&1 || true
        die 'PostgreSQL 未在规定时间内就绪（详见上方容器日志）'
    fi

    local table_count
    table_count="$(docker exec quantmind-db sh -lc \
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT count(*) FROM pg_tables WHERE schemaname = '\''public'\''"')"
    if [[ "$table_count" != 0 && ${QUANTMIND_REPLACE_DATABASE:-false} != true ]]; then
        log "检测到已有 PostgreSQL 数据（$table_count 张表），保留现有数据"
        return 0
    fi
    zstd --decompress --stdout "$archive" \
        | docker exec -i quantmind-db sh -lc 'psql -U "$POSTGRES_USER"'
}

restore_qwenpaw_volumes() {
    local volume file
    for volume in data secrets backups shared; do
        file="$PACKAGE_DIR/quantmind_qwenpaw-$volume.tar.zst"
        docker volume create "quantmind_qwenpaw-$volume" >/dev/null
        # 离线包未提供该卷工件时创建空卷即可（secrets 由用户部署后自行配置，
        # backups/shared 为运行时产物；业务内容只在 data 卷）。
        if [[ ! -f "$file" ]]; then
            log "离线包未包含 $volume 卷，使用空卷"
            continue
        fi
        if docker run --rm -v "quantmind_qwenpaw-$volume":/target \
            --entrypoint sh postgres:15-alpine \
            -c 'find /target -mindepth 1 -print -quit | grep -q .'; then
            if [[ ${QUANTMIND_REPLACE_QWENPAW_DATA:-false} != true ]]; then
                log "检测到已有 QwenPaw 卷，保留现有数据: $volume"
                continue
            fi
        fi
        zstd --decompress --stdout "$file" | docker run --rm -i \
            -v "quantmind_qwenpaw-$volume":/target \
            --entrypoint sh postgres:15-alpine -c 'tar -C /target -xf -'
    done
}

configure_qwenpaw_runtime() {
    log '步骤 8/8：配置 QwenPaw 运行时（reportlab / docker CLI）'
    # 技能运行环境契约依赖：
    #   - reportlab：QwenPaw venv 内做研报级 MD→PDF 转换（md_to_pdf_report.py）
    #   - docker CLI：QwenPaw 容器内经 docker exec quantmind 执行重依赖取数脚本
    # 离线/无外网环境安装失败仅告警，不中断部署。
    if ! docker ps --format '{{.Names}}' | grep -qx qwenpaw; then
        log '警告：qwenpaw 容器未运行，跳过 QwenPaw 运行时配置'
        return 0
    fi

    if docker exec qwenpaw /app/venv/bin/python3 -c 'import reportlab' >/dev/null 2>&1; then
        log 'QwenPaw venv 已包含 reportlab，跳过安装'
    else
        docker exec qwenpaw sh -c \
            '/app/venv/bin/pip install -q -i https://pypi.tuna.tsinghua.edu.cn/simple reportlab' \
            || docker exec qwenpaw sh -c \
            '/app/venv/bin/pip install -q -i https://mirrors.aliyun.com/pypi/simple/ reportlab' \
            || docker exec qwenpaw sh -c '/app/venv/bin/pip install -q reportlab' \
            || log '警告：reportlab 安装失败（可能无外网），技能 PDF 生成将降级为仅 MD 输出'
    fi

    if docker exec qwenpaw sh -c 'command -v docker' >/dev/null 2>&1; then
        log 'QwenPaw 容器已包含 docker CLI'
    elif [[ -x /usr/bin/docker ]] \
        && docker cp /usr/bin/docker qwenpaw:/usr/local/bin/docker 2>/dev/null \
        && docker exec qwenpaw sh -c \
            'chmod +x /usr/local/bin/docker && docker --version >/dev/null' 2>/dev/null; then
        # 首选：宿主机 docker CLI 为静态二进制，直接复制进容器（离线可用，秒级完成）
        log '已从宿主机复制 docker CLI 到 QwenPaw 容器'
    else
        # 兜底：容器内 apt 安装（需外网且容器有软件源）
        docker exec qwenpaw sh -c \
            'command -v apt-get >/dev/null 2>&1 && apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -q docker.io' \
            || log '警告：QwenPaw 容器内 docker CLI 安装失败，重依赖取数脚本无法经 docker exec 在 quantmind 内执行（技能将走内置 pdf 技能兜底）'
    fi
}

# 统一 torch 形态，避免依赖指纹漂移：
# 镜像的 qm.req.sha 把 TORCH_DEVICE 纳入（skip/cpu/gpu 是不同镜像）。解析顺序：
#   TORCH_DEVICE / QUANTMIND_TORCH_DEVICE > .env > 镜像 Label（qm.torch.device 或
#   用 cpu/gpu/skip 重算指纹与 qm.req.sha 对拍）。
# 有现成镜像却推断不出时直接失败，禁止默认 skip——否则会把 cpu/gpu 离线包盖成无 torch。
# 仅「镜像不存在」（全新安装）才回落 skip，并写入 .env 供后续对齐。
persist_torch_device() {
    local device="$1"
    local env_file="$PROJECT_DIR/.env"
    export TORCH_DEVICE="$device"
    if [[ -f "$env_file" ]]; then
        if grep -qE '^[[:space:]]*TORCH_DEVICE=' "$env_file"; then
            sed -i "s|^[[:space:]]*TORCH_DEVICE=.*|TORCH_DEVICE=${device}|" "$env_file"
        else
            printf '\n# torch 形态（full-deploy 写入，用于依赖指纹对齐）\nTORCH_DEVICE=%s\n' \
                "$device" >> "$env_file"
        fi
        log "TORCH_DEVICE=$device（已同步 .env）"
    else
        log "TORCH_DEVICE=$device（.env 不存在，仅本次生效）"
    fi
}

ensure_torch_device() {
    local device="${TORCH_DEVICE:-${QUANTMIND_TORCH_DEVICE:-}}"
    local env_file="$PROJECT_DIR/.env"
    local inferred have helper
    if [[ -z "$device" && -f "$env_file" ]]; then
        device="$(grep -E '^[[:space:]]*TORCH_DEVICE=' "$env_file" 2>/dev/null | tail -1 \
            | cut -d= -f2- | tr -d "\"' " || true)"
    fi
    if [[ -z "$device" ]]; then
        helper="$PROJECT_DIR/deploy/req-fingerprint.sh"
        if [[ -f "$helper" ]]; then
            # --infer-torch 已覆盖：Label 读取 / 指纹对拍 / 旧指纹探测回落
            # （镜像存在时必返回 cpu|gpu|skip 之一，调用方不得再 die）
            inferred="$(bash "$helper" --infer-torch "$PROJECT_DIR" quantmind-oss:latest 2>/dev/null || true)"
        fi
        if [[ -n "$inferred" ]]; then
            log "未指定 TORCH_DEVICE，已从镜像推断/回落为 $inferred"
            persist_torch_device "$inferred"
            return 0
        fi
        have="$(image_req_sha quantmind-oss:latest)"
        case "$have" in
            notloaded)
                log '未指定 TORCH_DEVICE 且无 quantmind-oss 镜像，按 skip 处理（全新安装）'
                persist_torch_device skip
                return 0
                ;;
            none)
                log '未指定 TORCH_DEVICE，镜像无依赖指纹，按 skip 处理'
                persist_torch_device skip
                return 0
                ;;
            *)
                # 兜底（helper 缺失/过旧时才会走到）：探测镜像内是否已有 torch，
                # 有则按 cpu 保留推理环境，无则按 skip，绝不阻断部署。
                if docker run --rm --network none --entrypoint python quantmind-oss:latest \
                    -c 'import torch' >/dev/null 2>&1; then
                    log "未指定 TORCH_DEVICE，镜像指纹=${have} 对不上当前代码但含 torch，按 cpu 处理"
                    persist_torch_device cpu
                else
                    log "未指定 TORCH_DEVICE，镜像指纹=${have} 对不上当前代码且无 torch，按 skip 处理"
                    persist_torch_device skip
                fi
                return 0
                ;;
        esac
    fi
    persist_torch_device "$device"
}

build_and_start() {
    log '步骤 8/8：基于最新代码重新构建并启动服务'
    cd "$PROJECT_DIR"
    # P2-6：加载发布共享库并解析 compose 文件组（生产覆盖层=不可变发布；
    # 旧 REF 无 release_lib/覆盖层时回退 bind-mount，行为与旧版一致）。
    local lib="$PROJECT_DIR/deploy/release_lib.sh"
    if [[ -f "$lib" ]]; then
        # shellcheck source=/dev/null
        source "$lib"
        qm_compose_init "$PROJECT_DIR" "${QUANTMIND_BIND_MOUNTS:-false}" \
            || die 'compose 文件组初始化失败：升级 docker compose（!override 需 ≥2.24.4）或 QUANTMIND_BIND_MOUNTS=true 回退'
        if [[ "${QM_PROD_OVERLAY_OK:-false}" == true ]]; then
            log '发布模式：不可变（docker-compose.prod.yml，容器无代码挂载）'
        else
            log '发布模式：bind-mount 回退（本次不做不可变断言）'
        fi
        # 环境护栏（2026-12-01 事故沉淀）：.env 模板覆盖提示 / DSH_TRUSTED_HOSTS
        # 自动补齐（离线包安装此前缺失，新用户 QuantBot 必被 trusted-host 拦）/
        # models 目录创建与软链提示。
        qm_env_guard "$PROJECT_DIR"
        qm_ensure_models_dir "$PROJECT_DIR"
    else
        QM_COMPOSE=(docker compose -f "$PROJECT_DIR/docker-compose.yml")
        QM_PROD_OVERLAY_OK=false
        log '警告：代码无 deploy/release_lib.sh（旧 REF？），按 bind-mount 模式继续'
    fi
    # rsshub 不在离线包内（避免历史损坏镜像），此处在线拉取健康镜像。
    # 仅拉 rsshub，绝不触碰离线包内 qwenpaw 定制镜像。
    if ! docker image inspect diygod/rsshub:latest >/dev/null 2>&1; then
        log 'rsshub 镜像不可用，在线拉取（不影响离线包内其他镜像）...'
        "${QM_COMPOSE[@]}" pull rsshub \
            || docker pull diygod/rsshub:latest \
            || log '警告：rsshub 拉取失败（不影响核心服务，RSS 源功能将不可用）'
    fi
    # 依赖指纹 + 部署身份闸门：代码已在步骤 5 更新，此处比对「代码 requirements
    # 指纹 vs 镜像 Label」与「检出 HEAD vs 镜像 qm.git.commit」。
    #   一致   → 复用成品镜像（纯代码更新且依赖未变时秒级）；
    #   不一致 → 自动重建对齐（需 PyPI 访问；离线机应让镜像包与代码同 commit 出片），
    #            杜绝「新代码 + 缺依赖旧镜像」与「旧镜像内旧代码（不可变模式下无
    #            挂载兜底）」两类带病上线。
    local want have need_build=false reason=''
    want="$(requirements_fingerprint)"
    have="$(image_req_sha quantmind-oss:latest)"
    local head_sha='' image_commit=''
    if [[ "${QM_PROD_OVERLAY_OK:-false}" == true ]]; then
        head_sha="$(git -C "$PROJECT_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
        image_commit="$(qm_image_git_commit quantmind-oss:latest)"
    fi
    if [[ ${QUANTMIND_REBUILD_IMAGE:-false} == true ]]; then
        need_build=true; reason='QUANTMIND_REBUILD_IMAGE=true 强制重建'
    elif [[ "$have" == notloaded ]]; then
        need_build=true; reason='quantmind-oss 镜像不存在'
    elif [[ "${QM_PROD_OVERLAY_OK:-false}" == true && -z "$image_commit" ]]; then
        need_build=true; reason='镜像无部署身份戳（qm.git.commit 缺失，早于 P2-6 的离线包/手工构建）'
    elif [[ "${QM_PROD_OVERLAY_OK:-false}" == true && "$image_commit" != "$head_sha" ]]; then
        need_build=true; reason="镜像身份 ${image_commit:0:12} ≠ 检出 ${head_sha:0:12}（镜像包须与随包代码同 commit 出片）"
    elif [[ -z "$want" ]]; then
        log '警告：无法计算代码依赖指纹（requirements 清单缺失？），复用现有镜像'
    elif [[ "$have" == none ]]; then
        need_build=true; reason='镜像无依赖指纹（早于指纹机制的离线包/手工构建）'
    elif [[ "$have" != "$want" ]]; then
        need_build=true; reason="依赖指纹不一致（镜像=$have，代码=$want）"
    else
        log "依赖指纹一致（$want）：复用 quantmind-oss 成品镜像，跳过重建"
    fi
    if $need_build; then
        log "重建 quantmind 镜像（$reason）；需 PyPI 访问，纯离线机请改用与代码匹配的新离线包"
        # 部署真相戳（T7-3）：构建时刻的代码身份一并写进镜像 LABEL/戳文件。
        local git_commit git_branch git_dirty
        git_commit="$(git -C "$PROJECT_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
        git_branch="$(git -C "$PROJECT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        if [[ -n "$(git -C "$PROJECT_DIR" status --porcelain 2>/dev/null)" ]]; then
            git_dirty=true
        else
            git_dirty=false
        fi
        QM_REQ_SHA="${want:-unknown}" QM_GIT_COMMIT="$git_commit" \
            QM_GIT_BRANCH="$git_branch" QM_GIT_DIRTY="$git_dirty" \
            docker compose build --pull=false quantmind \
            || die "quantmind 镜像重建失败（$reason）。离线环境请重新生成与代码匹配的镜像包后重试"
        # 构建后立即做身份断言（fail-fast 在启动之前）
        if [[ "${QM_PROD_OVERLAY_OK:-false}" == true ]]; then
            local built_sha
            built_sha="$(qm_image_git_commit quantmind-oss:latest)"
            [[ "$built_sha" == "$head_sha" ]] \
                || die "构建产物身份断言失败：镜像=${built_sha:-无} 检出=${head_sha:0:12}"
        fi
    fi
    # dsh（QuantBot）镜像身份闸门：离线包里的 quantmind-dsh 必须与检出同 commit
    # （其构建上下文含 docker/dsh/profile 插件清单、ds-bot 版本与 loopback 补丁）。
    # 不一致 → 本地重建对齐；纯离线机若重建失败，明确提示重新出片，绝不静默跑旧 dsh。
    local dsh_head dsh_branch dsh_dirty dsh_image_commit
    dsh_head="$(git -C "$PROJECT_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
    dsh_branch="$(git -C "$PROJECT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    if [[ -n "$(git -C "$PROJECT_DIR" status --porcelain 2>/dev/null)" ]]; then
        dsh_dirty=true
    else
        dsh_dirty=false
    fi
    dsh_image_commit="$(qm_image_git_commit quantmind-dsh:latest)"
    if [[ "$dsh_image_commit" != "$dsh_head" ]]; then
        log "重建 dsh 镜像（QuantBot）：镜像=${dsh_image_commit:-无} ≠ 检出 ${dsh_head:0:12}"
        QM_GIT_COMMIT="$dsh_head" QM_GIT_BRANCH="$dsh_branch" QM_GIT_DIRTY="$dsh_dirty" \
            "${QM_COMPOSE[@]}" build dsh \
            || die 'dsh 镜像重建失败：离线包内 quantmind-dsh 与代码不同 commit，且本地构建失败。请使用与代码同 commit 的新离线包重新出片（构建需联网）'
        [[ "$(qm_image_git_commit quantmind-dsh:latest)" == "$dsh_head" ]] \
            || die "dsh 构建产物身份断言失败（镜像=$(qm_image_git_commit quantmind-dsh:latest)，检出=${dsh_head:0:12}）"
        log "dsh 镜像已对齐检出：${dsh_head:0:12}"
    fi
    # minibt 策略/AI-IDE 回测依赖独立 runner 镜像；compose 不管它。
    # 按「镜像存在 + minibt 源码/构建脚本指纹」决定是否重建；失败只警告。
    qm_build_minibt_runner_if_needed "$PROJECT_DIR" || true
    # MCP 服务镜像（2026-11-28）：compose 里是独立容器，必须在 up 之前就绪
    if ! docker image inspect quantmind-mcp:latest >/dev/null 2>&1; then
        log '构建 MCP 服务镜像（quantmind-mcp:latest）'
        docker build -f "$PROJECT_DIR/docker/Dockerfile.mcp" \
            -t quantmind-mcp:latest "$PROJECT_DIR" \
            || die 'MCP 镜像构建失败'
    fi
    "${QM_COMPOSE[@]}" up -d --pull never
    configure_qwenpaw_runtime

    # P2-6 发布断言（覆盖层模式）：三容器零代码挂载 + 运行态戳==检出 HEAD。
    # full-deploy 是整机安装/首次部署语境，失败只报错不回滚（回滚语义在 update.sh）。
    if [[ "${QM_PROD_OVERLAY_OK:-false}" == true ]]; then
        local fail_msg=''
        if ! fail_msg="$(qm_release_verify_runtime "$PROJECT_DIR" "$head_sha")"; then
            die "发布断言失败：$fail_msg"
        fi
        log '发布断言通过：三容器零代码挂载，运行态戳==检出 HEAD'
    fi
    # 前端：离线包若带 quantmind-web:latest 直接复用（离线机无法 npm install），
    # 缺失才尝试构建。默认安装全部栏目；实盘 UI 只跟随 .env ENABLE_REAL_TRADING（默认关）。
    local web_lib="$PROJECT_DIR/deploy/web_release.sh"
    [[ -f "$web_lib" ]] || die '缺少 deploy/web_release.sh（代码未同步完整？）'
    # shellcheck source=/dev/null
    source "$web_lib"
    qm_install_web "$PROJECT_DIR" offline || die '前端安装失败（quantmind-web）'
    "${QM_COMPOSE[@]}" ps
}

main() {
    require_root
    require_ubuntu
    require_url "$OFFLINE_BASE_URL" QUANTMIND_OFFLINE_BASE_URL
    echo "========================================================================="
    echo " 🚀 QuantMind 完整部署即将开始"
    echo " -------------------------------------------------------------------------"
    echo " ⏱️  预计耗时（依服务器性能与网络波动）:"
    echo "     1. 安装依赖与 Docker        ~2-5 分钟"
    echo "     2. 下载离线包（约 6GB）     ~5-20 分钟"
    echo "     3. 导入 Docker 镜像         ~3-10 分钟"
    echo "     4. 下载最新代码             ~1-3 分钟"
    echo "     5. 恢复业务数据与数据库     ~2-5 分钟"
    echo "     6. 依赖指纹校验并启动服务   指纹一致约 1 分钟；不一致将自动重建镜像（另加构建时间）"
    echo "     合计                       约 15-50 分钟"
    echo " -------------------------------------------------------------------------"
    echo " 💡 如遇系统组件下载缓慢，请切换至国内加速源以提升速度。"
    echo "========================================================================="
    install_runtime
    download_offline_package
    import_images
    checkout_code
    restore_payload_data
    install_payload_data
    restore_database
    restore_qwenpaw_volumes
    ensure_torch_device
    build_and_start
    log "完成：代码=$PROJECT_DIR，Qlib 数据=$PROJECT_DIR/data/qlib/cn_data"
    echo ""
    echo "========================================================================="
    echo " 🎉 QuantMind 完整部署成功！"
    echo " -------------------------------------------------------------------------"
    echo " 🖥️  桌面客户端: https://oss.quantmindai.cn/desktop-download.html"
    echo " 📖 API 文档    : http://<服务器 IP>:8000/docs"
    echo " 👤 默认账号    : admin / admin123"
    echo " 🤖 QuantBot    : http://<服务器 IP>:8088（DSH_TRUSTED_HOSTS 已自动填本机 IP；"
    echo "                  域名/其他网卡访问时把 '域名:8088' 追加到 .env 后重建 dsh）"
    echo " 🧠 FinBERT 情感 : 镜像默认不含 torch。需要时执行 sudo bash deploy/install-model-deps.sh"
    echo " 📥 模型目录     : $PROJECT_DIR/models（放入 users/<tenant>/<user>/，或软链到数据盘）"
    echo " -------------------------------------------------------------------------"
    echo " ✅ 验收清单    : curl :8000/health · :8001/:8002/:8003/health · :1200/healthz · :8088 · :8090"
    echo " 🔁 升级入口    : sudo bash deploy/update.sh（部署结束时自动做端点体检）"
    echo " -------------------------------------------------------------------------"
    echo " 💡 【数据更新与扩展提示】"
    echo " 1. QuantDB 在线下载及日常增量更新（推荐）："
    echo "    在客户端【个人中心】->【数据平台】配置 API Key，"
    echo "    或在终端执行: docker exec quantmind python backend/scripts/quantdb_daily_sync.py"
    echo " 2. ModelScope 离线数据包（备选 · 全量）："
    echo "    数据集: https://www.modelscope.cn/datasets/qusong0627/LightGBM_Alpha300"
    echo "    或在【管理后台】->【数据管理】点击【初始化数据】"
    echo "========================================================================="
    echo ""
}

main "$@"

