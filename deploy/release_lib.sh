#!/usr/bin/env bash
# QuantMind 发布共享库（P2-6 不可变发布）——update.sh / full-deploy.sh / deploy.sh 共用。
#
# 唯一职责：
#   1) compose 文件组解析（含旧版 compose 的能力探测与 bind-mount 回退告知）；
#   2) 发布断言的原语（镜像身份 / 容器代码挂载面 / 运行态戳），供调用方做晋级与回滚。
# 只定义函数，不产生副作用；除 _qm_release_die 兜底外绝不 exit——流程控制（die/回滚）
# 留在各调用脚本，库只做「判定 + 如实报告」。
#
# 数据类挂载白名单（项目目录下允许出现在生产容器的挂载名）
QM_DATA_MOUNT_NAMES="data models db logs configs user_pools_local alphaagent"

_qm_release_die() {
    if declare -F die >/dev/null 2>&1; then
        die "$@"
    else
        printf '[qm-release] 错误: %s\n' "$*" >&2
        exit 1
    fi
}

# 初始化 compose 文件组。用法: qm_compose_init <project_dir> <bind_mounts:true|false>
#   成功 → 设置 QM_COMPOSE 数组与 QM_PROD_OVERLAY_OK。
#     bind_mounts=true / 覆盖层文件缺失（旧 tag 检出）时：仅用基础 compose（回退模式）。
#   compose 过旧解析不了 !override → 写 stderr 并 return 1（调用方决定 die 或提示 --mounts）。
qm_compose_init() {
    local project_dir="$1" bind_mounts="${2:-false}"
    local base="$project_dir/docker-compose.yml"
    local overlay="$project_dir/docker-compose.prod.yml"
    QM_COMPOSE=()
    QM_PROD_OVERLAY_OK=false
    if [[ ! -f "$base" ]]; then
        _qm_release_die "缺少 $base"
        return 1
    fi
    if [[ "$bind_mounts" == "true" ]]; then
        printf '[qm-release] 警告: 已显式启用 bind-mount 回退模式——不做不可变断言，仅排障用\n' >&2
        QM_COMPOSE=(docker compose -f "$base")
        return 0
    fi
    if [[ ! -f "$overlay" ]]; then
        printf '[qm-release] 警告: 缺少 %s（旧版本/旧 tag 检出？）——本次退回 bind-mount 模式\n' \
            "$overlay" >&2
        QM_COMPOSE=(docker compose -f "$base")
        return 0
    fi
    # 能力探测：!override 需 compose ≥2.24.4。先带覆盖层试解析，失败再试基线——
    # 基线也失败说明是环境/配置问题，不能误诊成「版本太旧」。
    if docker compose -f "$base" -f "$overlay" config -q >/dev/null 2>&1; then
        QM_COMPOSE=(docker compose -f "$base" -f "$overlay")
        QM_PROD_OVERLAY_OK=true
        return 0
    fi
    if docker compose -f "$base" config -q >/dev/null 2>&1; then
        printf '[qm-release] 错误: 当前 docker compose 解析不了 %s（卷替换标签 !override 需 compose ≥2.24.4）。\n' \
            "$overlay" >&2
        printf '[qm-release] 升级: apt-get update && apt-get install -y docker-compose-plugin；\n' >&2
        printf '[qm-release] 临时回退: update.sh --mounts（或 QUANTMIND_BIND_MOUNTS=true）——仅排障用。\n' >&2
        return 1
    fi
    printf '[qm-release] 错误: docker-compose.yml 本身无法解析（.env/语法/compose 版本问题），先跑 docker compose config 排查。\n' >&2
    return 1
}

# 检出 commit（拿不到回退 unknown）。
qm_release_head_sha() {
    git -C "$1" rev-parse HEAD 2>/dev/null || printf 'unknown'
}

# 镜像的 qm.git.commit Label；缺失/unknown → 输出空串（判定归调用方）。
qm_image_git_commit() {
    local image="$1" v
    v="$(docker image inspect "$image" --format '{{ index .Config.Labels "qm.git.commit" }}' 2>/dev/null || true)"
    case "$v" in
        ""|"<no value>"|unknown) printf '' ;;
        *) printf '%s' "$v" ;;
    esac
}

