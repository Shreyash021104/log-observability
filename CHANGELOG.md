# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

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
