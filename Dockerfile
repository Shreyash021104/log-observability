# One image runs every LogScope component; docker-compose.yml picks which one
# with the command (ingest, indexer, alerter, dashboard, demo).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# psycopg (pure Python build in requirements.txt) needs the libpq client library.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 logscope && mkdir -p logs && chown logscope logs
USER logscope

CMD ["python", "-m", "app"]
