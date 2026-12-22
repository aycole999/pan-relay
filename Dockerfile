FROM python:3.11-slim

WORKDIR /app

# 设置环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

# 是否一并安装远程 MCP Server 依赖（默认 1，纯 Web 可设为 0）
ARG INSTALL_MCP=1

# 安装系统基础工具（时区、健康检查所需 curl 与服务端加密改包所需 7zip）
RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    curl \
    7zip \
    && rm -rf /var/lib/apt/lists/*

# 安装核心与可选 MCP 依赖
COPY requirements.txt requirements-mcp.txt ./
RUN pip install --no-cache-dir --default-timeout=100 -i https://mirrors.aliyun.com/pypi/simple/ -r requirements.txt \
    && if [ "$INSTALL_MCP" = "1" ]; then \
         pip install --no-cache-dir --default-timeout=100 -i https://mirrors.aliyun.com/pypi/simple/ -r requirements-mcp.txt; \
       fi

# 复制项目代码并注册容器内 CLI / MCP 入口
COPY . .
RUN mkdir -p /app/data /app/logs \
    && chmod 700 /app/data \
    && chmod +x /app/panrelay_cli.py /app/panrelay_mcp.py \
    && ln -sf /app/panrelay_cli.py /usr/local/bin/panrelay \
    && ln -sf /app/panrelay_mcp.py /usr/local/bin/panrelay-mcp

# 暴露默认 Web 端口（MCP 服务在 compose 中使用 5005）
EXPOSE 5004

# 健康检查改探 /api/v1/status，即使开启 API_ONLY 关闭前台仍保持准确
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:5004/api/v1/status || exit 1

# 生产采用单 Worker 多线程 Gunicorn（避免 APScheduler 定时任务与内存限流多份冲突；300s 超时适配 200MB 视频/压缩包上传）
CMD ["gunicorn", "-w", "1", "--threads", "16", "-k", "gthread", "--bind", "0.0.0.0:5004", "--timeout", "300", "app:app"]
