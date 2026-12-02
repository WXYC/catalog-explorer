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

AWS Lambda behind an API Gateway HTTP API custom domain, in account `203767826763` (`us-east-1`), deployed by SAM. The plan is WXYC/catalog-explorer#1.

- **`catalog_explorer.lambda_handler.handler`**: thin entry point that calls `lambda_adapter.make_handler()` at import, so Datasette's startup runs during Lambda's init phase and stays out of the first request's 10 s budget. `make_handler()` wraps `create_app()` in Mangum (`lifespan="off"`; Datasette 0.65 starts up on the first request) and calls `flush_logs()` after every invocation, because a frozen environment would hold queued PostHog events. `ServerErrorLogger` logs and answers Datasette exceptions with a 500 without re-raising, so Datasette errors are logged once while gate errors are still logged by Mangum.
- **`scripts/build_bundle.sh`** assembles `build/`, which is `template.yaml`'s `CodeUri`: runtime requirements exported from `uv.lock` (SAM's python3.12 builder installs them), the package **copied, not installed**, `metadata.yaml`, the fetched `library.db` + `library.version`, and `inspect-data.json` from `datasette inspect`, so a cold start neither hashes the catalog nor counts its tables. A failed fetch stops the deploy, so the live function keeps its bundle. `SKIP_FETCH=1` builds everything else for a quick check.
- **`template.yaml`** (stack `catalog-explorer`): the function (python3.12, x86_64, 1024 MB, 10 s, reserved concurrency 20, since one page fetches ~7 static files in parallel), an HTTP API with `DisableExecuteApiEndpoint: true` and the catch-all `$default` route, an API mapping onto the existing `catalog.wxyc.org` domain with an empty key (Datasette links from `/`), a 14-day log group, and two alarms (`catalog-explorer-throttles`, `catalog-explorer-errors`; 1+ in 2 of 3 five-minute periods, missing data not breaching) emailing the `catalog-explorer-alerts` topic. The `Errors` alarm counts crashes and timeouts only; a 500 page is an ERROR log that reaches PostHog.
- **Naming**: every named resource starts with `catalog-explorer`, the prefix the deploy role is scoped to, and the function has no explicit role, so SAM names it `catalog-explorer-CatalogExplorerFunctionRole-*`, the only role name the deploy role may manage. `tests/unit/test_template.py` pins both.
- **`samconfig.toml`** uses the existing SAM managed bucket, never `resolve_s3` (the scoped role cannot touch the `aws-sam-cli-managed-default` stack).
- **`bootstrap/deploy-role.yaml`** (stack `catalog-explorer-deploy`, deployed once by an admin; runbook in `bootstrap/README.md`): the ACM certificate, the `catalog.wxyc.org` custom domain, and the `wxyc-catalog-explorer-deploy` role. The role is named outside the patterns it is granted, so it cannot edit itself; `tests/unit/test_bootstrap.py` and `bootstrap/simulate-deploy-role.sh` both check that. It references the account's existing GitHub OIDC provider and never declares one (WXYC/wxyc-canary#132).
- **`.github/workflows/deploy.yml`**: on push to `main`, on `workflow_dispatch` (`force`), and every 4 hours. A cheap `decide` job reads the published asset's `updated_at` and what `/healthz` serves (both `library_version` and `commit`, via `scripts/read_healthz.sh` and an Access service token, with no AWS call). It deploys when the asset differs from what is served, when main's head differs from the served commit, or when forced, so a push whose run was cancelled in the queue is still deployed by the next scheduled run. On code deploys it runs `ci.yml` first (as a reusable workflow, so pushes to `main` run CI once; catalog-only deploys skip it since the commit already passed), builds the bundle with `env -u SKIP_FETCH scripts/build_bundle.sh` (which refuses to finish without the three catalog files), runs `sam build` + `sam deploy` using `samconfig.toml` and the deploy role over OIDC, and waits up to 5 minutes for `/healthz` to serve the exact bundled `build/library.version` and `GITHUB_SHA`. Concurrency is on the deploy job alone. A separate `freshness` job fails when the asset is more than 36 hours old (the daily sync stopped), and a `notify` job posts to Slack when any job fails, including the tests.

GitHub **variables**: `AWS_DEPLOY_ROLE_ARN` (the bootstrap stack's `DeployRoleArn` output), `AWS_REGION` (optional, `us-east-1`), `SAM_S3_BUCKET` (optional override), `CF_ACCESS_TEAM_DOMAIN`, `CF_ACCESS_AUD`, `ALERT_EMAIL`. GitHub **secrets**, set by an admin and never printed: `QUERY_LOG_SALT` (`openssl rand -hex 32`), `POSTHOG_ERRORS_API_KEY`, `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` (an Access service token allowed by a Service Auth policy, for the workflow's `/healthz` reads), `SLACK_MONITORING_WEBHOOK`. Omitting `POSTHOG_ERRORS_API_KEY` on an update keeps the previous value.

Template parameters they feed: `CfAccessTeamDomain` (`<team>.cloudflareaccess.com`), `CfAccessAud`, `QueryLogSalt` (NoEcho, 32+ characters; rotating it breaks the link between old and new log hashes, which is fine), `PostHogErrorsApiKey` (NoEcho; empty disables reporting), `AlertEmail` (AWS emails it a confirmation link once, and the alarms stay silent until it is clicked).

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
SKIP_FETCH=1 scripts/build_bundle.sh   # bundle shape without the 30 MB fetch
```

These match `.github/workflows/ci.yml`. `-m external_api` downloads the real asset (~30 MB).

## Conventions

- Python 3.12, `uv`, `ruff` (line length 120), `mypy --strict`, `pytest`. Scaffold copied from `media-worker`.
- Test markers follow the org scheme in [WXYC/wiki `patterns/test-patterns.md`](https://github.com/WXYC/wiki/blob/main/patterns/test-patterns.md); directories say the tier.
- Test-first; parameterize where cases differ only in data. Fixture artists come from `wxyc-shared/src/test-utils/wxyc-example-data.json`.
- Datasette is pinned to 0.65.6 through `uv.lock`. A move to 1.0 needs `Datasette(settings=...)` and the `ds.app()` wrapping rechecked.
- Adding data beyond `library.db` (Backend-Service rotation, metadata, popularity) must come through an export with a per-column allowlist; never a database connection. That is the planned phase 2.
