# Security Policy

## Supported versions

Only the latest release on `main` receives security fixes.

## Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's private
vulnerability reporting instead: open the repository's **Security** tab and
choose **Report a vulnerability**. You should get a first response within 7 days.

Please include what you found, how to reproduce it, and the impact you expect.

## Deployment notes

LogScope is designed to run on a trusted network. Before exposing any part of it:

- The ingest API (`:8081`) and dashboard (`:8080`) bind to `127.0.0.1` by default.
  Keep them behind a VPN or reverse proxy with authentication if you change that.
- Set `LOGSCOPE_ADMIN_TOKEN` (a long random string) so only token holders can
  change alert rules and retention, and so you can create API keys.
- Create an **ingest key** per agent or service: the first one locks the ingest
  API. Create a **read key** for people or scripts that only view logs: the
  first one locks every read endpoint. Set `REQUIRE_INGEST_KEY=true` to keep
  ingest locked even before a key exists.
- Keys are shown once and stored only as SHA-256 hashes. Revoke a leaked key in
  the dashboard; the ingest API stops accepting it within `KEY_CACHE_SECONDS`
  (default 5). Keys travel in a header, so put TLS (a reverse proxy) in front
  of any port you expose beyond localhost.
- If Postgres cannot be reached to load the key list, the ingest API answers
  503 (fail closed); the agent keeps its lines and retries.
- Alert rule webhook URLs are treated as secrets: the API never returns them,
  only the host name. The alerter does not follow redirects.
- Logs can contain personal data. You are responsible for what your services
  log and for how long you keep it.
