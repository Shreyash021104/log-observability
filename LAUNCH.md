# LogScope launch drafts

**Everything below is a DRAFT.** Shreyash rewrites every post in his own words before publishing anything. Nothing here has been posted.

Before posting: follow any platform rule that asks you to label AI-assisted content (for example X's "Made with AI" label). These drafts and much of the code were written with Claude; say so where a platform or community expects it.

Written 2026-12-16 by Claude acting as the LogScope leadership team. Every fact in "Raw facts" comes from code and test runs in this repository; nothing is invented. Re-check the numbers on the day you post.

## Raw facts (shared by every post)

- Self-hosted log search and alerting that needs only Postgres and Redis. Python, FastAPI, about 3,100 lines of application code (Python files in `app/`).
- `docker compose up --build`, open `localhost:8080`: five demo services (JSON, an nginx access log, Python text logs with tracebacks) are already sending logs. CI boots this exact stack on every pull request.
- The agent reads JSON from common loggers, Docker json-file logs, logfmt, nginx/Apache access logs, syslog and plain text. A Python traceback becomes one log, not seven.
- Parsing cost measured on one 2.3 GHz Xeon core: about 43,000 nginx lines, 61,000 JSON lines, 77,000 plain-text lines per second.
- Storage measured: about 378 bytes per log line including the full-text and trace indexes (200,000 sample lines).
- Search is Postgres full text (`tsvector` + GIN). Logs are stored in one partition per day; retention drops whole days.
- Turn any search into an alert rule (threshold, window, cooldown stored in Postgres, Slack or Discord webhook).
- Click a log: all its fields, 25 lines around it, the whole request across services (trace view), shareable link.
- Per-agent ingest keys and read keys, stored as SHA-256 hashes, revocable.
- Live tail in the browser and in the terminal (`python -m app tail --level error`), with every search filter, over Server-Sent Events. Above 500 matching lines a second it shows the newest 500 and says how many it skipped. One open tail polls Postgres once a second: measured 1.4 to 3.5 ms per poll with a filter, about 13 ms with no filter, on a database of 200,000 lines (2026-12-18).
- Per-key ingest rate limits and daily quotas, 429 with Retry-After, and a usage panel.
- 180 automated tests against real Postgres and Redis.
- Limits: logs only (no metrics, no traces backend), a single indexer process, no TLS of its own, no throughput benchmark of the whole pipeline yet, one format per agent process, no custom parse patterns.

**Add one thing only you know:** why you built this, what broke while building it, or what you learned. (Example prompts: the moment `XLEN` kept growing and you realised buffer depth means `XPENDING`; why you chose Postgres over Elasticsearch.)

## Show HN

Rules to follow ([news.ycombinator.com/showhn.html](https://news.ycombinator.com/showhn.html)): "Show HN is for something you've made that other people can play with." "Please make it easy for users to try your thing out, ideally without barriers such as signups or emails." "Please don't ask friends to upvote or comment."

- **Angle:** if you already run Postgres, you can have log search and alerts without running a second database.
- **Draft title:** Show HN: LogScope, log search and alerts on just Postgres and Redis
- **Draft text:**

  > I built a small self-hosted log pipeline to learn how these systems work, and it ended up useful. An agent tails your files, a Redis Stream buffers bursts, and an indexer writes to Postgres with full-text search. One `docker compose up` gives you a dashboard with demo services already logging.
  >
  > It reads nginx access logs, Docker logs, JSON from pino or zap, and plain Python logs, and keeps a traceback together as one log. Parsing runs at about 43k nginx lines a second on one core.
  >
  > It is logs only, with one indexer process, so it is not a Loki or SigNoz replacement at scale. I would like to hear where Postgres full text falls over for you.
  >
  > [one thing only you know]

## Reddit: r/selfhosted

Rule to follow (subreddit wiki, read through a mirror on 2026-12-16; check the live sidebar before posting): Rule 2 says "The act of promoting a service alone is not shilling", and asks posters to "Announce your affiliation with the product" and "Engage! (this is a big one, as POST-and-runs do not do well here)." Rule 1 treats Reddit's self-promotion guidelines "as a secondary offense".

- **Angle:** one compose file, no new database to learn, nothing leaves your machine.
- **Draft title:** I made a small log search + alerting stack that only needs Postgres and Redis
- **Draft text:**

  > I wrote this, so take it with that in mind. LogScope tails your log files (nginx, Docker, JSON, plain text), stores them in Postgres with full-text search, and lets you turn any search into a Slack or Discord alert. Logs are split into daily partitions so old days drop instantly.
  >
  > `docker compose up --build` and it has demo data in a few seconds. Ports bind to 127.0.0.1 by default.
  >
  > It is logs only and has one indexer process. About 378 bytes per log line on disk in my tests. Happy to answer questions.
  >
  > [one thing only you know]

## Reddit: second subreddit (r/devops or r/Python)

The self-promotion rule text for r/devops and r/Python could not be read from the subreddits themselves in this run (only a third-party summary was found, which is not a rule). **Read the subreddit's sidebar and pinned posts before posting, and paste the rule here.** r/Python has historically used a weekly showcase thread; confirm that before choosing it.

- **Angle (r/Python):** the whole pipeline is Python you can read in an afternoon.
- **Draft text:**

  > Side project: a log pipeline in plain Python (FastAPI, psycopg, redis-py). The part I found most interesting was parsing: the agent auto-detects JSON, logfmt, nginx, syslog and plain text per line and glues tracebacks into one record. About 77k plain-text lines a second on one core.
  >
  > It is logs only and early. Feedback on the parser heuristics is welcome, especially formats it gets wrong.
  >
  > [one thing only you know]

## X

- **Angle:** a traceback is one log, not seven.
- **Draft (under 280 characters):**

  > Built a small self-hosted log stack on Postgres + Redis. Point it at nginx, Docker or plain Python logs and a traceback lands as one log, not seven. One docker compose up. Logs only for now. [link]

## LinkedIn

- **Angle:** what building observability from scratch taught you.
- **Draft:**

  > I spent the last weeks building LogScope, a self-hosted log pipeline: file agent, Redis Streams buffer, Postgres full-text search, alerts.
  >
  > The hardest part was not search. It was the boring edges: not losing lines when the API is down, keeping a stack trace together, and bounding disk with daily partitions (about 378 bytes per line in my tests).
  >
  > It is logs only and small. Code and a one-command demo are on GitHub.
  >
  > [one thing only you know]
  >
  > #observability

## Awesome lists

- **awesome-sysadmin**, section "Log Management" ([listing](https://sysadmin.awesome-selfhosted.net/tags/log-management.html), which already lists Fluentd, Loki and rsyslog). Read the list's contributing rules before submitting; they were not checked in this run, and lists like this often require a project to have some history first.
- **awesome-selfhosted**: section not verified in this run; check its "Monitoring" or log-related section and contributing rules.

## Timing

Post after a tagged GitHub release exists (still waiting on Shreyash's approval) so people land on a version, not a moving `main`. Be around for a few hours after posting to answer comments yourself.
