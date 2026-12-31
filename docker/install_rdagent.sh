#!/bin/bash
# Install rd-agent if the source was copied into the image (optional for OSS builds)
set -e

RD_DIR="${RD_AGENT_SRC:-/app/rd-agent}"

if [ -f "$RD_DIR/pyproject.toml" ] || [ -f "$RD_DIR/setup.py" ]; then
    echo "rd-agent found at $RD_DIR, installing..."
    PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple/}"
    PIP_HOST="${PIP_TRUSTED_HOST:-pypi.tuna.tsinghua.edu.cn}"
    SETUPTOOLS_SCM_PRETEND_VERSION_FOR_RDAGENT=0.1.dev1 \
        python -m pip install --no-cache-dir --root-user-action=ignore \
            -i "$PIP_INDEX" --trusted-host "$PIP_HOST" "$RD_DIR"
    rm -rf "$RD_DIR"
    echo "rd-agent installed successfully."
else
    echo "rd-agent not found at $RD_DIR, skipping installation."
    echo "To enable Alpha Agent factor evolution, clone rd-agent into the project root."
fi