# 挂载源过滤器：stdin 逐行读挂载 Source，输出「越界（代码面）」的源；空=通过。
# 规则：项目目录之外的源一律放行（数据盘/系统路径）；项目目录之内仅白名单名放行
# （QM_DATA_MOUNT_NAMES）；项目目录本身被整体挂入 → 越界。
# 同时按字面与物理路径（pwd -P，解符号链接）两种前缀匹配——PROJECT_DIR 本身是
# 符号链接（如 /opt/quantmind → /mnt/…）时两种形态都可能出现，漏一种就是假通过。
qm_filter_code_mount_sources() {
    local p="$1" pp src name allowed
    pp="$(cd "$p" 2>/dev/null && pwd -P || printf '%s' "$p")"
    while IFS= read -r src; do
        [[ -n "$src" ]] || continue
        case "$src" in
            "$p"|"$pp")
                printf '%s\n' "$src"; continue ;;
            "$p"/*|"$pp"/*) ;;
            *) continue ;;
        esac
        allowed=false
        for name in $QM_DATA_MOUNT_NAMES; do
            case "$src" in
                "$p/$name"|"$p/$name"/*|"$pp/$name"|"$pp/$name"/*) allowed=true; break ;;
            esac
        done
        $allowed || printf '%s\n' "$src"
    done
}

# 容器当前挂载里越界的 Source（空=通过）。
qm_code_mounts_of() {
    local container="$1" project_dir="$2"
    docker inspect --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}' "$container" 2>/dev/null \
        | qm_filter_code_mount_sources "$project_dir" || true
}

# 容器内 /app/deploy_stamp.json 的 commit（拿不到输出空串）。
#
# 2026-12-02 安装实测：旧实现用 sh -c + 双引号包 sed 表达式，字符类里的 `"` 把
# 双引号提前闭合，任何 shell 下都是 `Unterminated quoted string`（不可变发布模式才跑，
# 所以长期未暴露）。改用 python3 解析（容器自带），并加**容器就绪重试**：
# recreate 后 app 启动/写 stamp 有延迟，断言不能一次读不到就判失败。
qm_runtime_stamp_commit() {
    local container="$1" i out
    for i in $(seq 1 30); do
        out="$(docker exec "$container" python3 -c \
            'import json; print(json.load(open("/app/deploy_stamp.json")).get("commit") or "")' \
            2>/dev/null | head -1)"
        if [[ -n "$out" ]]; then
            printf '%s\n' "$out"
            return 0
        fi
        sleep 2
    done
    return 0
}

# 应用层容器集合（发布断言的作用域）
QM_APP_CONTAINERS="quantmind quantmind-celery quantmind-celery-beat"

# 发布断言核心（组合原语）：三应用容器零代码挂载 + 主容器运行态戳 == head_sha。
# 通过 → stdout 空、rc 0；失败 → stdout 为原因、rc 1。回滚/报错文案由调用方决定。
qm_release_verify_runtime() {
    local project_dir="$1" head_sha="$2"
    local container out
    for container in $QM_APP_CONTAINERS; do
        if ! docker inspect "$container" >/dev/null 2>&1; then
            printf '容器 %s 不存在' "$container"
            return 1
        fi
        out="$(qm_code_mounts_of "$container" "$project_dir")"
        if [[ -n "$out" ]]; then
            printf '容器 %s 仍挂载代码路径：%s' "$container" "$(printf '%s' "$out" | tr '\n' ' ')"
            return 1
        fi
    done
    local stamp
    stamp="$(qm_runtime_stamp_commit quantmind)"
    if [[ -z "$stamp" ]]; then
        printf '容器内 /app/deploy_stamp.json 缺失或无 commit 字段（镜像未按 P2-6 烘焙？）'
        return 1
    fi
    if [[ "$stamp" != "$head_sha" ]]; then
        printf '运行态戳 %s ≠ 检出 %s' "${stamp:0:12}" "${head_sha:0:12}"
        return 1
    fi
    return 0
}

# 构建 minibt 运行时镜像（AI-IDE / 回测中心模块型策略用；compose 不管它）。
# 用法: qm_build_minibt_runner_if_needed <project_dir>
#   - 镜像缺失，或 minibt/ + Dockerfile/构建脚本指纹变化 → 构建；
#   - 失败只警告不阻断（离线机无需 minibt 时仍可完成整机部署）；
#   - 成功写 data/.minibt_runner.sha 指纹，纯代码更新不重复构建。
qm_build_minibt_runner_if_needed() {
    local project_dir="${1:-${PROJECT_DIR:-}}"
    [[ -n "$project_dir" ]] || { printf '[qm-release] 警告: 缺 project_dir，跳过 minibt runner 构建\n' >&2; return 1; }
    _qm_minibt_log() {
        if declare -F log >/dev/null 2>&1; then log "$@"; else printf '[qm-release] %s\n' "$@"; fi
    }
    if [[ "${SKIP_MINIBT_RUNNER_BUILD:-false}" == true ]]; then
        _qm_minibt_log "跳过 minibt runner 镜像构建（SKIP_MINIBT_RUNNER_BUILD=true）"
        return 0
    fi
    local image_tag="${MINIBT_RUNNER_TAG:-quantmind-minibt-runner:latest}"
    local marker_dir="$project_dir/data"
    local marker="$marker_dir/.minibt_runner.sha"
    local fp have_fp='' has_image=false
    fp="$(cd "$project_dir" && find minibt docker/Dockerfile.minibt-runner docker/build_minibt_runner.sh \
        -type f ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 2>/dev/null \
        | sort -z | xargs -0 sha256sum 2>/dev/null | sha256sum | awk '{print $1}')"
    [[ -f "$marker" ]] && have_fp="$(cat "$marker" 2>/dev/null || true)"
    if docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | grep -qx "$image_tag"; then
        has_image=true
    fi
    if [[ "$has_image" == true && -n "$fp" && "$have_fp" == "$fp" ]]; then
        _qm_minibt_log "minibt runner 镜像已是最新（$image_tag），跳过"
        return 0
    fi
    local reason='镜像不存在'
    [[ "$has_image" == true ]] && reason='minibt 源码/构建脚本指纹变化'
    _qm_minibt_log "构建 minibt runner 镜像（$reason）: $image_tag（需 PyPI 访问）"
    if ( cd "$project_dir" && MINIBT_RUNNER_TAG="$image_tag" bash docker/build_minibt_runner.sh ); then
        mkdir -p "$marker_dir"
        printf '%s\n' "$fp" > "$marker"
        _qm_minibt_log "minibt runner 镜像就绪：$image_tag"
        return 0
    fi
    _qm_minibt_log "警告：minibt runner 镜像构建失败——minibt 策略/AI-IDE 回测暂不可用；可手动 bash docker/build_minibt_runner.sh 重试"
    return 1
}

# ── 部署环境护栏（2026-12-01 事故沉淀）────────────────────────────────────
# 事故：.env 被模板逐字节覆盖，HUNTLY_*/TDX_BRIDGE_URL/TOKEN/DEEPSEEK_API_KEY 全丢，
# 表现为 Huntly 登录 500、桥查询 Illegal header；DSH_TRUSTED_HOSTS 为空导致
# 局域网 IP 访问 QuantBot 被 trusted-host 围栏拦截。本函数只做「检测 + 备份 + 补默认」，
# 绝不整体覆盖 .env。

