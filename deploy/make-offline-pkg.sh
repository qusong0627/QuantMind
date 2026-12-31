#!/usr/bin/env bash
# QuantMind 离线初始化包制作（在「源服务器」上一键产出 deploy/full-deploy.sh 所需全部工件）
#
# 产物（默认输出到 $QUANTMIND_PKG_OUT_DIR）：
#   images.tar.zst                全套镜像（含本机定制 qwenpaw，加载后禁止 pull 覆盖）
#   data-system.tar.zst           业务数据 + FinBERT + Qlib（staging 布局：data/ models/finbert-zh-base/ db/qlib_data/；不含用户模型 models/users）
#   postgres-all.sql.zst          pg_dumpall 全库（含角色，恢复侧无 -d 直灌 psql）
#   quantmind_qwenpaw-{data,secrets,backups,shared}.tar.zst  QwenPaw 卷（本包为必选项）
#   images.list / README.txt / SHA256SUMS
#
# 常用环境变量：
#   QUANTMIND_PROJECT_DIR    项目目录（默认 /opt/quantmind）
#   QUANTMIND_PKG_OUT_DIR    输出目录（默认 /opt/quantmind-offline-build）
#   QUANTMIND_PKG_REUSE=true   复用与现有 SHA256SUMS 校验一致的工件（断点重跑提速）
#   QUANTMIND_REBUILD_IMAGE=true  无条件重建 quantmind-oss；
#     默认走指纹闸门：镜像 Label qm.req.sha 与代码指纹一致则复用，不一致/缺失才重建
#   QUANTMIND_PKG_YES=true   非交互：跳过隐私确认（CI/脚本化场景）
#   QUANTMIND_PKG_INCLUDE_SECRETS=true  连同 .master_key/providers 一起打 secrets 卷
#     （默认不打：密钥与主密钥严禁随包分发）
#   QUANTMIND_PKG_ZSTD_LEVEL zstd 压缩级别（默认 3）
#   QUANTMIND_PKG_MIN_FREE_GB 最低磁盘余量 GB（默认 18）
#   QUANTMIND_PKG_EXTRA_EXCLUDES  data/ 额外排除目录（空格分隔，追加到默认清单）
set -euo pipefail

PROJECT_DIR="${QUANTMIND_PROJECT_DIR:-/opt/quantmind}"
OUT_DIR="${QUANTMIND_PKG_OUT_DIR:-/opt/quantmind-offline-build}"
STAGING="$OUT_DIR/.staging"
REUSE="${QUANTMIND_PKG_REUSE:-false}"
FORCE_IMAGE="${QUANTMIND_REBUILD_IMAGE:-false}"
ASSUME_YES="${QUANTMIND_PKG_YES:-false}"
ZSTD_LEVEL="${QUANTMIND_PKG_ZSTD_LEVEL:-3}"
MIN_FREE_GB="${QUANTMIND_PKG_MIN_FREE_GB:-18}"

# 与 full-deploy.sh import_images 校验同口径（rsshub 刻意不进包，
# 部署时在线拉健康镜像；IB 通道已整体下线，ib-gateway 不再打包）。
IMAGES=(
    quantmind-oss:latest
    quantmind-data-gateway:latest
    quantmind-sandbox:latest
    postgres:15-alpine
    redis:7-alpine
    lcomplete/huntly:latest
    agentscope/qwenpaw:latest
    python:3.10-slim-bookworm
)
QWENPAW_VOLUMES=(data secrets backups shared)
# 大数据目录不进包：quantdb/quantfutures 由客户机配数据平台 API Key 在线同步；
# qlib 改走 staging 装运路径（内容取自规范目录，见 build_data_system），避免重复打包。
# 运行残留同样不进包：agent 日志、升级前库备份、训练任务工作区、行情分析产物、
# 历史回测结果都是「源服务器自己跑出来的」，体积大且可能带业务/用户数据。
DATA_EXCLUDES=(
    quantdb quantfutures qlib
    alpha_agent_logs backups training_jobs market-analysis backtest_results
    eval_work
)
read -r -a EXTRA_EXCLUDES <<<"${QUANTMIND_PKG_EXTRA_EXCLUDES:-}"
DATA_EXCLUDES+=("${EXTRA_EXCLUDES[@]:-}")

