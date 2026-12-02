# catalog-explorer

Datasette over the public `library.db`, served read-only at `catalog.wxyc.org` behind Cloudflare Access, so DJs can run their own SQL over the catalog. See README.md for what the data holds.

## How it fits

- **Data source**: WXYC/discogs-etl's daily `sync-library.sh` builds `library.db` from Backend-Service `GET /library/export` and uploads it as the `library.db` asset on the public `streaming-data-v1` release of WXYC/library-metadata-lookup. This repo only reads that asset. It never talks to Backend-Service, LML or any database.
- **Deploy-time fetch**: `catalog_explorer.fetch` runs before the deploy bundle is built. It downloads the asset with retries (the URL 404s briefly while `gh release upload --clobber` replaces it), checks `PRAGMA integrity_check`, the three required tables and a 50,000-row floor on `library`, and writes `library.version` (the asset's `updated_at`). A failed check fails the deploy, so the previous deployment keeps serving. The file ships inside the artifact, so serving never depends on a fetch.
- **Serving**: `catalog_explorer.app` builds one ASGI app and every host serves that same object (`uvicorn catalog_explorer.app:app` locally, the Lambda handler on AWS). It attaches `library.db` immutable with `metadata.yaml` (descriptions, canned queries) and `SETTINGS` (3 s query limit, 2,000-row cap, whole-database download and CSV streaming off, because a Lambda response is capped at 6 MB). Files resolve from `CATALOG_EXPLORER_ROOT`, then `LAMBDA_TASK_ROOT`, then the working directory.
- **Layers**, outermost first: `AccessGate` (logs its own refusals and its 503 when the signing keys are unreachable), then `ServerErrorLogger` (logs every 5xx and unhandled exception from Datasette as ERROR with the path, never the query string; Datasette itself turns exceptions into 500 pages without a log record), then Datasette. The logger sits inside the gate so nothing is logged twice.
- **No plugin entry point.** Datasette loads every installed `datasette` entry point, and with uv's editable install that would wrap the app in a second gate. `tests/unit/test_app.py` pins exactly one `AccessGate` and no `catalog-explorer` plugin; do not reintroduce one.

## The origin-check invariant

Cloudflare Access only protects traffic that comes through Cloudflare. The origin can be reached around it (a host's own endpoint, or a direct connection to the origin under the public hostname). So `AccessGate` refuses every request without a valid `Cf-Access-Jwt-Assertion`: RS256, signed by a key from `https://<team>/cdn-cgi/access/certs`, `aud` equal to the application's AUD tag, `iss` equal to `https://<team>`, `exp` and `iat` present.

- It **fails closed**: if `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` or `QUERY_LOG_SALT` is unset, every request gets 403.
- The **only** exemption is exactly `GET /healthz`, which returns `{"ok": true, "library_version": ...}` and no catalog data.
- An unreachable certs endpoint is a 503 and an ERROR log (reported to PostHog); an invalid token is a 403 and an INFO log.
- Never add another exemption, expose a host endpoint that bypasses Cloudflare, or move the check into a Datasette permission hook (that would leave static assets and `/-/` pages outside it). The integration tests in `tests/integration/test_datasette.py` pin that every route is gated.

## Logging and errors

`wxyc-etl`'s `init_logger` writes JSON logs and, when `POSTHOG_ERRORS_API_KEY` is set, reports ERROR records to the PostHog Services project (551103) as service `catalog-explorer` with the scheduled-run shape (`posthog_run_ceiling=2`: two events per process or Lambda execution environment, no refill), under [WXYC/wiki `patterns/error-tracking.md`](https://github.com/WXYC/wiki/blob/main/patterns/error-tracking.md). Request logs carry `actor=<hmac>`, a keyed hash of the verified email, never the email, so the logs are not a personal-data store. Keep it that way. Setup runs once per process (`gate_settings` is cached), and `flush_logs()` sends queued PostHog events, which the Lambda handler calls after every invocation. On Lambda, the runtime's own root log handler is removed first, so each line reaches CloudWatch once.

## Deploy

AWS Lambda behind an API Gateway HTTP API custom domain, in account `203767826763` (`us-east-1`), deployed by SAM from GitHub Actions over OIDC. The adapter, template, bootstrap stack and workflow land in the next PRs of the stack; the plan is WXYC/catalog-explorer#1. Runtime variables: `CF_ACCESS_TEAM_DOMAIN` (e.g. `<team>.cloudflareaccess.com`), `CF_ACCESS_AUD`, `QUERY_LOG_SALT` (random, 32+ bytes; rotating it breaks the link between old and new log hashes, which is fine), `POSTHOG_ERRORS_API_KEY`, `WXYC_ENVIRONMENT=production`.

## Cloudflare Access setup

`wxyc.org` DNS is on Cloudflare.

1. Zero Trust > Access > Applications: a self-hosted application for `catalog.wxyc.org`. Copy its **AUD tag** into `CF_ACCESS_AUD`, and the team domain into `CF_ACCESS_TEAM_DOMAIN`.
2. Policy 1, Allow, Include > Emails: the DJ allowlist. Adding or removing a DJ happens here and nowhere else.
3. DNS (a proxied CNAME to the origin, SSL/TLS **Full (strict)**) and a cache rule for `/-/static/*` are set up with the deploy; see the plan.

This is the org's first Cloudflare Access gate.

## Commands

```sh
uv sync --frozen --extra dev
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync pytest -m "not external_api" -q
```

These match `.github/workflows/ci.yml`. `-m external_api` downloads the real asset (~30 MB).

## Conventions

- Python 3.12, `uv`, `ruff` (line length 120), `mypy --strict`, `pytest`. Scaffold copied from `media-worker`.
- Test markers follow the org scheme in [WXYC/wiki `patterns/test-patterns.md`](https://github.com/WXYC/wiki/blob/main/patterns/test-patterns.md); directories say the tier.
- Test-first; parameterize where cases differ only in data. Fixture artists come from `wxyc-shared/src/test-utils/wxyc-example-data.json`.
- Datasette is pinned to 0.65.6 through `uv.lock`. A move to 1.0 needs `Datasette(settings=...)` and the `ds.app()` wrapping rechecked.
- Adding data beyond `library.db` (Backend-Service rotation, metadata, popularity) must come through an export with a per-column allowlist; never a database connection. That is the planned phase 2.
