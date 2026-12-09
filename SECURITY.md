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
- Set `LOGSCOPE_ADMIN_TOKEN` so only token holders can create, edit or delete
  alert rules. Reads (logs, charts, rules) are not protected by this token.
- Alert rule webhook URLs are treated as secrets: the API never returns them,
  only the host name. The alerter does not follow redirects.
- Logs can contain personal data. You are responsible for what your services
  log and for how long you keep it.
