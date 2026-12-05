"""本地训练 HOST_PROJECT_PATH 闸门的纯函数测试。"""

import pytest

from backend.shared.host_path_guard import validate_host_project_path


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "/opt/quantmind",
        "/home/zbox/projects/quantmind",
        "/data/quantmind",
        "/",
    ],
)
def test_accepts_empty_or_absolute_host_path(value):
    assert validate_host_project_path(value) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        ".",
        "quantmind",
        "../quantmind",
        "/app",
        "/app/docker/training",
    ],
)
def test_rejects_container_or_relative_path(value):
    error = validate_host_project_path(value)
    assert error is not None
    assert error.startswith("host_project_path_invalid:")
