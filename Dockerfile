FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DB_PATH=/data/coating.db

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用与可试跑脚本
COPY app ./app
COPY scripts ./scripts

RUN mkdir -p /data

EXPOSE 8000

# 容器内直接用 uvicorn 启动；compose 还会配置 healthcheck。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