# 0) 宿主机项目绝对路径：Docker-out-of-Docker 的训练/脚本子容器用它做 bind mount
#    source。.env 模板里的 "." 会被容器内 cwd 解析成 /app，宿主机 daemon 找不到
#    /app/docker/training/*.py 就会自动建目录，训练容器启动报 "not a directory"。
qm_ensure_host_project_path() {
    local project_dir="$1"
    local env_file="$project_dir/.env"
    [[ -f "$env_file" ]] || return 0

    local project_abs current
    project_abs="$(cd "$project_dir" && pwd -P)"
    current="$(grep -E '^[[:space:]]*HOST_PROJECT_PATH=' "$env_file" 2>/dev/null \
        | tail -1 | cut -d= -f2- | tr -d "\"' " || true)"

    # 绝对路径且真实存在：尊重用户自定义（软链/数据盘挂载），仅在指向别处时提示。
    if [[ "$current" == /* && "$current" != "/app" && "$current" != /app/* && -d "$current" ]]; then
        local current_abs
        current_abs="$(readlink -f "$current" 2>/dev/null || echo "$current")"
        if [[ "$current_abs" != "$project_abs" ]]; then
            printf '[qm-release] 提示: HOST_PROJECT_PATH=%s 与当前项目目录 %s 不一致（保留用户配置）\n' \
                "$current" "$project_abs" >&2
        fi
        return 0
    fi

    sed -i '/^[[:space:]]*HOST_PROJECT_PATH=/d' "$env_file"
    {
        printf '\n# 宿主机项目绝对路径（训练容器 bind mount source；部署脚本自动维护）\n'
        printf 'HOST_PROJECT_PATH=%s\n' "$project_abs"
    } >> "$env_file"
    printf '[qm-release] HOST_PROJECT_PATH 已修正为 %s（原值: %s）\n' \
        "$project_abs" "${current:-未设置}" >&2
}

# 1) .env 防覆盖提示 + DSH_TRUSTED_HOSTS 自动补齐。
qm_env_guard() {
    local project_dir="$1"
    local env_file="$project_dir/.env"
    local example="$project_dir/.env.example"
    [[ -f "$env_file" ]] || return 0

    qm_ensure_host_project_path "$project_dir"

    if [[ -f "$example" ]] && cmp -s "$env_file" "$example"; then
        # 每天最多备份一次，避免定时升级反复堆积 .template-copy.*
        local last_bak
        last_bak="$(ls -1t "${env_file}".template-copy.* 2>/dev/null | head -1 || true)"
        if [[ -z "$last_bak" ]] || [[ -n "$(find "$last_bak" -mtime +0 2>/dev/null)" ]]; then
            local bak
            bak="${env_file}.template-copy.$(date +%Y%m%d%H%M%S)"
            cp -p "$env_file" "$bak" 2>/dev/null || true
            printf '[qm-release] 警告: .env 与 .env.example 逐字节一致（疑似被模板覆盖），已备份: %s\n' "$bak" >&2
        else
            printf '[qm-release] 警告: .env 与 .env.example 逐字节一致（疑似被模板覆盖；24h 内已有备份 %s）\n' "$last_bak" >&2
        fi
        printf '[qm-release]   请核对 HUNTLY_USERNAME/PASSWORD、TDX_BRIDGE_URL/TOKEN、DEEPSEEK_API_KEY 等自定义键是否丢失\n' >&2
    fi

    if ! grep -qE '^[[:space:]]*DSH_TRUSTED_HOSTS=[^[:space:]]' "$env_file" 2>/dev/null; then
        local ip
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
        if [[ -n "$ip" ]]; then
            sed -i '/^[[:space:]]*DSH_TRUSTED_HOSTS=/d' "$env_file"
            {
                printf '\n# dsh（QuantBot）浏览器访问白名单（部署脚本自动补齐 LAN IP；多网卡/域名请手动追加）\n'
                printf 'DSH_TRUSTED_HOSTS=%s\n' "$ip"
            } >> "$env_file"
            printf '[qm-release] DSH_TRUSTED_HOSTS 为空，已自动补 %s（QuantBot 可直接用局域网 IP 访问）\n' "$ip" >&2
        fi
    fi
}

# 2) models 目录治理：docker 首次会把缺失的 bind 源建成 root 空目录；
#    数据盘迁移场景 models 应为软链（与 data/ 同款）。只创建/提示，不动用户数据。
qm_ensure_models_dir() {
    local project_dir="$1"
    local models="$project_dir/models"
    if [[ -L "$models" ]]; then
        local target
        target="$(readlink -f "$models" 2>/dev/null || true)"
        if [[ -n "$target" && -d "$target" ]]; then
            printf '[qm-release] models 软链 → %s\n' "$target" >&2
        else
            printf '[qm-release] 警告: models 软链目标不存在: %s（模型管理将为空的）\n' "${target:-?}" >&2
        fi
        return 0
    fi
    if [[ ! -d "$models" ]]; then
        mkdir -p "$models"
        if [[ -n "${SUDO_USER:-}" ]]; then
            chown "$SUDO_USER":"$(id -gn "$SUDO_USER" 2>/dev/null || echo "$SUDO_USER")" "$models" 2>/dev/null || true
        fi
        printf '[qm-release] 已创建 models/（模型放入 models/users/<tenant>/<user>/）\n' >&2
        return 0
    fi
    if [[ -z "$(ls -A "$models" 2>/dev/null)" ]]; then
        printf '[qm-release] 提示: models/ 为空。模型应放 models/users/<tenant>/<user>/；模型在数据盘时改用软链：\n' >&2
        printf '  rmdir models && ln -s /path/to/models models && docker compose up -d --no-deps --force-recreate quantmind celery-worker celery-beat\n' >&2
    fi
}

# 3) 部署后端到端体检（统一在 quantmind 容器内经 compose 网络探测，
#    兼容「update.sh 在 updater 容器内运行」的场景）。返回失败项数量。
qm_probe_endpoints() {
    local fails=0 name url
    local -A probes=(
        [api]="http://127.0.0.1:8000/health"
        [engine]="http://127.0.0.1:8001/health"
        [trade]="http://127.0.0.1:8002/health"
        [stream]="http://127.0.0.1:8003/health"
        [rsshub]="http://quantmind-rsshub:1200/healthz"
        [dsh]="http://dsh:8088/"
        [huntly]="http://quantmind-huntly/api/health"
    )
    for name in api engine trade stream rsshub dsh huntly; do
        url="${probes[$name]}"
        if [[ "$name" == "dsh" ]]; then
            # dsh 对非白名单 Host（容器内访问 dsh:8088）返回 401 认证页——
            # 能返回任何 HTTP 状态码即证明 nginx 存活；不能当失败。
            if docker exec quantmind curl --silent --max-time 4 "$url" >/dev/null 2>&1; then
                printf '[qm-release]   体检 %-8s OK  %s（401 认证页=存活）\n' "$name" "$url" >&2
            else
                printf '[qm-release]   体检 %-8s FAIL %s\n' "$name" "$url" >&2
                fails=$((fails + 1))
            fi
        elif docker exec quantmind curl --fail --silent --max-time 4 "$url" >/dev/null 2>&1; then
            printf '[qm-release]   体检 %-8s OK  %s\n' "$name" "$url" >&2
        else
            printf '[qm-release]   体检 %-8s FAIL %s\n' "$name" "$url" >&2
            fails=$((fails + 1))
        fi
    done
    return "$fails"
}
