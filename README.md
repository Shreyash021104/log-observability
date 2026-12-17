# LogScope

Self-hosted logs and alerts on just Postgres and Redis: ship any log file
(JSON, Docker, nginx, syslog or plain text), search it, watch it live in the
browser or your terminal, turn any search into an alert, cap what each sender may send, and keep disk use bounded with
day-by-day retention.

## Quick start (one command, no API keys)

```bash
git clone https://github.com/Shreyash021104/log-observability && cd log-observability
docker compose up --build
# open http://localhost:8080
```

This starts Postgres, Redis, the ingest API, indexer, alerter and dashboard,
plus five fake services (JSON, an nginx access log, Python text logs) and the shipping agent so there is data to look at
right away. Logs are kept for 7 days (`RETENTION_DAYS=7 docker compose up` to
change it). Leave out the demo data with `docker compose up --build --scale demo=0`
and point your own agent at `http://localhost:8081/ingest`. Ports listen on
127.0.0.1 only, and nothing leaves your machine. To expose it, see
[API keys](#lock-it-down-with-api-keys). CI boots this exact stack on every
pull request and checks that logs become searchable.

<p align="center">
  <img src="docs/demo.gif" alt="Logs flowing through the pipeline into the dashboard, full-text search, and an error-spike alert firing" width="100%" />
  <br>
  <em>Live log volume & error-rate charts, full-text log explorer, and a threshold alert firing on a deliberate error spike. (<a href="docs/demo.mp4">full-quality video</a>)</em>
</p>

## Ship any log file

Point the agent at the files you already have. It works out the format line by
line, keeps stack traces together, and never drops a line it cannot parse: the
worst case is a plain-text log with the whole line as its message.

```bash
python -m app agent /var/log/myapp.log                              # auto-detect, service "myapp"
python -m app agent --format nginx --service web /var/log/nginx/access.log
python -m app agent --format docker /var/lib/docker/containers/*/*-json.log
curl -X POST "localhost:8081/ingest?format=auto&service=cron" --data-binary @/var/log/cron.log
```

| Format | What it reads | What you get |
|---|---|---|
| `json` | Any JSON object per line: pino/bunyan, zap, logrus, winston, structlog, `journalctl -o json` | `msg`/`message`/`MESSAGE`, `level` (also pino's 30/40/50 and syslog `PRIORITY`), `time`/`ts` (ISO or epoch s/ms/us), `service`/`name`/`_SYSTEMD_UNIT`, `trace_id`/`traceId`; every other key becomes a field (nested keys as `err.type`) |
| `docker` | Docker's default json-file driver (`{"log":..,"stream":..,"time":..}`) | The inner line parsed again, so a JSON app in a container keeps its fields; `stream` field; service is the short container id |
| `logfmt` | `time=... level=warn msg="slow query" duration=1.8s` | Same mapping as JSON |
| `nginx` | nginx or Apache combined/common access logs | `method`, `path`, `status`, `bytes`, `remote_addr`, `user_agent`; 5xx is error, 4xx is warn |
| `syslog` | `Dec 16 12:00:00 web1 sshd[2211]: ...` | Service from the program name, `host` and `pid` fields |
| `text` | Anything else, like Python's `2026-12-16 12:00:01,377 ERROR ...` | Leading timestamp and level word recognised, `trace_id=...` picked up |

**Stack traces become one log.** A line that is indented, starts with
`Traceback`, `Caused by:` or `... 3 more`, or (after a timestamped line) does
not start a new timestamped line, is glued to the log before it. So a Python
`logger.exception()` is one error with its whole traceback in the drawer, not
seven separate info lines. Records are capped at 500 lines; `--no-multiline`
turns joining off. JSON and access-log lines never take unindented
continuations.

**Try it before you ship it.** The dashboard's **Add a log source** panel
takes a few pasted lines (or one of six examples), shows exactly how each will
be stored, and prints the agent and curl commands to use.

<p align="center">
  <img src="docs/log-sources.png" alt="Add a log source panel: nine pasted Python log lines parsed into three logs, the error keeping its seven-line traceback, next to the agent and curl commands" width="100%" />
  <br>
  <em>Real screenshot from a local run: nine Python log lines became three logs; the error keeps its traceback.</em>
</p>

| Agent option | Env var | Default |
|---|---|---|
| `--format F` | `AGENT_FORMAT` | `auto` (`json`, `docker`, `logfmt`, `nginx`, `syslog`, `text`) |
| `--service NAME` | `AGENT_SERVICE` | the file name without extension |
| `--no-multiline` | `AGENT_MULTILINE=false` | joining on |

| Endpoint | What it does |
|---|---|
| `POST /ingest?format=F&service=NAME` | Raw text body (max 5 MB), parsed and joined like the agent does. Without `format`, `/ingest` still expects LogScope JSON as before |
| `POST /api/sources/preview` | `{"text": "...", "format": "auto", "service": "x"}` returns how each record would be stored. Stores nothing; max 64 KB; needs a read key once reads are locked |

Parsing cost, measured on one core of a 2.3 GHz Xeon (Python 3.13): about
43,000 nginx lines, 61,000 JSON lines and 77,000 plain-text lines per second.

Limits worth knowing: only one format per agent process (run a second agent
for a second kind of file), no custom regex patterns yet, and syslog lines
carry no year, so the current year is assumed.

## Watch logs live (live tail)

Press **▶ Live** in the log explorer and new logs that match the current search
stream in as they are indexed, newest on top, about a second after they are
written. Every filter works while live: search words, service, level, field
chips and trace. Change a filter and the stream follows the new search.

<p align="center">
  <img src="docs/live-tail.png" alt="The log explorer in live mode, showing only error logs from every service streaming in, with a Live status bar, the rate in lines per second and a Pause button" width="100%" />
  <br>
  <em>Live tail of errors from all five demo services (a real screenshot of <code>docker compose up</code>).</em>
</p>

- **Pause** stops the table moving so you can read; new lines wait (up to
  5,000) and appear when you resume. Click any line to open its details.
- `live=1` is part of the page link, so **Copy link** shares a live view.
- When more than 500 lines a second match, LogScope shows the newest 500 each
  second and says how many it skipped, instead of falling behind. Narrow the
  search to see every line. (CloudWatch Live Tail samples above 500 events a
  second; Datadog Live Tail samples too.)
- If the connection drops, the page reconnects and carries on from the last
  line it saw, so nothing is shown twice or missed.

The same stream works from a terminal, like `tail -f` across all your services:

```bash
python -m app tail --level error              # every new error, from every service
python -m app tail timeout -s checkout -f region=eu
python -m app tail --json | jq .message       # one JSON object per line
LOGSCOPE_READ_KEY=lsk_... python -m app tail --url https://logs.example.com
```

Under the hood it is one endpoint, `GET /api/tail`, which takes the same
filters as `/api/search` and answers with
[Server-Sent Events](https://html.spec.whatwg.org/multipage/server-sent-events.html):
`hello`, then `logs` batches carrying a `cursor`, `skipped` when lines were
left out, and `end` after an hour (pass `after=<cursor>` to resume with no gap).
It is plain HTTP, so it passes through ordinary reverse proxies (it sends
`X-Accel-Buffering: no` for nginx) and the read key goes in a normal header.
Grafana's live tailing uses WebSockets, and its docs note that "Reverse proxies
often block these connections"
([docs](https://grafana.com/docs/grafana/v13.3/datasources/loki/troubleshooting/)).
Each dashboard process serves at most 20 open tails.

## Alert on any search

Turn any log search into an alert. Type a search in the log explorer, press
**Alert on this search**, pick a threshold and window, and optionally paste a
Slack or Discord webhook. The alerter checks every rule every 15 seconds and
keeps a history of everything that fired.

<p align="center">
  <img src="docs/alert-rules.png" alt="Alert rules panel: two rules with live match counts, and a recent alerts list" width="100%" />
  <br>
  <em>Real screenshot from a local run: a "payment timeout" rule fired once and then stayed quiet during its cooldown, even though matches kept rising.</em>
</p>

Same thing from the API:

```bash
curl -X POST localhost:8080/api/alerts/rules -H 'Content-Type: application/json' -d '{
  "name": "Checkout payment timeouts",
  "query": "payment timeout",
  "service": "checkout",
  "level": "error",
  "threshold": 25,
  "window_seconds": 300,
  "webhook": "https://hooks.slack.com/services/..."
}'
curl localhost:8080/api/alerts/rules     # rules with their live count
curl localhost:8080/api/alerts/events    # alert history
```

| Endpoint | What it does |
|---|---|
| `GET /api/alerts/rules` | List rules with `current_count` in their window |
| `POST /api/alerts/rules` | Create a rule (`query` uses web-search syntax: `"exact phrase"`, `-exclude`, `or`) |
| `PATCH /api/alerts/rules/{id}` | Change any field, for example `{"enabled": false}` to pause |
| `DELETE /api/alerts/rules/{id}` | Delete a rule (its history is kept) |
| `GET /api/alerts/events` | Recent fired alerts, newest first |

Notes:

- A rule fires when matches in its window reach the threshold, then stays quiet
  for one window (cooldown). The cooldown is stored in Postgres, so restarting the
  alerter does not page you twice for the same incident.
- Webhook URLs are secrets, so the API never returns them, only the host name.
- Set `LOGSCOPE_ADMIN_TOKEN` and every rule change needs
  `Authorization: Bearer <token>` (the dashboard asks for it once).
- The original env-configured rule (`ALERT_THRESHOLD` errors in
  `ALERT_WINDOW_SECONDS`) still runs as the built-in rule and shows up in history.

## Follow one request from a log line

Click any log in the explorer to open its details:

- **Fields.** Every field the log carried (`status`, `request_id`,
  `latency_ms`, anything your app writes), with **＋** to keep only logs with
  that value and **−** to hide them. Filters show as chips above the explorer.
- **Context.** The 25 lines logged just before and after it by the same
  service, or by every service with one checkbox. Like scrolling a `tail`
  around the error.
- **Trace.** Every log with the same `trace_id`, across services, oldest first,
  with milliseconds since the first line. Not limited by the time range.
- **Copy link** and **Copy JSON.** The link holds the search, the filters and
  the open log (never your key), so a teammate opens exactly what you see.

<p align="center">
  <img src="docs/log-details.png" alt="Log detail drawer on the Trace tab: three logs of one request with +0, +40 and +75 ms offsets" width="100%" />
  <br>
  <em>Real screenshot from a local run: an error opened from the explorer, its request shown as a 75 ms trace.</em>
</p>

Field filters also work in alert rules. Press **＋** on `status = 502`, then
**Alert on this search**, and the rule only counts those logs.

```bash
curl "localhost:8080/api/search?range=1h&field=status=502&exclude=region=test"
curl "localhost:8080/api/logs/1210?ts=2026-12-15T20:47:38.58278Z"            # one log
curl "localhost:8080/api/logs/1210/context?before=10&after=10&scope=all"     # lines around it
curl "localhost:8080/api/traces/c60ccda33e0a5f1b"                            # the whole request
curl -X POST localhost:8080/api/alerts/rules -H 'Content-Type: application/json' \
  -d '{"name":"Bad gateway","service":"checkout","threshold":10,"fields":{"status":"502"}}'
```

| Endpoint | What it does |
|---|---|
| `GET /api/search?field=k=v&exclude=k=v&trace=ID` | Explorer search with exact field filters (up to 10 each) and a trace filter |
| `GET /api/logs/{id}?ts=` | One log. `ts` (from the search result) makes Postgres read one day's partition |
| `GET /api/logs/{id}/context` | `before`/`after` (max 200 each), `scope=service` (default) or `all` |
| `GET /api/traces/{trace_id}` | All logs of a trace, oldest first, with services, error count and duration (max 5000 lines) |

Trace lookups use a `trace_id` index: on 200,000 rows a lookup took 14.5 ms
without it and 0.2 ms with it, for about 41 extra bytes per log line.

## Keep disk use bounded (retention)

Logs are stored in one Postgres partition per UTC day. Retention drops whole
days, which Postgres does instantly and without the cleanup cost of a big
`DELETE` ([Postgres docs](https://www.postgresql.org/docs/18/ddl-partitioning.html)).
The **Storage and retention** panel shows disk used, logs per day, the oldest
log, and exactly when each day will be deleted. You can change the number of
days there (it asks before deleting anything) or press **Clean up now**.

<p align="center">
  <img src="docs/storage-retention.png" alt="Storage and retention panel: disk used, logs stored, oldest log, retention of 7 days, and a table of days with size and deletion time" width="100%" />
  <br>
  <em>Real screenshot from a local run with 9 days of seeded history and RETENTION_DAYS=7. On start the indexer dropped the 3 expired days.</em>
</p>

| Setting | Default | What it does |
|---|---|---|
| `RETENTION_DAYS` | `0` (keep forever); `7` in docker compose | Days of logs to keep. A value saved in the dashboard wins over this. |
| `MAINTENANCE_INTERVAL_SECONDS` | `600` | How often the indexer creates upcoming day partitions and drops expired ones. |

| Endpoint | What it does |
|---|---|
| `GET /api/storage` | Disk used, rows per day, oldest log, retention and last cleanup |
| `PUT /api/storage/retention` | `{"days": 14}` to change, `{"days": null}` to go back to `RETENTION_DAYS` |
| `POST /api/storage/cleanup` | Run retention now and report what was dropped |

Both changes need the admin token when `LOGSCOPE_ADMIN_TOKEN` is set.

Details that matter:

- **Upgrading from 1.1.0 is automatic.** The first start converts the old
  table into day partitions in one transaction, keeping every row and its id.
  On a large table this takes a while, so run `python scripts/migrate.py` once
  before starting the other components.
- **Odd timestamps never block ingestion.** A log dated in the far future or
  far past lands in a catch-all partition instead of failing the insert. When
  its day comes, it moves into that day's partition.
- In a local test, 12,929 demo log lines used 5.5 MB including the full-text
  index, about 430 bytes per line. Your number depends on message length.

## Lock it down with API keys

Running LogScope beyond localhost? Start it with an admin token, then create
keys in the **API keys** panel:

```bash
LOGSCOPE_ADMIN_TOKEN=$(openssl rand -hex 24) docker compose up --build
```

- **Ingest keys** can only send logs. Give each agent or service its own, so a
  leaked key can be revoked without touching the others. The first ingest key
  locks the ingest API.
- **Read keys** can only view logs (search, charts, rules, storage). The first
  read key locks every read endpoint; the dashboard then asks for a key.
- The **admin token** can do everything, including managing keys.

<p align="center">
  <img src="docs/api-keys.png" alt="API keys panel: a newly created ingest key shown once with agent and curl examples, and a table of keys with scope, prefix, created, last used and revoke buttons" width="100%" />
  <br>
  <em>Real screenshot from a local run. A new key is shown once with copy-paste examples; the table shows each key's scope and when it was last used.</em>
</p>

Send the key as `Authorization: Bearer <key>` or `X-API-Key: <key>`:

```bash
LOGSCOPE_API_KEY=lsk_... INGEST_URL=http://logs.internal:8081/ingest python -m app agent /var/log/app.log
curl -X POST localhost:8081/ingest -H "X-API-Key: lsk_..." -d '{"service":"api","message":"hi"}'
curl "localhost:8080/api/search?q=timeout" -H "Authorization: Bearer lsk_..."
```

| Endpoint | What it does |
|---|---|
| `GET /api/auth` | Public: whether ingest and reads are locked |
| `GET /api/keys` | List keys (name, scope, prefix, created, last used, revoked) |
| `POST /api/keys` | `{"name": "checkout agent", "scope": "ingest"}`; the response holds the key, shown only this once |
| `DELETE /api/keys/{id}` | Revoke a key |

How it behaves:

- **Upgrades break nothing.** With no keys, ingest and reads stay open, exactly
  as before. Set `REQUIRE_INGEST_KEY=true` to lock ingest even before the first key.
- **Only a hash is stored.** Postgres keeps a SHA-256 hash and a 12-character
  prefix, so a copy of the database does not contain any working key.
- **Revoking is fast.** The ingest API keeps the key list in memory and
  re-reads it every `KEY_CACHE_SECONDS` (default 5), so checking a key costs no
  database query per request, and a revoked key stops working within seconds.
- **No log is dropped over a key problem.** If the agent's key is missing or
  revoked, it holds the lines and retries until you set a valid one. In a local
  run, an agent ran without a key for about 20 seconds after ingest was locked,
  then was restarted with a key: all 279 lines written since it first started
  reached Postgres.
- **Fails closed.** If the ingest API cannot load the key list (Postgres down),
  it answers 503, which the agent retries.
- Keys travel in a header, so put TLS in front of any port you expose.

## See who sends what, and cap it (ingest limits)

The **Ingest usage and limits** panel shows, for every ingest key (and for
keyless senders while ingest is open), how many lines it sent today and in each
of the last 60 minutes, and how often it was throttled. Click **Set limits** on
a key to give it:

- a **rate limit** in lines per second. It is a token bucket that holds 10
  seconds' worth, so a burst (a crash dumping a stack trace) passes and a
  sustained flood is slowed down;
- a **daily quota** in lines per UTC day, so a service someone left on DEBUG
  cannot fill the disk overnight.

<p align="center">
  <img src="docs/ingest-limits.png" alt="Ingest usage and limits panel: totals for today and the last hour, throttled batches, time until quotas reset, and a table of senders with a per-minute sparkline, quota meter at 400 of 500, rate limit 20/s, throttled counts and Set limits buttons" width="100%" />
  <br>
  <em>Real screenshot from a local run: the "nightly batch job" key has a 20 lines/s limit and a 500-line quota and was throttled 9 times.</em>
</p>

Over a limit, the ingest API refuses the whole batch before storing any of it,
with `429 Too Many Requests` and a `Retry-After` header:

```text
$ curl -i -X POST localhost:8081/ingest -H "X-API-Key: lsk_..." --data-binary @batch.ndjson
HTTP/1.1 429 Too Many Requests
retry-after: 69044
{"detail": "daily quota of 500 lines reached (400 used today); resets at 00:00 UTC", "reason": "quota", "retryAfter": 69044}
```

- **Nothing is lost.** The agent keeps the lines (they stay in the log file on
  disk), waits as long as `Retry-After` says (at most 5 minutes, then asks
  again) and sends them once the limit allows. In a local run the demo agent's
  key was cut to 2 lines/s for 25 seconds; it logged
  `ingest limit reached (429); holding 100 lines, retrying in 10s`, and after the
  limit was removed its saved offsets caught up with the files.
- **One shared counter.** Buckets and counters live in Redis and are checked
  and updated in one Lua script, so several ingest processes enforce one limit
  per key. Cost measured on a 2.1 GHz Xeon with local Redis: about 0.14 ms per
  batch.
- **Warnings before the wall.** The alerter sends one message at 80% of a
  quota and one at 100% (or at the first refused batch), to `ALERT_WEBHOOK`,
  once per key per day. Both show up in alert history.
- **Keyless senders** can be limited with `OPEN_INGEST_RATE_LIMIT` and
  `OPEN_INGEST_DAILY_QUOTA` (0 = no limit, the default).

| Endpoint | What it does |
|---|---|
| `GET /api/usage` | Read key: lines today, per minute for the last hour, throttled count and limits for each sender. Shows key names, never key prefixes |
| `PUT /api/keys/{id}/limits` | Admin: `{"rate_limit": 20, "daily_quota": 500000}`; `null` or `0` removes a limit. Applies within `KEY_CACHE_SECONDS` |

## How it compares

All three are far more capable. LogScope is for small teams that already run
Postgres and want to read the whole system in an afternoon.

| | LogScope | Grafana Loki | SigNoz | OpenObserve |
|---|---|---|---|---|
| Storage you run | Postgres + Redis | Object storage or filesystem, Loki's own index | ClickHouse | Its own storage (local disk or object storage) |
| Query | Web-search syntax (`"exact phrase" -exclude`) | LogQL | Query builder, ClickHouse SQL | SQL, PromQL |
| Ingest auth | Built-in per-agent ingest keys, revocable | None built in: "You must run an authenticating reverse proxy" ([docs](https://grafana.com/docs/loki/v3.6.x/operations/authentication/)) | Ingestion keys in Cloud and Self-Hosted Enterprise; Community Edition "does not need them" ([docs](https://signoz.io/docs/ingestion/signoz-cloud/keys/)) | Org-level ingestion tokens, ingest-only, can be disabled ([docs](https://openobserve.ai/docs/user-guide/account-administration/identity-and-access-management/ingestion-tokens/)) |
| Per-sender ingest limits | Per-key lines/second and lines/day, set in the UI, 429 + Retry-After | Per-tenant `ingestion_rate_mb` / `ingestion_burst_size_mb`, 429 `rate_limited` ([docs](https://grafana.com/docs/loki/latest/operations/request-validation-rate-limits/)) | Not checked | Not checked |
| Live tail | Yes, in the browser and `python -m app tail`, with all explorer filters, pause, and a shown skip count above 500 lines/s | Yes, the **Live** button in Explore, over WebSockets ([docs](https://grafana.com/docs/grafana/latest/datasources/loki/query-editor/)) | Not checked | Not checked |
| Alert on a log search | Yes, from any search ([above](#alert-on-any-search)) | Ruler with LogQL rules ([docs](https://grafana.com/docs/loki/latest/alert/)) | Log-based alerts ([docs](https://signoz.io/docs/alerts-management/log-based-alerts)) | Scheduled alerts ([docs](https://openobserve.ai/docs/user-guide/analytics/alerts/scheduled-alerts/)) |
| Retention default | Forever; 7 days in compose | Forever unless enabled ([docs](https://grafana.com/docs/loki/latest/operations/storage/retention/)) | Configurable | 3650 days ([docs](https://openobserve.ai/docs/administration/configuration/environment-variables/)) |
| Metrics and traces | No (logs only) | Via Grafana stack | Yes | Yes |

Linked cells were checked against each project's docs on 2026-12-15; storage, query and
metrics rows are general descriptions, so check the projects' docs for details.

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

### The agent does not lose lines

The shipping agent only moves past a line after the ingest API accepted it. If
the API is down it keeps the batch and retries with backoff (up to 30s), stops
reading while it waits (the unread lines stay safely in the log file), and saves
its position per file in `logs/.agent-offsets.json`, so a restart picks up where
it left off. In a local test with a 6 second ingest outage and an agent restart,
every line written after the agent first started reached Postgres, with no
duplicates. Level names are normalized (`ERROR`, `Warning`, `fatal` become
`error`/`warn`), and one malformed line no longer rejects a whole batch.

## Architecture

```
 sample svc ─┐   (JSON, nginx,
 sample svc ─┼──  plain text)        ┌──────────────┐        ┌──────────────────┐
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

The classic stack for this job is Fluent Bit + Kafka + Elasticsearch. LogScope keeps the
**same architecture** with lighter substitutes, so it runs on a laptop:

| Role | Classic choice | LogScope | Why |
|---|---|---|---|
| Log shipping | Fluent Bit | Custom Python file-tailing agent with parsers | Same job (tail, parse, join stack traces, batch, ship); no extra runtime |
| Buffer | Kafka | **Redis Streams** (consumer group) | Lighter; same at-least-once semantics |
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
with a billing webhook, where duplicates *do* matter and idempotency is
mandatory. Knowing when you need it is the point.)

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

They cover: log parsing (every format above, multiline joining, raw-text
ingest, the preview API, offsets of joined records), API keys (key shown once and stored as a hash, admin token needed to
manage keys, first ingest key locks ingest, first read key locks reads, scopes
cannot be mixed, revocation, last-used tracking, 503 when the key list is
unavailable, agent holds lines on 401/403), retention and day partitions (upgrade from an unpartitioned table keeps
every row and id, expired days dropped, odd timestamps routed and later moved, retention
0 keeps everything, storage API and admin token), custom alert rules (search/service/level matching, firing, persisted
cooldown, paused rules, history), the alert rules HTTP API (validation, admin token,
webhook masking), agent delivery (retry, backoff, offsets, restart resume, partial
lines, rotation), level normalization, alert threshold+cooldown logic (unit), ingest parsing of JSON arrays and NDJSON
(unit), Postgres full-text search / level filtering / error-count / time-bucket aggregation
(integration), and the end-to-end path — a log published to the stream is drained by the
indexer into Postgres and becomes searchable, then a second drain finds nothing (acked).

## Running locally without Docker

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
python -m app agent --format nginx --service web /var/log/nginx/access.log
python -m app tail --level error  # follow new logs live in the terminal
```

## What I'd change at 10× scale

- **Kafka over Redis Streams** once throughput or retention outgrows a single Redis — the
  consumer-group model ports directly.
- **ClickHouse or Elasticsearch** if log volume outgrows Postgres full-text; the indexer is
  the only component that would change.
- **Multiple indexer replicas** — the consumer group already load-balances across
  consumers, so this is horizontal out of the box.
- **Trace correlation**: every log already carries a `trace_id` and the dashboard
  groups a request's logs by it; linking out to a tracing backend (Jaeger, Tempo)
  is the next step.

## License

MIT
