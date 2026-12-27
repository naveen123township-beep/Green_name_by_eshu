FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    JNL_DATA_DIR=/data \
    JNL_LOGIN_CONCURRENCY=500 \
    JNL_JOIN_CONCURRENCY=1000 \
    JNL_LOGIN_MIN_INTERVAL=0.01 \
    JNL_LOGIN_START_INTERVAL=0.02 \
    JNL_LOGIN_MAX_INTERVAL=1.0 \
    JNL_WORKSHOP_HOST=clientbp.freefireind.in \
    JNL_TLS_VERIFY=1

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN chmod +x /app/docker-entrypoint.sh \
    && mkdir -p /data

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:' + os.environ.get('PORT', '8765') + '/healthz', timeout=4)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
