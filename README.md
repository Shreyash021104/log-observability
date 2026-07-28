# LogScope — Log Aggregation & Observability Pipeline

A self-built mini-Datadog: sample services emit structured logs, a lightweight agent ships
them through a **buffered streaming pipeline**, they're indexed for **full-text search**,
and a live dashboard shows volume/error-rate trends with **threshold alerting** on error
spikes.

<p align="center">
  <img src="docs/demo.gif" alt="Logs flowing through the pipeline into the dashboard, full-text search, and an error-spike alert firing" width="100%" />
  <br>
  <em>Live log volume & error-rate charts, full-text log explorer, and a threshold alert firing on a deliberate error spike. (<a href="docs/demo.mp4">full-quality video</a>)</em>
</p>

## The problem this is built around

Observability tooling is something every engineer uses daily and almost none have built.
Shipping logs from many services into one searchable, alertable place sounds simple until
you hit the real constraints this project is designed around:

1. **Ingestion spikes can't block producers.** If a burst of logs hit the database
   directly, a slow write would back-pressure the very services you're trying to observe.
   The fix is a **buffer**: producers write to a Redis Stream and return immediately; the
   indexer drains it at its own pace. The database taking a burst is now the *buffer's*
   problem, not the app's.
2. **No log can be silently lost.** The buffer is a Redis Stream **consumer group**, giving
   at-least-once delivery: the indexer acks only after a successful write, so a crash
   mid-batch redelivers instead of dropping.
3. **Search has to be real.** "grep across files" doesn't scale. Logs are indexed into
   Postgres with a **GENERATED `tsvector` + GIN index**, giving true full-text search
   (`websearch_to_tsquery`) plus fast time-bucketed aggregation.
4. **Alerts must be timely but not spammy.** A worker runs a windowed aggregation
   ("errors in the last 5 min") on a schedule and fires a webhook past a threshold — with a
   **cooldown** so one incident doesn't produce a hundred alerts.

## Architecture

```
 sample svc ─┐   (writes NDJSON
 sample svc ─┼──  to log files)      ┌──────────────┐        ┌──────────────────┐
 sample svc ─┘         │             │  Ingest API  │        │   Redis Stream    │
                       ▼             │  (FastAPI)   │  XADD  │  (buffer, consumer│
                 ┌───────────┐  POST │  parse JSON, ├───────▶│   group, MAXLEN)  │
                 │   Agent    ├──────▶│  no DB work  │        └─────────┬─────────┘
                 │ (tail -f,  │NDJSON └──────────────┘                  │ XREADGROUP
                 │  batch)    │                                         ▼
                 └───────────┘                             ┌────────────────────────┐
                                                           │  Indexer (batch write,  │
                                                           │  ack on success)        │
                                                           └───────────┬────────────┘
                                                                       ▼
                                                        ┌───────────────────────────┐
                                                        │  Postgres  (tsvector + GIN │
                                                        │  full-text, time buckets)  │
                                                        └───────┬─────────────┬──────┘
                                                                ▼             ▼
                                                   ┌────────────────┐  ┌──────────────────┐
                                                   │ Dashboard      │  │ Alerter (cron:   │
                                                   │ volume/errors, │  │ errors/5min >    │
                                                   │ log explorer   │  │ threshold → hook)│
                                                   └────────────────┘  └──────────────────┘
```

## Adapted stack (and why)

The guide's reference stack is Fluent Bit + Kafka + Elasticsearch. This build keeps the
**exact same architecture** with lighter, dependency-free substitutes so it runs on a
laptop with no Docker:

| Role | Guide's suggestion | This build | Why |
|---|---|---|---|
| Log shipping | Fluent Bit | Custom Python file-tailing agent | Same job (tail, batch, ship); no extra runtime |
| Buffer | Kafka | **Redis Streams** (consumer group) | Guide's stated lighter option; same at-least-once semantics |
| Index/search | Elasticsearch | **Postgres full-text** (`tsvector`+GIN) | Real full-text + aggregation at this scale, no ES cluster to run |
| Dashboard | Grafana/React | FastAPI + Chart.js | Self-contained, purpose-built for this data |
| Alerting | cron worker | scheduled worker + webhook | Same design |