log() { printf '[make-offline-pkg] %s\n' "$*"; }
die() { log "错误: $*" >&2; exit 1; }

cleanup() { rm -rf "$STAGING"; }
trap cleanup EXIT

confirm() {
    [[ "$ASSUME_YES" == true ]] && return 0
    local ans
    read -r -p "$1 [y/N] " ans ||
        die 'stdin 不可交互，请设置 QUANTMIND_PKG_YES=true'
    [[ "$ans" == y || "$ans" == Y ]]
}

# 工件复用判定：仅当 QUANTMIND_PKG_REUSE=true 且现有文件 SHA 与上次清单一致
reuse_ok() {
    local name="$1"
    [[ "$REUSE" == true && -s "$OUT_DIR/$name" && -f "$OUT_DIR/SHA256SUMS" ]] || return 1
    local h
    h="$(sha256sum "$OUT_DIR/$name" | awk '{print $1}')"
    awk -v n="$name" -v h="$h" '$2==n && $1==h { found=1 } END { exit !found }' \
        "$OUT_DIR/SHA256SUMS"
}

require_env() {
    log '步骤 0/6：环境预检'
    # data/models 里存在容器以 root 写入的 bind-mount 文件（推理 pred 等），
    # 普通用户 tar 读取会 Permission denied 并触发 pipefail 中断，必须 root 打包。
    [[ ${EUID} -eq 0 ]] ||
        die '请使用 sudo QUANTMIND_PKG_YES=true bash deploy/make-offline-pkg.sh'
    git config --global --add safe.directory "$PROJECT_DIR" 2>/dev/null || true
    command -v docker >/dev/null || die 'docker 不可用'
    docker info >/dev/null 2>&1 || die '无 docker 权限（用 sudo 或加入 docker 组）'
    command -v zstd >/dev/null ||
        die '缺少 zstd，请先执行: sudo apt-get install -y zstd'
    [[ -d "$PROJECT_DIR/.git" ]] || die "不是 Git 仓库: $PROJECT_DIR"
    [[ -f "$PROJECT_DIR/deploy/req-fingerprint.sh" ]] ||
        die "缺少 $PROJECT_DIR/deploy/req-fingerprint.sh（代码过旧？）"
    local branch
    branch="$(git -C "$PROJECT_DIR" rev-parse --abbrev-ref HEAD)"
    if [[ "$branch" != master ]]; then
        log "警告：当前分支为 $branch（非 master），将按检出内容打包"
        confirm "仍继续？" || die '已取消'
    fi
    mkdir -p "$OUT_DIR"
    local free_gb
    free_gb="$(df -BG --output=avail "$OUT_DIR" | tail -1 | tr -dc '0-9')"
    ((free_gb >= MIN_FREE_GB)) ||
        die "磁盘余量不足：${free_gb}G < ${MIN_FREE_GB}G（清理后重试，或降低阈值）"
    log "磁盘余量 ${free_gb}G，项目分支 ${branch}，HEAD $(git -C "$PROJECT_DIR" rev-parse --short HEAD)"
}

ensure_torch_device() {
    # 指纹含 TORCH_DEVICE 取值；打包/部署两侧必须一致（解析链同 full-deploy）。
    local torch="${TORCH_DEVICE:-}"
    if [[ -z "$torch" && -f "$PROJECT_DIR/.env" ]]; then
        torch="$(grep -E '^[[:space:]]*TORCH_DEVICE=' "$PROJECT_DIR/.env" |
            tail -1 | cut -d= -f2- | tr -d "\"' " || true)"
    fi
    if [[ -z "$torch" ]]; then
        torch="$(bash "$PROJECT_DIR/deploy/req-fingerprint.sh" --infer-torch \
            "$PROJECT_DIR" quantmind-oss:latest 2>/dev/null || true)"
    fi
    [[ -n "$torch" ]] ||
        die '无法确定 TORCH_DEVICE：请在 .env 显式设置（新装默认 cpu）'
    export TORCH_DEVICE="$torch"
    log "TORCH_DEVICE=$torch（参与依赖指纹）"
}

