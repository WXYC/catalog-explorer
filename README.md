# catalog-explorer

Read-only SQL over the WXYC library catalog, for DJs who want to ask the catalog their own questions. It runs [Datasette](https://datasette.io/) at **https://catalog.wxyc.org**, behind Cloudflare Access.

## What's in it

One SQLite database, `library`, which is the public `library.db` that [WXYC/discogs-etl](https://github.com/WXYC/discogs-etl)'s daily library sync builds from Backend-Service's catalog export and publishes on the [`streaming-data-v1` release](https://github.com/WXYC/library-metadata-lookup/releases/tag/streaming-data-v1) of library-metadata-lookup:

| Table | What it holds |
|---|---|
| `library` | One row per release: artist, title, genre, format, call letters and numbers, alternate names, cross-references |
| `compilation_track_artist` | Track-level artist credits on Various Artists compilations |
| `streaming_links` | Spotify, Apple Music, Deezer, Bandcamp, Tidal, YouTube Music and SoundCloud links matched to releases |
| `library_fts` | Full-text index over the library |

It holds catalog data only. There are no accounts, emails, flowsheet entries or other DJ activity, because none of that is in the source file. `/healthz` reports the version it is serving.

Queries are read-only, stop after 3 seconds, and return at most 2,000 rows.

## Getting access

Ask the station's tech lead to add your email to the Cloudflare Access allowlist. You then sign in at https://catalog.wxyc.org with a one-time code sent to that email.

## Privacy

Request logs record a keyed hash of your email, never the email itself, alongside the page or SQL you requested. Railway keeps logs for its standard retention period.

## Development

```sh
uv sync --extra dev
uv run --no-sync pytest -m "not external_api" -q
```

See [CLAUDE.md](CLAUDE.md) for the architecture, the deploy and the Cloudflare Access setup.
