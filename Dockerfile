FROM python:3.12-slim AS app_base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# 1. 配置 Playwright 國內鏡像加速（大幅縮短 Chromium 下載耗時）
ENV PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright/

WORKDIR /app

# 2. 替換清華 Debian 源（加速 apt-get），並安裝 unar 解壓縮後端
# rarfile 負責格式校驗與安全枚舉，unar 提供 RAR4/RAR5 的實際解壓後端。
RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's/deb.debian.org/mirrors.tuna.tsinghua.edu.cn/g' /etc/apt/sources.list.d/debian.sources; \
    else \
        sed -i 's/deb.debian.org/mirrors.tuna.tsinghua.edu.cn/g' /etc/apt/sources.list; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends unar fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

# 3. 安裝 Python 依賴
COPY requirements.txt .
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --default-timeout=1000 --no-cache-dir -r requirements.txt

# 4. Playwright 只安裝 Python 包不會攜帶 Chromium；淘寶與 Amazon 採集需要鏡像內的無頭瀏覽器。
RUN python -m playwright install --with-deps chromium

# Printed product names are checked locally, independently of model confidence.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /data/storage
COPY . .

# 淘寶專用鏡像層只供 Docker override 使用，不改變默認 API/Amazon 運行鏡像。
FROM app_base AS taobao_runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth x11-utils openbox x11vnc novnc websockify \
    && rm -rf /var/lib/apt/lists/*
RUN chmod +x /app/deploy/taobao-browser/start-desktop.sh

# 默認構建目標保持原有應用運行環境，Amazon 抓取不加載 noVNC/Xvfb 配置。
FROM app_base AS app_runtime
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
