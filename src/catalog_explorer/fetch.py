"""Download the public ``library.db`` release asset at deploy time and refuse anything short of a whole catalog.

discogs-etl's daily library sync builds ``library.db`` from Backend-Service's catalog export and publishes it as the
``library.db`` asset on the public ``streaming-data-v1`` release of ``WXYC/library-metadata-lookup``. This module runs
before the deploy bundle is built, so the file ships inside the deployed artifact: a failed or short fetch fails the
deploy while the previous deployment keeps serving.

Run as ``python -m catalog_explorer.fetch --dest-dir <dir>``. Exit status 0 means ``library.db`` and
``library.version`` (the asset's ``updated_at``) were both installed; 1 means neither was.
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, Any

log = logging.getLogger(__name__)

RELEASE_API_URL = "https://api.github.com/repos/WXYC/library-metadata-lookup/releases/tags/streaming-data-v1"
LIBRARY_DB_URL = "https://github.com/WXYC/library-metadata-lookup/releases/download/streaming-data-v1/library.db"
ASSET_NAME = "library.db"
REQUIRED_TABLES = ("library", "compilation_track_artist", "streaming_links")
DEFAULT_MIN_ROWS = 50_000
"""Row floor for ``library``. The catalog held 64,433 rows on 2026-12-01; far below that is a truncated export."""

Opener = Callable[..., IO[bytes]]
_default_opener: Opener = urllib.request.urlopen


class LibraryDbInvalidError(Exception):
    """The downloaded file is not a whole, readable catalog."""


def validate_library_db(path: Path, *, min_rows: int) -> int:
    """Check ``path`` is an intact SQLite catalog with the expected tables and at least ``min_rows`` library rows.

    Returns the ``library`` row count. Raises :class:`LibraryDbInvalidError` otherwise.
    """
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise LibraryDbInvalidError(f"cannot open {path}: {exc}") from exc
    try:
        (status,) = conn.execute("PRAGMA integrity_check").fetchone()
        if status != "ok":
            raise LibraryDbInvalidError(f"integrity_check failed: {status}")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in REQUIRED_TABLES:
            if table not in tables:
                raise LibraryDbInvalidError(f"missing table {table}")
        (rows,) = conn.execute("SELECT count(*) FROM library").fetchone()
    except sqlite3.DatabaseError as exc:
        raise LibraryDbInvalidError(f"{path} is not a readable SQLite database: {exc}") from exc
    finally:
        conn.close()
    if rows < min_rows:
        raise LibraryDbInvalidError(f"library has {rows} rows, below the row floor of {min_rows}")
    return int(rows)


class AssetUnavailableError(Exception):
    """The release has no ``library.db`` asset right now, or it changed during the download. Worth retrying."""


RETRYABLE = (OSError, http.client.HTTPException, AssetUnavailableError)
"""Failures that a later attempt can fix: network errors (``URLError``, ``TimeoutError`` and ``ConnectionError`` are all
``OSError``), a body cut short (``IncompleteRead``), and an asset that is mid-replacement. A catalog that downloads
whole but fails validation is not retried: the same asset would fail the same way."""


def fetch_asset_version(api_url: str = RELEASE_API_URL, *, opener: Opener | None = None) -> str:
    """Return the ``updated_at`` of the release's ``library.db`` asset, the version the explorer serves.

    Sends ``GITHUB_TOKEN`` when it is set, because anonymous API calls share a 60-an-hour limit per IP, and CI runners
    share IPs.
    """
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(api_url, headers=headers)
    with (opener or _default_opener)(request, timeout=30) as response:
        release: dict[str, Any] = json.load(response)
    for asset in release.get("assets", []):
        if asset.get("name") == ASSET_NAME:
            return str(asset["updated_at"])
    raise AssetUnavailableError(f"release has no {ASSET_NAME} asset")


def _attempt(dest_dir: Path, *, min_rows: int, opener: Opener) -> tuple[str, int]:
    """One fetch: read the version, download, confirm the version did not change, validate, then install both files."""
    version = fetch_asset_version(opener=opener)
    with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
        staged_db = Path(tmp) / ASSET_NAME
        with opener(LIBRARY_DB_URL, timeout=120) as response, staged_db.open("wb") as out:
            shutil.copyfileobj(response, out)
        after = fetch_asset_version(opener=opener)
        if after != version:
            raise AssetUnavailableError(f"{ASSET_NAME} was replaced during the download ({version} -> {after})")
        rows = validate_library_db(staged_db, min_rows=min_rows)
        staged_version = Path(tmp) / "library.version"
        staged_version.write_text(version)
        staged_db.replace(dest_dir / ASSET_NAME)
        staged_version.replace(dest_dir / "library.version")
    return version, rows


def fetch_catalog(
    dest_dir: Path,
    *,
    min_rows: int = DEFAULT_MIN_ROWS,
    attempts: int = 6,
    backoff_seconds: float = 20,
    opener: Opener | None = None,
    sleep: Callable[[float], None] | None = None,
) -> str:
    """Install ``library.db`` and the matching ``library.version`` into ``dest_dir``; return the version.

    Retries, with linear backoff, cover the window in which discogs-etl's ``gh release upload --clobber`` has deleted
    the old asset and not yet uploaded the new one, plus ordinary network failures. The version is read before and
    after the download, so ``library.version`` always names the file installed beside it. Nothing is installed unless
    an attempt succeeds completely.
    """
    open_url = opener or _default_opener
    wait = sleep or time.sleep
    for attempt in range(1, attempts + 1):
        try:
            version, rows = _attempt(dest_dir, min_rows=min_rows, opener=open_url)
        except RETRYABLE as exc:
            if attempt == attempts:
                log.error("library.db fetch failed after %d attempts: %s", attempts, exc)
                raise
            delay = backoff_seconds * attempt
            log.warning("library.db fetch failed (attempt %d/%d): %s; retrying in %ss", attempt, attempts, exc, delay)
            wait(delay)
            continue
        log.info("installed library.db version %s with %d library rows", version, rows)
        return version
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises


def main(argv: Sequence[str] | None = None) -> int:
    """Fetch, validate and install ``library.db`` plus ``library.version`` into ``--dest-dir``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest-dir", type=Path, required=True)
    parser.add_argument("--min-rows", type=int, default=DEFAULT_MIN_ROWS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        fetch_catalog(args.dest_dir, min_rows=args.min_rows)
    except (LibraryDbInvalidError, *RETRYABLE) as exc:
        log.error("library.db fetch failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
