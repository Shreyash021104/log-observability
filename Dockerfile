# One image runs every LogScope component; docker-compose.yml picks which one
# with the command (ingest, indexer, alerter, dashboard, demo).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 logscope && mkdir -p logs && chown logscope logs
USER logscope

CMD ["python", "-m", "app"]
