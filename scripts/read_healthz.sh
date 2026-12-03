#!/usr/bin/env bash
# Read /healthz through Cloudflare Access with a service token and print "<library_version>\t<flowsheet_version>\t<commit>".
# /healthz is exempt from the app's own gate, but Cloudflare Access still gates it at the edge.
# Exits non-zero if the endpoint is unreachable or does not return JSON.
set -euo pipefail

site="${1:-https://catalog.wxyc.org}"
curl -sf --max-time 20 \
  -H "CF-Access-Client-Id: ${CF_ACCESS_CLIENT_ID:?}" \
  -H "CF-Access-Client-Secret: ${CF_ACCESS_CLIENT_SECRET:?}" \
  "$site/healthz" \
  | jq -er '[.library_version // "unknown", .flowsheet_version // "unknown", .commit // "unknown"] | @tsv'
