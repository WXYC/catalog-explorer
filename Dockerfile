# Serves the public library.db read-only with Datasette behind the Cloudflare Access gate.
# library.db is fetched and validated at BUILD time, so restarts reuse the last good file and a bad fetch
# fails the build while Railway keeps serving the previous deployment.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    APP_DIR=/app \
    LIBRARY_VERSION_FILE=/app/library.version

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-install-project
COPY src ./src
RUN uv sync --frozen
COPY metadata.yaml ./

# library.target-version is committed as a placeholder; refresh.yml overwrites it with the published asset's
# updated_at before `railway up`. Copying it changes this layer whenever a new library.db is published, so Docker's
# build cache can never serve a stale fetch.
COPY library.target-version ./
RUN python -m catalog_explorer.fetch --dest-dir /app

USER nobody
EXPOSE 8080
CMD ["python", "-m", "catalog_explorer.command"]
