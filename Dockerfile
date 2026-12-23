FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Run as an unprivileged user (uid 10001), never as root
RUN groupadd --gid 10001 bot && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin bot

COPY requirements.txt requirements.lock ./
RUN pip install -r requirements.lock

COPY app/ ./app/

RUN mkdir -p /app/data && chown -R bot:bot /app/data

USER bot

HEALTHCHECK --interval=20s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import os,sys,time; db=(os.getenv('DB_PATH') or '/app/data/esim_bot.db'); hb='/tmp/dukabot_heartbeat'; ok=os.path.exists(db) and os.path.exists(hb) and (time.time()-os.path.getmtime(hb))<120; sys.exit(0 if ok else 1)"

CMD ["python", "-m", "app.main"]
