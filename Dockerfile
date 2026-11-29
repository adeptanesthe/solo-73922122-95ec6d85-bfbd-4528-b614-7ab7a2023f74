FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY seed ./seed

# SQLite 数据文件持久化到挂载卷
RUN mkdir -p /data
ENV LN_DB_PATH=/data/lightning.db
EXPOSE 8000

# 先幂等写入合成通道，再启动 API
CMD ["sh", "-c", "python -m seed.init_db && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
