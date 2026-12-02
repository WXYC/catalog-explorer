#!/usr/bin/env bash
# Assemble build/, the directory SAM zips into the Lambda function (template.yaml: CodeUri: build/).
#
#   build/requirements.txt   runtime dependencies from uv.lock; SAM's python3.12 builder installs them into the zip
#   build/catalog_explorer/  the package, copied rather than installed, so the zip holds no dist-info
#   build/metadata.yaml      Datasette descriptions and canned queries
#   build/library.db         the published catalog, fetched and checked (integrity, tables, row floor)
#   build/library.version    the asset's updated_at, which /healthz reports
#   build/inspect-data.json  `datasette inspect` output, so cold starts skip hashing and counting the catalog
#
# A failed or short fetch exits non-zero, so the deploy stops and the live function keeps its current bundle.
# Usage: scripts/build_bundle.sh            (CI and local)
#        SKIP_FETCH=1 scripts/build_bundle.sh   (everything but the catalog, for a quick local check)
set -euo pipefail

cd "$(dirname "$0")/.."
log() { printf '[build_bundle] %s\n' "$*" >&2; }
trap 'log "FAILED at line $LINENO"' ERR

log "resetting build/"
rm -rf build
mkdir -p build

log "exporting runtime requirements from uv.lock"
uv export --frozen --no-emit-project --no-hashes --quiet > build/requirements.txt
if grep -qiE '^(pytest|mypy|ruff)==' build/requirements.txt; then
  log "dev dependencies leaked into build/requirements.txt"
  exit 1
fi

log "copying the package and metadata.yaml"
cp -R src/catalog_explorer build/
find build -name '__pycache__' -type d -prune -exec rm -rf {} +
cp metadata.yaml build/

if [[ "${SKIP_FETCH:-}" == "1" ]]; then
  log "SKIP_FETCH=1: not fetching library.db; this bundle cannot be deployed"
else
  log "fetching and checking library.db"
  uv run --no-sync python -m catalog_explorer.fetch --dest-dir build
  log "library.version: $(cat build/library.version)"
  log "precomputing Datasette's inspection data (hash, size, table counts)"
  uv run --no-sync datasette inspect build/library.db --inspect-file build/inspect-data.json
fi

log "done: $(du -sh build | cut -f1)"
