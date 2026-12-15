# Contributing

Thanks for your interest in improving LogScope! Please read the [Code of Conduct](CODE_OF_CONDUCT.md) first.

## Getting set up

1. Install Python 3.11+, PostgreSQL, and Redis.
2. `python -m venv .venv && source .venv/bin/activate`
3. `pip install -r requirements.txt pytest`
4. `python scripts/migrate.py`
5. `python scripts/devrun.py` and open http://localhost:8080

## Before opening a pull request

Run the full test suite — this is exactly what CI runs:

```bash
python -m pytest -q
```

The integration tests connect to real Postgres and Redis, so make sure both are running.
If you touch the storage layer (`app/db.py`) or the pipeline (`app/indexer.py`), add or
update a test that proves the behavior — full-text search and at-least-once delivery are the
guarantees this project exists to demonstrate.

## Guidelines

- Keep the **buffer boundary** intact: producers and the ingest API must never block on
  Postgres. Anything that writes to the database belongs behind the stream, in the indexer.
- New pipeline components should read config via `app/config.py` and expose a `run()` so
  they can be launched from `python -m app <name>` and orchestrated by `scripts/devrun.py`.
- Prefer small, focused PRs with a clear description of the behavior change.

By contributing, you agree that your contributions will be licensed under the MIT License.
