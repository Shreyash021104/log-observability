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

Open source (MIT). No paid tier today. Running cost for a user is one Postgres and one Redis; there are no paid APIs. Disk is the cost that grows: measured about 430 bytes per log line including the full-text index (12,929 demo lines = 5.5 MB, 2026-12-14), so 1 million lines a day kept for 7 days is roughly 3 GB. Retention caps it. A hosted version is possible later but not planned.

## Leadership status

| Seat | Status (2026-12-15) | Top risk |
|---|---|---|
| CEO | v1.3.0: API keys for ingest and reads; 0 stars, 0 forks | Still unlaunched: no release, no LAUNCH.md |
| CPO | Agents on other machines can now ship logs safely | No way to see a log's `fields` or jump to its trace |
| CTO | 81 tests pass; agent holds lines on 401/403; key check is in-memory | Single indexer; no load test numbers |
| CISO | Per-scope keys, hashed, revocable; reads lockable; no known vulnerable deps | No TLS of our own (relies on a reverse proxy); no per-key rate limit |
| COO | CI `test` and `compose` jobs, both on Redis 8; compose checks auth defaults | No tagged release, no image publishing |
| CMO | README has a sourced comparison table and API keys section | No LAUNCH.md yet |
| CFO | About 430 bytes per log line; locked ingest stops strangers filling the disk | One key can still flood ingest; no throughput number |
| GC | Read keys give access control over logs with personal data | Name conflict with Novel Bits "LogScope" |

## Roadmap (prioritized)

1. [x] Custom alert rules with UI, API, history, persisted cooldown [CPO] (2026-12-10)
2. [x] Agent at-least-once delivery: retry, offsets, restart resume [CTO] (2026-12-10)
3. [x] One-command `docker compose up` quick start with sample services [COO] (2026-12-14)
4. [x] Retention: daily partitions and `RETENTION_DAYS` auto-drop, shown in the UI [CFO/GC] (2026-12-14)
5. [x] API keys for the ingest API and read access, per-agent keys [CISO] (2026-12-15)
6. [ ] Log detail drawer: show `fields`, filter by trace ID with one click [CPO] (next)
7. [ ] Accept plain-text and Docker/journald logs in the agent (parsers) [CPO]
8. [ ] Load test: sustained logs/second on a laptop, published in README [CTO/CFO]
9. [ ] Live tail mode in the explorer [CMO]
10. [ ] Alert notifications: recovery message and per-rule templates [CPO]
11. [ ] Container image publishing workflow (GHCR) [COO]
12. [ ] LAUNCH.md drafts [CMO] (comparison table done 2026-12-15)
13. [ ] Per-key ingest rate limits so one sender cannot fill the disk [CFO]

## Launch readiness checklist

- [x] LICENSE present (MIT) [GC]
- [x] Repo public [CEO]
- [x] CI green on every PR (required `test` check, plus `compose` smoke job) [CTO/COO]
- [x] One-command quick start that works on a clean machine, free no-key path [CPO/COO] (`docker compose up --build`, booted in CI on every PR)
- [x] README as landing page: pitch, real demo, usage, comparison with sources [CPO/CMO] (comparison table added 2026-12-15)
- [x] SECURITY.md, Dependabot, least-privilege CI token, no secrets in repo, known vulnerabilities fixed [CISO]
- [x] Branch protection on main requiring CI status checks only (no required reviews) [CISO/COO]
- [ ] CONTRIBUTING.md (present), CODE_OF_CONDUCT.md, issue and PR templates (done 2026-12-14), 3-5 good first issues [COO/CMO]
- [ ] Semver tagged GitHub release with CHANGELOG.md [COO] (CHANGELOG at 1.2.0; release needs Shreyash's approval)
- [ ] Package or container publishing workflow prepared [COO]
- [ ] Cost and business model section with real numbers [CFO] (bytes per log measured; throughput pending)
- [ ] Repo description, homepage and topics set via the API [CMO] (homepage missing)
- [ ] LAUNCH.md drafted per the social post rules [CMO]

Launch ready: **no** (8 of 13).

## Open decisions for Shreyash

- **Name.** "LogScope" is also the name of a firmware log viewer by Novel Bits ([docs](https://docs.novelbits.io/logscope/features/log-viewer/)). Keep it, or rename? (The Python package is already called `logpipe`.)
- **Homepage URL** for the repo, if any.
- **First release:** approve tagging v1.3.0 as the first GitHub release.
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

## Decision Log

- **2026-12-09: Branch protection.** Shreyash approved running this repo without required PR approvals (approving review count 0) while keeping the required CI status checks.
- **2026-12-10 02:10 IST: Custom alert rules.** Shipped search-based alert rules end to end, bundled with the agent no-loss fix (CTO blocker) and security fixes (CISO). COO wanted the compose quick start first; it is next. [Minutes](meetings/2026-12-10-0210.md)
- **2026-12-14 18:11 IST: Retention and one-command quick start.** Logs partitioned by day with `RETENTION_DAYS` and a Storage panel (CFO/GC/CTO), bundled with `docker compose up` booted in CI (COO). Default stays keep-forever outside compose so upgrades never delete data. CISO's ingest API keys are next. [Minutes](meetings/2026-12-14-1811.md)
- **2026-12-15 10:10 IST: API keys.** Per-scope ingest and read keys with a dashboard panel, hashed at rest, revocable, lock-on-first-key so upgrades break nothing (CISO/GC), with the agent fixed to hold lines on 401/403 (CTO blocker). Bundled the sourced README comparison table (CMO). CPO's log detail drawer is next. [Minutes](meetings/2026-12-15-1010.md)