prepare_quantmind_image() {
    log '步骤 1/6：镜像就位（quantmind-oss 依赖指纹闸门）'
    cd "$PROJECT_DIR"
    local want have
    want="$(bash deploy/req-fingerprint.sh "$PROJECT_DIR" 2>/dev/null || true)"
    [[ -n "$want" ]] || die '无法计算代码依赖指纹（requirements 清单缺失？）'
    REQUEST_FINGERPRINT="$want"
    have='notloaded'
    if docker image inspect quantmind-oss:latest >/dev/null 2>&1; then
        have="$(docker image inspect quantmind-oss:latest \
            --format '{{ index .Config.Labels "qm.req.sha" }}' 2>/dev/null || true)"
        case "$have" in "" | none | "<no value>") have='none' ;; esac
    fi
    if [[ "$FORCE_IMAGE" == true ]]; then
        log "强制重建 quantmind-oss（QUANTMIND_REBUILD_IMAGE=true）"
    elif [[ "$have" == "$want" ]]; then
        log "依赖指纹一致（$want），复用现有 quantmind-oss:latest"
        return 0
    else
        log "依赖指纹不一致（镜像=$have，代码=$want），重建对齐"
    fi
    # Dockerfile.oss 把 QM_REQ_SHA 烙进 LABEL，供客户机 full-deploy 对拍
    QM_REQ_SHA="$want" docker compose build --pull=false quantmind ||
        die 'quantmind-oss 构建失败'
}

save_images() {
    local img
    for img in "${IMAGES[@]}"; do
        if ! docker image inspect "$img" >/dev/null 2>&1; then
            if [[ "$img" == "python:3.10-slim-bookworm" ]]; then
                log "本地缺少 $img（第三方公开基础镜像），在线拉取"
                docker pull "$img" || die "拉取 $img 失败"
            else
                die "缺少镜像 $img（qwenpaw 为本机定制镜像，禁止 pull！先补齐再打包）"
            fi
        fi
    done
    if reuse_ok images.tar.zst \
        && cmp -s "$OUT_DIR/images.list" <(printf '%s\n' "${IMAGES[@]}"); then
        log '复用已校验的 images.tar.zst'
    else
        log "docker save ${#IMAGES[@]} 个镜像 → images.tar.zst（流式压缩，较慢）"
        docker save "${IMAGES[@]}" | zstd -T0 "-$ZSTD_LEVEL" -f -o "$OUT_DIR/images.tar.zst"
    fi
    printf '%s\n' "${IMAGES[@]}" >"$OUT_DIR/images.list"
}

build_data_system() {
    log '步骤 2/6：组装业务数据包 staging（data + FinBERT + db/qlib_data）'
    if reuse_ok data-system.tar.zst; then
        log '复用已校验的 data-system.tar.zst（跳过 staging 组装）'
        return 0
    fi
    local p="$PROJECT_DIR"
    [[ -f "$p/data/qlib/cn_data/calendars/day.txt" ]] ||
        die "源服务器缺少规范 Qlib 目录 data/qlib/cn_data（先完成数据同步再打包）"
    [[ -d "$p/models/finbert-zh-base" ]] ||
        die "源服务器缺少 FinBERT 目录 models/finbert-zh-base（先执行 backend/scripts/download_finbert.py）"
    rm -rf "$STAGING"
    mkdir -p "$STAGING/data" "$STAGING/models/finbert-zh-base" "$STAGING/db/qlib_data"

    local excludes=() e
    for e in "${DATA_EXCLUDES[@]}"; do [[ -n "$e" ]] && excludes+=(--exclude="$e"); done
    log "data/ 排除：${excludes[*]:-无}"
    tar -C "$p/data" "${excludes[@]}" -cf - . | tar -x -C "$STAGING/data"
    # 只打包 FinBERT 权重；用户训练模型 models/users 等一律不进包。
    tar -C "$p/models/finbert-zh-base" -cf - . | tar -x -C "$STAGING/models/finbert-zh-base"
    # Qlib 装运格式：规范目录内容回填到 staging 的 db/qlib_data（full-deploy 硬校验
    # 该路径，落盘时会自动搬回 data/qlib/cn_data）。禁止误取旧 db/qlib_data 残留。
    tar -C "$p/data/qlib/cn_data" -cf - . | tar -x -C "$STAGING/db/qlib_data"

    local qlib_last
    qlib_last="$(tail -1 "$STAGING/db/qlib_data/calendars/day.txt")"
    log '───── 打包前请确认以下内容会原样发给客户（隐私闸门）─────'
    du -sh "$STAGING/data" "$STAGING/models/finbert-zh-base" "$STAGING/db/qlib_data" |
        sed "s|$STAGING/||"
    log "Qlib 日历最新：$qlib_last"
    for e in "$p/data/stock_pool" "$p/data/huntly"; do
        [[ -e "$e" ]] && du -sh "$e"
    done
    confirm "确认以上数据（仅含 FinBERT 模型，不含 models/users；含 PG 库内账号等）可发布？" || die '已取消'

    log '压缩 staging → data-system.tar.zst'
    tar -C "$STAGING" -cf - data models db |
        zstd -T0 "-$ZSTD_LEVEL" -f -o "$OUT_DIR/data-system.tar.zst"
    rm -rf "$STAGING"
}

