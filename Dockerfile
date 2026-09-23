FROM python:3.12-slim AS app_base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --default-timeout=1000 --no-cache-dir -r requirements.txt
# rarfile 负责格式校验与安全枚举，unar 提供 RAR4/RAR5 的实际解压后端。
RUN apt-get update \
    && apt-get install -y --no-install-recommends unar \
    && rm -rf /var/lib/apt/lists/*
# Playwright 只安装 Python 包不会携带 Chromium；淘宝与 Amazon 采集需要镜像内的无头浏览器。
RUN python -m playwright install --with-deps chromium
RUN mkdir -p /data/storage
COPY . .

# 淘宝专用镜像层只供 Docker override 使用，不改变默认 API/Amazon 运行镜像。
FROM app_base AS taobao_runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth x11-utils openbox x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*
RUN chmod +x /app/deploy/taobao-browser/start-desktop.sh

# 默认构建目标保持原有应用运行环境，Amazon 抓取不加载 noVNC/Xvfb 配置。
FROM app_base AS app_runtime
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
