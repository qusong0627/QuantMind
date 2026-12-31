# 1. Pull down your Azure Container Registry image
FROM rdagentappregistry.azurecr.io/rd-agent-mle:20250623

# 2. (Optional) install any additional tools you need
#    e.g. git, bash-completion, etc.
# RUN apt update && \
#     apt install -y git bash-completion && \
#     rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list.d/ubuntu.sources; do \
        [ -f "$f" ] && sed -i -E 's/(deb|security)\.debian\.org/mirrors.tuna.tsinghua.edu.cn/g; s/(archive|security)\.ubuntu\.com/mirrors.tuna.tsinghua.edu.cn/g; s/mirrors\.aliyun\.com/mirrors.tuna.tsinghua.edu.cn/g' "$f"; \
    done; \
    apt update && \
    apt install -y git bash-completion
