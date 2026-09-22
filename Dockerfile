FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --default-timeout=1000 --no-cache-dir -r requirements.txt
# Playwright 只安装 Python 包不会携带 Chromium；淘宝与 Amazon 采集需要镜像内的无头浏览器。
RUN python -m playwright install --with-deps chromium
RUN mkdir -p /data/storage
COPY . .
CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
