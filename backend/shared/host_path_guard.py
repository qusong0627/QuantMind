"""本地 Docker 训练的宿主机路径闸门。

Docker-out-of-Docker 场景下，训练容器 bind mount 的 source 由宿主机 Docker
daemon 解析，而不是由 API 容器解析。``HOST_PROJECT_PATH=.`` 在容器内会被
解析成 ``/app``；宿主机上不存在该目录时 Docker 会自动建一个空目录，随后把
``/app/docker/training/preprocessing.py`` 之类的目录挂到文件上，训练容器启动
直接报 ``not a directory``（2026-12-05 实录）。

这里做纯字符串校验，便于在提交训练前快速返回 422，而不是让容器起不来。
空值放行：免 Docker 的本机直跑（process executor）与测试路径不依赖该变量。
"""

from __future__ import annotations


def validate_host_project_path(raw: str | None) -> str | None:
    """校验 ``HOST_PROJECT_PATH``；返回错误文案，合法或空值返回 ``None``。"""
    value = str(raw or "").strip()
    if not value:
        return None
    if not value.startswith("/"):
        return (
            "host_project_path_invalid: HOST_PROJECT_PATH 必须是宿主机项目绝对路径"
            f"（当前={value!r}）。请在 .env 设置为实际部署目录（如 /opt/quantmind），"
            "然后执行 docker compose up -d --no-deps --force-recreate "
            "quantmind celery-worker"
        )
    if value == "/app" or value.startswith("/app/"):
        return (
            "host_project_path_invalid: HOST_PROJECT_PATH 不能是容器内路径 /app"
            "（Docker daemon 在宿主机上解析该路径，训练容器会启动失败）。"
            "请在 .env 设置为宿主机实际部署目录，并重建 quantmind/celery-worker"
        )
    return None
