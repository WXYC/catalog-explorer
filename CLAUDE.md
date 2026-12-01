# catalog-explorer

Datasette over the public `library.db`, served read-only at `catalog.wxyc.org` behind Cloudflare Access, so DJs can run their own SQL over the catalog. See README.md for what the data holds.

## How it fits

- **Data source**: WXYC/discogs-etl's daily `sync-library.sh` builds `library.db` from Backend-Service `GET /library/export` and uploads it as the `library.db` asset on the public `streaming-data-v1` release of WXYC/library-metadata-lookup. This repo only reads that asset. It never talks to Backend-Service, LML or any database.
- **Build-time fetch**: `catalog_explorer.fetch` runs in the Dockerfile. It downloads the asset with retries (the URL 404s briefly while `gh release upload --clobber` replaces it), checks `PRAGMA integrity_check`, the three required tables and a 50,000-row floor on `library`, and writes `library.version` (the asset's `updated_at`). A failed check fails the build, so Railway keeps the previous deployment. Because the file is in the image, restarts never depend on a fetch.
- **Serving**: `catalog_explorer.command` builds the `datasette serve -i ...` argv (immutable, 3 s query limit, 2,000-row cap). Datasette 0.65 has no `datasette.yaml`; settings are `--setting` flags, and `metadata.yaml` holds descriptions and canned queries.
- **Access gate**: `catalog_explorer.plugin` (the `cf_access` Datasette entry point) wraps the whole app in `catalog_explorer.access.AccessGate`.

## The origin-check invariant

Cloudflare Access only protects traffic that comes through Cloudflare. The Railway origin can be reached around it (a generated `*.up.railway.app` domain, or Railway's edge with a spoofed `Host`). So `AccessGate` refuses every request without a valid `Cf-Access-Jwt-Assertion`: RS256, signed by a key from `https://<team>/cdn-cgi/access/certs`, `aud` equal to the application's AUD tag, `iss` equal to `https://<team>`, `exp` and `iat` present.

- It **fails closed**: if `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD` or `QUERY_LOG_SALT` is unset, every request gets 403.
- The **only** exemption is exactly `GET /healthz`, which returns `{"ok": true, "library_version": ...}` and no catalog data.
- An unreachable certs endpoint is a 503 and an ERROR log (reported to PostHog); an invalid token is a 403 and an INFO log.
- Never add another exemption, generate a Railway domain, or move the check into a Datasette permission hook (that would leave static assets and `/-/` pages outside it). The integration tests in `tests/integration/test_datasette.py` pin that every route is gated.

## Logging and errors

`wxyc-etl`'s `init_logger` writes JSON logs and, when `POSTHOG_ERRORS_API_KEY` is set, reports ERROR records to the PostHog Services project (551103) as service `catalog-explorer` with a daily ceiling of 50, under [WXYC/wiki `patterns/error-tracking.md`](https://github.com/WXYC/wiki/blob/main/patterns/error-tracking.md). Request logs carry `actor=<hmac>`, a keyed hash of the verified email, never the email, so the logs are not a personal-data store. Keep it that way.

## Deploy

Railway service `catalog-explorer` in the `request-o-matic` project, production environment only, custom domain `catalog.wxyc.org`, **no generated domain**, healthcheck `/healthz` (`railway.toml`). It is not connected to GitHub; deploy with `railway up --service catalog-explorer` after writing the published asset's `updated_at` into `library.target-version` (committed as a placeholder), which busts the Docker cache in front of the fetch. Automated refresh is a follow-up workflow.

Railway variables: `CF_ACCESS_TEAM_DOMAIN` (e.g. `<team>.cloudflareaccess.com`), `CF_ACCESS_AUD`, `QUERY_LOG_SALT` (random, 32+ bytes; rotating it breaks the link between old and new log hashes, which is fine), `POSTHOG_ERRORS_API_KEY`, `WXYC_ENVIRONMENT=production`.

## Cloudflare Access setup

`wxyc.org` DNS is on Cloudflare. The setup is:

1. DNS: a **proxied** CNAME `catalog` pointing to the Railway custom-domain target. With the proxy on, SSL/TLS mode must be **Full (strict)** for this host (Railway serves a valid certificate), or requests loop or fail.
2. Zero Trust > Access > Applications: a self-hosted application for `catalog.wxyc.org`. Copy its **AUD tag** into `CF_ACCESS_AUD`, and the team domain into `CF_ACCESS_TEAM_DOMAIN`.
3. Policy 1, Allow, Include > Emails: the DJ allowlist. Adding or removing a DJ happens here and nowhere else.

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
- Datasette is pinned to 0.65.6 through `uv.lock`. A move to 1.0 needs the `asgi_wrapper` hook and the settings flags rechecked.
- Adding data beyond `library.db` (Backend-Service rotation, metadata, popularity) must come through an export with a per-column allowlist; never a database connection. That is the planned phase 2.
