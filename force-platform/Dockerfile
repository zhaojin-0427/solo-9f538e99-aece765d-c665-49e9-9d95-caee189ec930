FROM python:3.11-slim

# strace 供“旧连接仍在供数”的系统调用级复现；
# curl 供容器内健康检查与自测
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace curl procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/force-platform
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
COPY meters/ ./meters/
COPY scripts/ ./scripts/
RUN chmod +x ./scripts/*.sh 2>/dev/null || true

# 仪表与看板共用一个 socket 目录卷
ENV SOCKET_DIR=/var/run/force \
    CONTROL_DIR=/var/run/force/control \
    STATE_FILE=/var/run/force/state.json \
    PYTHONUNBUFFERED=1

EXPOSE 8080
CMD ["python3", "app/server.py"]
