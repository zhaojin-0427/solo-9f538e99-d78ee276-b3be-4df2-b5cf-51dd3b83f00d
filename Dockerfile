FROM python:3.11-slim

# 运行环境：FastAPI + Uvicorn，SQLite 为 Python 标准库自带。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TOY_DB_PATH=/app/data/toy_exchange.db \
    SEED_ON_START=1 \
    MAX_HOUSEHOLDS=12 \
    COUNTER_SLOT_COUNT=8 \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# 先装依赖，利用 Docker 层缓存。
COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# 复制应用代码。
COPY app ./app

# SQLite 数据目录（compose 中挂载命名卷 toy-data）。
RUN mkdir -p /app/data

EXPOSE 8000

# 容器健康检查：与 compose healthcheck 等价的内置兜底。
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