Everything is Python (FastAPI, `psycopg`, `redis-py`), so the whole pipeline is one venv.

## The hardest decisions

### 1. The buffer is the point
Producers never touch Postgres. They POST to the ingest API, which only validates JSON and
`XADD`s to the stream — an O(1) op. This decouples ingestion rate from indexing rate, so a
10× log burst grows the *buffer* (bounded by `MAXLEN`) instead of stalling producers or
melting the database.

### 2. At-least-once, and why duplicates are fine here
The indexer reads with a **consumer group**, writes a batch, then `XACK`s. Crash before the
ack → the batch is redelivered on restart. I deliberately *don't* deduplicate: a repeated
log line is harmless, so exactly-once machinery would be complexity for no benefit. (Contrast
with the billing webhook in Project 5, where duplicates *do* matter and idempotency is
mandatory — knowing when you need it is the point.)

### 3. "Buffer depth" must mean lag, not size
My first dashboard showed `XLEN` as buffer depth — but acked messages stay in the stream, so
it only ever grew. The meaningful signal is **`XPENDING`** (delivered-but-unacked), which is
~0 when the indexer keeps up and climbs when it falls behind. That's the number that tells
you the pipeline is healthy.

### 4. Postgres full-text instead of Elasticsearch
A `search tsvector GENERATED ALWAYS AS (to_tsvector('english', message)) STORED` column with
a GIN index gives real ranked full-text search via `websearch_to_tsquery`, and `date_bin`
gives cheap time-bucketed volume/error aggregation. For a portfolio-scale pipeline that's
the right call: all the capability, none of the operational weight of an ES cluster.

## Verifying it yourself

Tests run against **real** Postgres and Redis — the whole value is the pipeline, so mocks
would prove nothing:

```bash
python scripts/migrate.py
python -m pytest -q
```

They cover: alert threshold+cooldown logic (unit), ingest parsing of JSON arrays and NDJSON
(unit), Postgres full-text search / level filtering / error-count / time-bucket aggregation
(integration), and the end-to-end path — a log published to the stream is drained by the
indexer into Postgres and becomes searchable, then a second drain finds nothing (acked).

## Running locally

Requires Python 3.11+, PostgreSQL, and Redis (`brew install postgresql@16 redis && brew
services start postgresql@16 && brew services start redis`).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/migrate.py          # create db + schema + full-text indexes
python scripts/devrun.py           # run the WHOLE pipeline (ingest, indexer, alerter,
                                   # dashboard, 3 sample services, agent)
# open the dashboard:
open http://localhost:8080
# in another terminal, trip the alert:
python scripts/spike.py 60         # 60 error logs → error rate spikes → alert fires
```

To wire real Slack alerts, set `ALERT_WEBHOOK` to a Slack incoming-webhook URL; otherwise
alerts print to stdout (stub mode).

## Run a single component

```bash
python -m app ingest        # ingest API        python -m app dashboard
python -m app indexer       # stream → Postgres  python -m app alerter
python -m app sample api 6 0.04   # a fake service: 6 logs/s, 4% errors
python -m app agent               # tail logs/*.log → ingest
```

## What I'd change at 10× scale

- **Kafka over Redis Streams** once throughput or retention outgrows a single Redis — the
  consumer-group model ports directly.
- **ClickHouse or Elasticsearch** if log volume outgrows Postgres full-text; the indexer is
  the only component that would change.
- **Multiple indexer replicas** — the consumer group already load-balances across
  consumers, so this is horizontal out of the box.
- **Partition the `logs` table by day** and age out old partitions, instead of one big table.
- **Trace correlation**: every log already carries a `trace_id`, so linking to the
  distributed traces from Project 4 is a join away.

## License

MIT
