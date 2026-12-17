# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.7.0] - 2026-12-18

### Added
- **Live tail.** A **▶ Live** button in the log explorer streams new logs that
  match the current search (words, service, level, field chips, trace) about a
  second after they are indexed. Pause and resume without losing lines (up to
  5,000 held), a lines-per-second readout, `live=1` in shareable links.
- `GET /api/tail` (read-key protected): Server-Sent Events with `hello`,
  `logs` (with a resumable `cursor`), `skipped`, `error` and `end`. Above 500
  matching lines a second it sends the newest 500 and reports how many it
  skipped. `after=<cursor>` resumes with no gap and no repeats. At most 20 open
  tails per dashboard process; a stream ends after an hour.
- `python -m app tail`: the same stream in a terminal, with `--service`,
  `--level`, `--field`, `--exclude`, `--trace`, `--lines`, `--json`, and
  automatic reconnect from the last cursor.
- Container image workflow: builds the image on pull requests and publishes
  `ghcr.io/shreyash021104/log-observability` when a `v*.*.*` tag is pushed.

### Fixed
- The agent accepts the HTTP-date form of `Retry-After`, not only seconds
  (#21, thanks @Brilliancoder).

## [1.6.0] - 2026-12-17

### Added
- **Ingest usage and limits.** A dashboard panel shows lines sent today and per
  minute for the last hour for every ingest key (and keyless senders), with
  how many batches were throttled. `GET /api/usage` (read-key protected).
- **Per-key rate limits and daily quotas.** Set from the panel or
  `PUT /api/keys/{id}/limits`. Rate limit is a token bucket of 10 seconds;
  quota counts lines per UTC day. Over a limit the ingest API answers 429
  with `Retry-After` and stores nothing from that batch. Enforced in Redis
  with one Lua script, so several ingest processes share one limit.
- `OPEN_INGEST_RATE_LIMIT` and `OPEN_INGEST_DAILY_QUOTA` for senders without a
  key while ingest is open.
- **Quota warnings.** The alerter sends one message at 80% and one at 100% of
  a key's daily quota, once per day, and records them in alert history.

### Changed
- The agent honours `Retry-After` on 429 (capped at 5 minutes) instead of the
  normal backoff, and still never drops the held lines.
- `api_keys` gains `rate_limit` and `daily_quota` columns (added on startup,
  NULL = no limit, so upgrades change nothing).

## [1.5.0] - 2026-12-16

### Added
- **Ship any log file.** The agent parses each line before sending it:
  JSON from common loggers (pino/bunyan numeric levels, zap, logrus, winston,
  structlog, `journalctl -o json`), Docker json-file logs (the inner line is
  parsed again), logfmt, nginx/Apache combined access logs (5xx is error, 4xx
  is warn), BSD syslog files, and plain text with a timestamp and level word.
  `--format auto` (default) picks per line; nothing is rejected any more.
- **Stack traces stay together.** Python tracebacks, Java stack traces with
  `Caused by:` and other indented continuation lines become one log, not one
  per line (at most 500 lines). `--no-multiline` turns it off.
- `python -m app agent --format F --service NAME FILE...`, also as
  `AGENT_FORMAT`, `AGENT_SERVICE`, `AGENT_MULTILINE`. The default service
  name is the file name (or the short container id for Docker logs).
- **Raw-text ingest.** `POST /ingest?format=auto&service=NAME` takes any text
  body (up to 5 MB) and parses it the same way, so `curl --data-binary @file`
  works without the agent.
- **Add a log source** panel in the dashboard: paste lines (or pick one of six
  examples), see exactly how they will be stored, and copy the agent or curl
  command. Backed by `POST /api/sources/preview` (read-key protected, stores
  nothing, max 64 KB).
- Demo now includes an nginx access log (`web`) and a Python service writing
  plain-text logs with tracebacks (`billing`).
- LAUNCH.md with draft launch posts (drafts only, for Shreyash to rewrite).

### Fixed
- Plain-text, Docker and third-party JSON lines were rejected by the ingest API
  with 400 and then skipped by the agent, so they never reached Postgres.
- The agent stripped leading spaces from every line; indentation is now kept.
- `pyproject.toml` version was stuck at 1.2.0.

## [1.4.0] - 2026-12-16

### Added
- **Log detail drawer.** Click any log in the explorer to see every field,
  the 25 lines around it (same service or all services), and every log of its
  trace across services with millisecond offsets. Copy the log as JSON.
- **Field filters.** ＋ keeps only logs with a field value, − hides them. They
  show as removable chips and work at `GET /api/search?field=k=v&exclude=k=v`.
  `trace=ID` filters the explorer to one trace.
- **Shareable links.** The explorer's search, filters and open log live in the
  URL, and "Copy link" copies it. Links never contain a key or token.
- **Alert rules on field values.** Rules accept `fields` (for example
  `{"status": "502"}`); "Alert on this search" carries ＋ filters into the rule.
- `GET /api/logs/{id}`, `GET /api/logs/{id}/context`, `GET /api/traces/{trace_id}`,
  all behind the read-key lock.
- Index on `trace_id` (created on startup; on a very large existing table this
  first startup takes longer while Postgres builds it).
- CODE_OF_CONDUCT.md.

### Changed
- Sample services emit requests of 2 to 3 lines sharing a trace ID and a
  `request_id`; their rate argument is now requests per second, so the demo
  writes about 2.7 times more lines than before (debug requests are 2 lines, the rest 3).
- Search results with the same timestamp are ordered by id (newest first).

### Fixed
- Sample log lines no longer each get an unrelated trace ID, which made the
  trace column meaningless in the demo.

## [1.3.0] - 2026-12-15

### Added
- **API keys.** Create, list and revoke keys in a new dashboard panel or at
  `GET/POST /api/keys` and `DELETE /api/keys/{id}` (admin token required).
  Two scopes: `ingest` keys can only send logs, `read` keys can only view them.
  The first ingest key locks the ingest API; the first read key locks every
  read endpoint. Keys are shown once and stored as SHA-256 hashes, with a
  "last used" time.
- Keys are accepted as `Authorization: Bearer <key>` or `X-API-Key: <key>`.
- `REQUIRE_INGEST_KEY`, `LOGSCOPE_API_KEY` (agent and spike script) and
  `KEY_CACHE_SECONDS` settings; `GET /api/auth` reports what is locked.
- Header badges show whether ingest and reads are open or need a key.
- README comparison table against Loki, SigNoz and OpenObserve.

### Changed
- The agent treats 401/403 as "fix the key", not "bad batch": it holds the
  lines and retries instead of skipping them.
- The ingest API answers 503 if it cannot load the key list, so it never
  accepts or drops logs while unsure whether a key is required.
- CI's test job uses Redis 8, matching docker compose.

### Fixed
- Comparing a non-ASCII admin token no longer raises a server error.

## [1.2.0] - 2026-12-14

### Added
- **One-command quick start.** `docker compose up --build` runs Postgres, Redis,
  every component and demo services; dashboard at http://localhost:8080. Ports
  bind to 127.0.0.1. A CI job boots this stack on every pull request.
- **Retention.** Logs live in one Postgres partition per UTC day; `RETENTION_DAYS`
  (or the dashboard) sets how many days to keep and expired days are dropped
  whole. `0` keeps everything and is the default outside docker compose.
- **Storage and retention panel** in the dashboard: disk used, logs per day,
  oldest log, when each day will be deleted, change retention, clean up now.
- `GET /api/storage`, `PUT /api/storage/retention`, `POST /api/storage/cleanup`.
- Issue and pull request templates.

### Changed
- The `logs` table is partitioned by day. Existing installs are converted
  automatically on the first start, keeping every row and id.
- Logs with timestamps outside the prepared days go to a catch-all partition
  instead of failing, so odd clocks cannot stall the indexer.
- README rewritten as a landing page with the quick start first.

## [1.1.0] - 2026-12-10

### Added
- **Custom alert rules.** Create rules from the dashboard or the REST API for any
  full-text search, service and level, each with its own threshold, window and
  webhook. Pause, resume and delete rules; see each rule's live count against its
  threshold.
- **"Alert on this search"** button in the log explorer pre-fills a rule from the
  current search.
- **Alert history.** Every fired alert (custom and built-in) is stored and shown in
  a "Recent alerts" panel and at `GET /api/alerts/events`.
- Optional `LOGSCOPE_ADMIN_TOKEN` protects rule changes.
- Agent remembers how far it shipped each file (`AGENT_STATE_FILE`) and resumes
  there after a restart.
- `SECURITY.md`, Dependabot config, `COMPANY.md` and leadership meeting notes.

### Changed
- Log levels are normalized (`ERROR`, `Warning`, `fatal`, `crit` ...) to
  `debug/info/warn/error`, so errors from different loggers count the same.
  Unknown levels are filed as `info` and kept in `fields.original_level`.
- Ingest accepts the valid lines of a batch and reports the bad ones
  (`rejected`, `errors`) instead of rejecting the whole batch.
- Alert cooldowns for custom rules are stored in Postgres and survive restarts.
- Chart.js is vendored and served locally, so the dashboard works offline.
- CI runs with a read-only token.

### Fixed
- **Agent no longer drops logs when the ingest API is down.** It keeps the batch,
  retries with capped exponential backoff, and only advances after the API accepts
  the lines. Measured before: with a 6 second ingest outage, 146 of 413 lines never
  reached Postgres (about 20 of them were written before the agent started).
  After: of 475 lines, the only 21 missing are the ones written before the agent's
  first start (by design); nothing was lost across a 6 second outage plus an
  agent restart, and there were no duplicates.
- Agent no longer ships half-written lines.
- Stored XSS: the log level is now escaped in the log explorer table.
- `certifi` bumped to 2026.10.18 (PYSEC-2026-4320).

## [1.0.0]

- Initial pipeline: agent, ingest API, Redis Streams buffer, indexer, Postgres
  full-text search, dashboard and threshold alerting.
