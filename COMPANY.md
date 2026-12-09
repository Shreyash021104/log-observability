# LogScope: company operating document

**One-line pitch:** Self-hosted logs and alerts on just Postgres and Redis: ship logs, search them, and turn any search into an alert.

## Problem

Small teams want one place to search their services' logs and get paged when something specific goes wrong. The common open-source answers (Elasticsearch/OpenSearch stacks, Loki, SigNoz) are powerful but each brings its own storage engine and operational weight. Many small teams already run Postgres and Redis.

## Target user

A developer or small team (1 to 10 services) who self-hosts, already runs Postgres, and wants log search plus useful alerts without operating a dedicated log database.

## Competitors

| Product | What it is | How LogScope differs |
|---|---|---|
| Grafana Loki | Log aggregation with LogQL; alerting rules evaluated by the Loki ruler in Prometheus rule format ([docs](https://grafana.com/docs/loki/latest/alert/)) | No new query language or storage engine; full-text search in Postgres you already run |
| SigNoz | OpenTelemetry-native observability; log-based alerts built in a query builder with thresholds and notification channels ([docs](https://signoz.io/docs/alerts-management/log-based-alerts)) | Far smaller footprint (Postgres + Redis + a few Python processes); logs only |
| OpenObserve | Logs/metrics/traces platform; scheduled alerts with threshold, look-back window, cooldown and destinations ([docs](https://openobserve.ai/docs/user-guide/analytics/alerts/scheduled-alerts/)) | Simpler to read and run end to end; built to be understood in an afternoon |

Honest position: all three are far more capable. LogScope wins only on simplicity and on reusing infrastructure the user already has.

## Business model

Open source (MIT). No paid tier today. Running cost for a user is one Postgres and one Redis; there are no paid APIs. A hosted version is possible later but not planned.

## Leadership status

| Seat | Status (2026-12-10) | Top risk |
|---|---|---|
| CEO | v1.1.0 adds custom alert rules; 0 stars, 0 forks | Unclear reason to choose us over Loki/OpenObserve beyond "smaller" |
| CPO | Search to alert loop works in the UI and API | No one-command way to try it yet |
| CTO | 41 tests pass; agent now at-least-once with persisted offsets | Single indexer, no retention, no load test numbers yet |
| CISO | XSS fixed, certifi CVE fixed, CI read-only, SECURITY.md, Dependabot | No auth on ingest or reads; safe only on localhost/VPN |
| COO | CI green and required; CHANGELOG added | No Docker/compose quick start, no tagged release |
| CMO | README shows alert rules with a real screenshot | README still reads partly like a course project; no LAUNCH.md |
| CFO | $0 software cost; Postgres + Redis only | Unbounded `logs` table growth (disk) |
| GC | MIT; Chart.js (MIT) vendored with license | Name conflict with Novel Bits "LogScope" |

## Roadmap (prioritized)

1. [x] Custom alert rules with UI, API, history, persisted cooldown [CPO] (2026-12-10)
2. [x] Agent at-least-once delivery: retry, offsets, restart resume [CTO] (2026-12-10)
3. [ ] One-command `docker compose up` quick start with sample services [COO]
4. [ ] Retention: daily partitions and `RETENTION_DAYS` auto-drop, shown in the UI [CFO/GC]
5. [ ] API keys for the ingest API and read access, per-agent keys [CISO]
6. [ ] Log detail drawer: show `fields`, filter by trace ID with one click [CPO]
7. [ ] Live tail mode in the explorer [CMO]
8. [ ] Accept plain-text and Docker/journald logs in the agent (parsers) [CPO]
9. [ ] Load test: sustained logs/second on a laptop, published in README [CTO/CFO]
10. [ ] Alert notifications: recovery message and per-rule templates [CPO]
11. [ ] Container image publishing workflow (GHCR) [COO]
12. [ ] README landing-page rewrite, LAUNCH.md drafts [CMO]

## Launch readiness checklist

- [x] LICENSE present (MIT) [GC]
- [x] Repo public [CEO]
- [x] CI green on every PR (required `test` check) [CTO/COO]
- [ ] One-command quick start that works on a clean machine, free no-key path [CPO/COO] (free path exists, not one command)
- [ ] README as landing page: pitch, real demo, usage, comparison with sources [CPO/CMO] (demo and usage done; comparison and rewrite pending)
- [x] SECURITY.md, Dependabot, least-privilege CI token, no secrets in repo, known vulnerabilities fixed [CISO]
- [x] Branch protection on main requiring CI status checks only (no required reviews) [CISO/COO]
- [ ] CONTRIBUTING.md (present), CODE_OF_CONDUCT.md, issue and PR templates, 3-5 good first issues [COO/CMO]
- [ ] Semver tagged GitHub release with CHANGELOG.md [COO] (CHANGELOG done, release pending)
- [ ] Package or container publishing workflow prepared [COO]
- [ ] Cost and business model section with real numbers [CFO] (model written; measured numbers pending load test)
- [ ] Repo description, homepage and topics set via the API [CMO] (description and topics set; homepage missing)
- [ ] LAUNCH.md drafted per the social post rules [CMO]

Launch ready: **no** (5 of 13).

## Open decisions for Shreyash

- **Name.** "LogScope" is also the name of a firmware log viewer by Novel Bits ([docs](https://docs.novelbits.io/logscope/features/log-viewer/)). Keep it, or rename? (The Python package is already called `logpipe`.)
- **Homepage URL** for the repo, if any.
- **First release:** approve tagging v1.1.0 as the first GitHub release.

## Sources

- Grafana Loki alerting rules: https://grafana.com/docs/loki/latest/alert/
- SigNoz log-based alerts: https://signoz.io/docs/alerts-management/log-based-alerts
- OpenObserve scheduled alerts: https://openobserve.ai/docs/user-guide/analytics/alerts/scheduled-alerts/
- Novel Bits LogScope: https://docs.novelbits.io/logscope/features/log-viewer/
- pip-audit result for certifi: PYSEC-2026-4320 (run locally 2026-12-10)

## Decision Log

- **2026-12-09: Branch protection.** Shreyash approved running this repo without required PR approvals (approving review count 0) while keeping the required CI status checks.
- **2026-12-10 02:10 IST: Custom alert rules.** Shipped search-based alert rules end to end, bundled with the agent no-loss fix (CTO blocker) and security fixes (CISO). COO wanted the compose quick start first; it is next. [Minutes](meetings/2026-12-10-0210.md)