# 模型文件不随离线包分发，数据库里的模型登记与推理产物也必须剔除，
# 否则客户机 UI 会看到大量指向不存在 storage_path 的“幽灵模型”。
MODEL_DUMP_EXCLUDE_TABLES=(
    qm_user_models
    qm_model_inference_runs
    qm_model_inference_quality
    qm_model_inference_dispatch_logs
    qm_model_inference_batches
    qm_model_inference_settings
    qm_inference_jobs
    qm_strategy_model_bindings
    qm_user_research_pool
    engine_feature_runs
    engine_signal_scores
    qm_research_candidate_snapshot
)

filter_model_dump_data() {
    # pg_dumpall 默认以 COPY ... FROM stdin; 输出表数据；保留表结构，整段跳过数据块。
    # 同时兼容 INSERT INTO 形式（防止 dump 参数变化时漏网）。
    awk -v list="${MODEL_DUMP_EXCLUDE_TABLES[*]}" '
        BEGIN {
            n = split(list, a, " ")
            for (i = 1; i <= n; i++) skip["public." a[i]] = 1
            skipping = 0
        }
        !skipping && /^COPY / {
            if ($2 in skip) { skipping = 1; next }
        }
        skipping {
            if ($0 == "\\.") skipping = 0
            next
        }
        /^INSERT INTO / {
            tbl = $3
            sub(/\(.*/, "", tbl)
            if (tbl in skip) next
        }
        { print }
    '
}

dump_database() {
    log '步骤 3/6：pg_dumpall 全库（剔除模型登记与推理数据）'
    if reuse_ok postgres-all.sql.zst; then
        log '复用已校验的 postgres-all.sql.zst'
        return 0
    fi
    [[ "$(docker inspect -f '{{.State.Running}}' quantmind-db 2>/dev/null)" == true ]] ||
        die 'quantmind-db 容器未运行'
    docker exec quantmind-db sh -lc 'pg_dumpall -U "$POSTGRES_USER"' |
        filter_model_dump_data |
        zstd -T0 "-$ZSTD_LEVEL" -f -o "$OUT_DIR/postgres-all.sql.zst"
    # grep 不带 -q：读完整个流再退，避免 pipe 提前关闭 SIGPIPE + pipefail 误杀
    zstd -dc "$OUT_DIR/postgres-all.sql.zst" |
        grep 'CREATE ROLE' >/dev/null ||
        die 'dump 内容异常：不是 dumpall 格式（缺 CREATE ROLE）'
}

# data 卷运行时残留剔除清单（会话/记忆/治理/日志/统计）：初始化包只交付
# 技能池 + 工作区骨架（skills/config/settings），测试期聊天记录不外发。
# 目录模式带 * 后缀以覆盖其下全部内容（busybox tar 语义）。
DATA_VOL_EXCLUDES=(
    './workspaces/*/sessions*' './workspaces/*/memory*' './workspaces/*/mem_session*'
    './workspaces/*/mem_agent*' './workspaces/*/mem_metadata*' './workspaces/*/tool_results*'
    './workspaces/*/media*' './workspaces/*/digest*' './workspaces/*/checkpoints*'
    './workspaces/*/state*' './governance*' './qwenpaw.log' './token_usage.json'
    './inbox_events.json' './skill_scanner_blocked.json'
    './.telemetry_collected' './.qwenpaw_restore.lock' '*/.skill.json.lock'
    '*/HEARTBEAT.md' '*/MEMORY.md'
)

pack_qwenpaw_volumes() {
    log '步骤 4/6：QwenPaw 卷快照（本包为必选项）'
    local v vol
    for v in "${QWENPAW_VOLUMES[@]}"; do
        vol="quantmind_qwenpaw-$v"
        docker volume inspect "$vol" >/dev/null 2>&1 ||
            die "卷不存在: $vol（qwenpaw 是否部署过？）"
        if reuse_ok "$vol.tar.zst"; then
            log "复用已校验的 $vol.tar.zst"
            continue
        fi
        if [[ "$v" == secrets && ${QUANTMIND_PKG_INCLUDE_SECRETS:-false} != true ]]; then
            # 安全红线：.master_key 与 providers（加密 API Key）绝不随包分发，
            # 否则等于把密钥和解锁主钥一起发给所有客户机。只保留目录骨架。
            log 'secrets 卷：剔除 .master_key/providers，打「干净骨架」快照'
            docker run --rm -v "$vol":/src:ro --entrypoint sh postgres:15-alpine \
                -c 'tar -C /src --exclude=.master_key --exclude=providers -cf - .' |
                zstd -T0 "-$ZSTD_LEVEL" -f -o "$OUT_DIR/$vol.tar.zst"
        elif [[ "$v" == data && ${QUANTMIND_PKG_RAW_VOLUME:-false} != true ]]; then
            log 'data 卷：剔除会话/记忆/治理/日志等运行残留'
            local tar_args=() pat
            for pat in "${DATA_VOL_EXCLUDES[@]}"; do
                tar_args+=(--exclude="$pat")
            done
            # 直接以 tar 为入口：模式由宿主数组传入（无通配命中，bash 原样传递），
            # busybox tar 按前缀匹配剔除目录及其全部内容
            docker run --rm -v "$vol":/src:ro --entrypoint tar \
                postgres:15-alpine -C /src "${tar_args[@]}" -cf - . |
                zstd -T0 "-$ZSTD_LEVEL" -f -o "$OUT_DIR/$vol.tar.zst"
        else
            docker run --rm -v "$vol":/src:ro --entrypoint sh postgres:15-alpine \
                -c 'tar -C /src -cf - .' |
                zstd -T0 "-$ZSTD_LEVEL" -f -o "$OUT_DIR/$vol.tar.zst"
        fi
    done
    # 提醒：data 卷含技能池/工作区，如有测试会话产物请人工确认后发布
    log '卷快照清单：'
    for v in "${QWENPAW_VOLUMES[@]}"; do
        du -h "$OUT_DIR/quantmind_qwenpaw-$v.tar.zst"
    done
}

write_readme() {
    log '步骤 5/6：生成 README.txt / images.list 与 SHA256SUMS 清单'
    local commit branch qlib_last=''
    commit="$(git -C "$PROJECT_DIR" rev-parse HEAD)"
    branch="$(git -C "$PROJECT_DIR" rev-parse --abbrev-ref HEAD)"
    [[ -f "$STAGING/db/qlib_data/calendars/day.txt" ]] &&
        qlib_last="$(tail -1 "$STAGING/db/qlib_data/calendars/day.txt")"
    [[ -z "$qlib_last" && -f "$PROJECT_DIR/data/qlib/cn_data/calendars/day.txt" ]] &&
        qlib_last="$(tail -1 "$PROJECT_DIR/data/qlib/cn_data/calendars/day.txt")"
    cat >"$OUT_DIR/README.txt" <<TXT
QuantMind 离线初始化包（deploy/make-offline-pkg.sh 生成于 $(date -u +%Y-%m-%dT%H:%M:%SZ)）
================================================================
源：$PROJECT_DIR 分支=$branch commit=$commit
依赖指纹 qm.req.sha=${REQUEST_FINGERPRINT:-未重建无法标注}  TORCH_DEVICE=${TORCH_DEVICE:-auto}
Qlib 日历最新：${qlib_last:-未知}

内容：
  images.tar.zst               ${#IMAGES[@]} 个镜像（业务2 + 第三方5，不含 rsshub）
                               * agentscope/qwenpaw:latest 为本机二次定制镜像
                                 （reportlab + docker CLI），加载后【禁止】
                                 docker compose pull qwenpaw 以官方镜像覆盖
  data-system.tar.zst          staging 布局：data/（不含 ${DATA_EXCLUDES[*]}）
                               + models/finbert-zh-base/（仅 FinBERT，不含 models/users）
                               + db/qlib_data/
                               * db/qlib_data 为装运格式（full-deploy 硬校验该路径），
                                 落盘时自动搬迁至规范目录 data/qlib/cn_data
  postgres-all.sql.zst         pg_dumpall 全库（含角色与建库语句；已剔除模型登记/推理/信号数据）
  quantmind_qwenpaw-data.tar.zst     QwenPaw data 卷（技能池/工作区骨架，开箱即用；
                               制作端已剔除 sessions/memory/governance/日志等运行残留）
  quantmind_qwenpaw-secrets.tar.zst  secrets 卷「干净骨架」（制作端已剔除
                               .master_key 与 providers 加密密钥，客户机首启自生成）
  quantmind_qwenpaw-backups.tar.zst  backups 卷快照
  quantmind_qwenpaw-shared.tar.zst   shared 卷快照
  QwenPaw 四卷为本包必选工件，请勿从 SHA256SUMS 中删除

说明：
  - quantdb / quantfutures（K线/因子 parquet 大数据）不在包内，
    部署后在【个人中心】→【数据平台】配置 API Key 在线同步，
    或执行 docker exec quantmind python backend/scripts/quantdb_daily_sync.py
  - rsshub 不在包内（避免历史损坏镜像），full-deploy 会在线拉取
  - db/feature_snapshots 不在包内，由部署后特征同步重建
  - 前端为 Electron 桌面客户端，Web 镜像不随包发布

部署（客户新机，Ubuntu 22.04/24.04）：
  git clone --depth 1 <仓库地址> /opt/quantmind 或由 full-deploy 自动拉取
  sudo bash deploy/full-deploy.sh
  # CDN 地址非默认时：
  # sudo QUANTMIND_OFFLINE_BASE_URL='https://…/downloads' \
  #      QUANTMIND_MANIFEST_SHA256='<SHA256SUMS 的 sha256>' bash deploy/full-deploy.sh
TXT
}

finalize_and_verify() {
    cd "$OUT_DIR"
    local files=(
        images.tar.zst data-system.tar.zst postgres-all.sql.zst
        images.list README.txt
    )
    local v
    for v in "${QWENPAW_VOLUMES[@]}"; do
        files+=("quantmind_qwenpaw-$v.tar.zst")
    done
    local f
    for f in "${files[@]}"; do
        [[ -s "$f" ]] || die "工件缺失: $f"
    done
    # full-deploy 校验的正是这个两空格格式清单
    sha256sum "${files[@]}" >SHA256SUMS
    sha256sum --check --status SHA256SUMS || die 'SHA256SUMS 自检失败'
    for f in images.tar.zst data-system.tar.zst postgres-all.sql.zst \
        quantmind_qwenpaw-data.tar.zst quantmind_qwenpaw-secrets.tar.zst \
        quantmind_qwenpaw-backups.tar.zst quantmind_qwenpaw-shared.tar.zst; do
        zstd --test --quiet "$f" || die "zstd 完整性校验失败: $f"
    done
    log '───── 打包完成 ─────'
    du -sh "$OUT_DIR"/* | sed "s|$OUT_DIR/||"
    log "工件合计: $(du -sh "$OUT_DIR" | awk '{print $1}')"
    log "SHA256SUMS 自身哈希（供 QUANTMIND_MANIFEST_SHA256）：$(sha256sum SHA256SUMS | awk '{print $1}')"
    log '下一步：将本目录全部文件上传到 CDN 发布目录（默认 https://www.quantmindai.cn/downloads）'
}

main() {
    require_env
    ensure_torch_device
    prepare_quantmind_image
    QUANTMIND_PROJECT_DIR="$PROJECT_DIR" PANDAS_BACKTEST_ENABLED=true \
        STRATEGY_RUNTIME_IMAGE=quantmind-sandbox:latest \
        bash "$PROJECT_DIR/deploy/ensure-strategy-sandbox.sh"
    save_images
    build_data_system
    dump_database
    pack_qwenpaw_volumes
    write_readme
    finalize_and_verify
}

main "$@"
