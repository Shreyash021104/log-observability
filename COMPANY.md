# LogScope: company operating document

**One-line pitch:** Self-hosted logs and alerts on just Postgres and Redis: ship logs, search them, and turn any search into an alert.

## Problem

Small teams want one place to search their services' logs and get paged when something specific goes wrong. The common open-source answers (Elasticsearch/OpenSearch stacks, Loki, SigNoz) are powerful but each brings its own storage engine and operational weight. Many small teams already run Postgres and Redis.

## Target user

A developer or small team (1 to 10 services) who self-hosts, already runs Postgres, and wants log search plus useful alerts without operating a dedicated log database.

## Competitors

| Product | What it is | How LogScope differs |
|---|---|---|
| Grafana Loki | Log aggregation with LogQL; alerting rules evaluated by the Loki ruler in Prometheus rule format ([docs](https://grafana.com/docs/loki/latest/alert/)). No built-in auth: "You must run an authenticating reverse proxy" ([docs](https://grafana.com/docs/loki/v3.6.x/operations/authentication/)) | No new query language or storage engine; full-text search in Postgres you already run; per-agent ingest keys built in |
| SigNoz | OpenTelemetry-native observability; log-based alerts built in a query builder with thresholds and notification channels ([docs](https://signoz.io/docs/alerts-management/log-based-alerts)). Ingestion keys in Cloud and Self-Hosted Enterprise only ([docs](https://signoz.io/docs/ingestion/signoz-cloud/keys/)) | Far smaller footprint (Postgres + Redis + a few Python processes); logs only |
| OpenObserve | Logs/metrics/traces platform; scheduled alerts with threshold, look-back window, cooldown and destinations ([docs](https://openobserve.ai/docs/user-guide/analytics/alerts/scheduled-alerts/)). Ingest-only org tokens ([docs](https://openobserve.ai/docs/user-guide/account-administration/identity-and-access-management/ingestion-tokens/)) | Simpler to read and run end to end; built to be understood in an afternoon |

Honest position: all three are far more capable. LogScope wins only on simplicity and on reusing infrastructure the user already has.

## Business model

Open source (MIT). No paid tier today. Running cost for a user is one Postgres and one Redis; there are no paid APIs. Disk is the cost that grows: measured about 430 bytes per log line including the full-text index (12,929 demo lines = 5.5 MB, 2026-12-14), so 1 million lines a day kept for 7 days is roughly 3 GB. Retention caps it. CPU for parsing is small: one core parses about 43,000 nginx or 77,000 plain-text lines per second (measured 2026-12-16). A hosted version is possible later but not planned.

## Leadership status

| Seat | Status (2026-12-16 18:10 IST) | Top risk |
|---|---|---|
| CEO | v1.5.0: ship any log file; LAUNCH.md drafted; 0 stars, 0 forks | No release yet, so launch posts cannot point at a version |
| CPO | Agent reads JSON, Docker, logfmt, nginx, syslog and plain text; tracebacks are one log; preview panel | One format per agent process; no custom patterns |
| CTO | 151 tests pass; non-JSON lines no longer skipped; joined records commit offsets only after their last line | Single indexer; no whole-pipeline throughput number |
| CISO | Raw ingest capped at 5 MB and behind the ingest-key lock; preview behind the read-key lock; no known vulnerable deps | No per-key rate limit; no TLS of our own |
| COO | CI checks nginx and Python text logs become searchable in compose; version fixed to 1.5.0 | No tagged release, no image publishing |
| CMO | LAUNCH.md drafts for Show HN, r/selfhosted, X, LinkedIn; new README section and screenshot | Second subreddit's rule unverified |
| CFO | Parsing measured: 43k nginx, 61k JSON, 77k text lines/s per core; 378 bytes per line on disk | One key can still flood ingest |
| GC | Launch drafts quote Show HN and r/selfhosted rules from source and carry the AI-label note | Name conflict with Novel Bits "LogScope" |

## Roadmap (prioritized)

1. [x] Custom alert rules with UI, API, history, persisted cooldown [CPO] (2026-12-10)
2. [x] Agent at-least-once delivery: retry, offsets, restart resume [CTO] (2026-12-10)
3. [x] One-command `docker compose up` quick start with sample services [COO] (2026-12-14)
4. [x] Retention: daily partitions and `RETENTION_DAYS` auto-drop, shown in the UI [CFO/GC] (2026-12-14)
5. [x] API keys for the ingest API and read access, per-agent keys [CISO] (2026-12-15)
6. [x] Log detail drawer: fields with ＋/− filters, context lines, whole-trace view, shareable links, field filters in alert rules [CPO] (2026-12-16)
7. [x] Ship any log file: JSON/Docker/logfmt/nginx/syslog/text parsers, multiline stack traces, raw-text ingest, preview panel [CPO/CTO] (2026-12-16)
8. [ ] Load test: sustained logs/second on a laptop, published in README [CTO/CFO]
9. [ ] Live tail mode in the explorer [CMO]
10. [ ] Alert notifications: recovery message and per-rule templates [CPO]
11. [ ] Container image publishing workflow (GHCR) [COO]
12. [x] LAUNCH.md drafts [CMO] (2026-12-16)
13. [ ] Per-key ingest rate limits so one sender cannot fill the disk [CISO/CFO] (next)
14. [ ] "Open in Jaeger/Tempo" link from a trace ID (configurable URL template) [CPO]
15. [ ] Custom parse patterns per file (named regex) and several formats in one agent process [CPO]

## Launch readiness checklist

- [x] LICENSE present (MIT) [GC]
- [x] Repo public [CEO]
- [x] CI green on every PR (required `test` check, plus `compose` smoke job) [CTO/COO]
- [x] One-command quick start that works on a clean machine, free no-key path [CPO/COO] (`docker compose up --build`, booted in CI on every PR)
- [x] README as landing page: pitch, real demo, usage, comparison with sources [CPO/CMO] (comparison table added 2026-12-15)
- [x] SECURITY.md, Dependabot, least-privilege CI token, no secrets in repo, known vulnerabilities fixed [CISO]
- [x] Branch protection on main requiring CI status checks only (no required reviews) [CISO/COO]
- [ ] CONTRIBUTING.md (present), CODE_OF_CONDUCT.md (done 2026-12-16), issue and PR templates (done 2026-12-14), 3-5 good first issues [COO/CMO]
- [ ] Semver tagged GitHub release with CHANGELOG.md [COO] (CHANGELOG at 1.4.0; release needs Shreyash's approval)
- [ ] Package or container publishing workflow prepared [COO]
- [ ] Cost and business model section with real numbers [CFO] (bytes per log measured: 378 on 200k rows; parse speed measured; whole-pipeline throughput pending)
- [ ] Repo description, homepage and topics set via the API [CMO] (homepage missing)
- [x] LAUNCH.md drafted per the social post rules [CMO] (2026-12-16; second subreddit rule must be checked by Shreyash)

Launch ready: **no** (9 of 13).

## Open decisions for Shreyash

- **Name.** "LogScope" is also the name of a firmware log viewer by Novel Bits ([docs](https://docs.novelbits.io/logscope/features/log-viewer/)). Keep it, or rename? (The Python package is already called `logpipe`.)
- **Homepage URL** for the repo, if any.
- **First release:** approve tagging v1.5.0 as the first GitHub release.
- **Launch posts:** rewrite the LAUNCH.md drafts in your own words; pick the second subreddit after reading its rules.
- **Dependabot PRs #2 to #9** (opened 2026-12-09): review and merge or close them; the team does not merge PRs it did not open.

## Sources

- Grafana Loki alerting rules: https://grafana.com/docs/loki/latest/alert/
- SigNoz log-based alerts: https://signoz.io/docs/alerts-management/log-based-alerts
- OpenObserve scheduled alerts: https://openobserve.ai/docs/user-guide/analytics/alerts/scheduled-alerts/
- Novel Bits LogScope: https://docs.novelbits.io/logscope/features/log-viewer/
- Grafana Loki authentication (no built-in auth layer): https://grafana.com/docs/loki/v3.6.x/operations/authentication/
- SigNoz ingestion keys (Cloud and Self-Hosted Enterprise; Community Edition does not need them): https://signoz.io/docs/ingestion/signoz-cloud/keys/
- SigNoz cloud vs self-hosted: https://signoz.io/docs/ingestion/cloud-vs-self-hosted/
- OpenObserve ingestion tokens: https://openobserve.ai/docs/user-guide/account-administration/identity-and-access-management/ingestion-tokens/
- pip-audit result 2026-12-15: no known vulnerabilities
- Grafana Loki retention (default keeps logs forever): https://grafana.com/docs/loki/latest/operations/storage/retention/
- OpenObserve retention env var (default 3650 days): https://openobserve.ai/docs/administration/configuration/environment-variables/
- PostgreSQL partitioning (drop partition vs bulk DELETE): https://www.postgresql.org/docs/18/ddl-partitioning.html
- Redis licenses: https://redis.io/legal/licenses/
- pip-audit result for certifi: PYSEC-2026-4320 (run locally 2026-12-10)

- Grafana Explore log details and log context: https://grafana.com/docs/grafana/latest/explore/logs-integration/
- SigNoz logs explorer (filter for/out value, Context tab): https://signoz.io/docs/product-features/logs-explorer
- SigNoz trace and log correlation: https://signoz.io/docs/traces-management/guides/correlate-traces-and-logs/
- Datadog log side panel (include/exclude values, view in context): https://docs.datadoghq.com/logs/explorer/side_panel/
- pip-audit result 2026-12-16: no known vulnerabilities
- Fluent Bit built-in multiline parsers (docker, cri, go, python, java, ruby): https://docs.fluentbit.io/manual/data-pipeline/parsers/multiline-parsing
- Grafana Alloy loki.process stage.docker and stage.logfmt: https://grafana.com/docs/alloy/v1.22/reference/components/loki/loki.process/
- Show HN rules: https://news.ycombinator.com/showhn.html
- r/selfhosted rules (wiki via a mirror): https://axebps-redlib.hf.space/r/selfhosted/wiki/rules
- awesome-sysadmin Log Management: https://sysadmin.awesome-selfhosted.net/tags/log-management.html

## Decision Log

- **2026-12-09: Branch protection.** Shreyash approved running this repo without required PR approvals (approving review count 0) while keeping the required CI status checks.
- **2026-12-10 02:10 IST: Custom alert rules.** Shipped search-based alert rules end to end, bundled with the agent no-loss fix (CTO blocker) and security fixes (CISO). COO wanted the compose quick start first; it is next. [Minutes](meetings/2026-12-10-0210.md)
- **2026-12-14 18:11 IST: Retention and one-command quick start.** Logs partitioned by day with `RETENTION_DAYS` and a Storage panel (CFO/GC/CTO), bundled with `docker compose up` booted in CI (COO). Default stays keep-forever outside compose so upgrades never delete data. CISO's ingest API keys are next. [Minutes](meetings/2026-12-14-1811.md)
- **2026-12-15 10:10 IST: API keys.** Per-scope ingest and read keys with a dashboard panel, hashed at rest, revocable, lock-on-first-key so upgrades break nothing (CISO/GC), with the agent fixed to hold lines on 401/403 (CTO blocker). Bundled the sourced README comparison table (CMO). CPO's log detail drawer is next. [Minutes](meetings/2026-12-15-1010.md)
- **2026-12-16 02:10 IST: Log detail drawer.** Click a log to see its fields (＋/− filters), the lines around it, and its whole trace across services; explorer state is a shareable link; alert rules accept field filters (CPO). CFO's index cost concern settled by measurement (41 bytes per line, 14.5 ms to 0.2 ms). Bundled CODE_OF_CONDUCT.md. CMO's LAUNCH.md is next. [Minutes](meetings/2026-12-16-0210.md)
- **2026-12-16 18:10 IST: Ship any log file.** The agent now parses JSON from common loggers, Docker, logfmt, nginx, syslog and plain text, joins stack traces, and no longer skips non-JSON lines (CTO correctness blocker, CPO roadmap); raw-text ingest and an "Add a log source" preview panel. Bundled LAUNCH.md (CMO/GC) and the version fix (COO). CMO's live tail and CISO's rate limits waited; rate limits are next. [Minutes](meetings/2026-12-16-1810.md)
