"""Download the public ``library.db`` release asset at image build time and refuse anything short of a whole catalog.

discogs-etl's daily library sync builds ``library.db`` from Backend-Service's catalog export and publishes it as the
``library.db`` asset on the public ``streaming-data-v1`` release of ``WXYC/library-metadata-lookup``. This module runs
in the Dockerfile, so the file is baked into the image: a crash restart reuses the last good file, and a failed fetch
fails the build while Railway keeps serving the previous deployment.

Run as ``python -m catalog_explorer.fetch --dest-dir /app``. Exit status 0 means ``library.db`` and
``library.version`` (the asset's ``updated_at``) were written; 1 means nothing was written.
"""

from __future__ import annotations

import argparse
import json
import logging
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


def download_with_retries(
    url: str,
    dest: Path,
    *,
    attempts: int = 6,
    backoff_seconds: float = 20,
    opener: Opener | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Download ``url`` to ``dest``, retrying with linear backoff.

    Retries cover the window in which discogs-etl's ``gh release upload --clobber`` has deleted the old asset and not
    yet uploaded the new one, so the URL 404s. ``dest`` is written only once a download completes.
    """
    open_url = opener or _default_opener
    for attempt in range(1, attempts + 1):
        try:
            with open_url(url, timeout=120) as response, dest.open("wb") as out:
                shutil.copyfileobj(response, out)
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            dest.unlink(missing_ok=True)
            if attempt == attempts:
                log.error("download of %s failed after %d attempts: %s", url, attempts, exc)
                raise
            wait = backoff_seconds * attempt
            log.warning("download of %s failed (attempt %d/%d): %s; retrying in %ss", url, attempt, attempts, exc, wait)
            sleep(wait)


def fetch_asset_version(api_url: str = RELEASE_API_URL, *, opener: Opener | None = None) -> str:
    """Return the ``updated_at`` of the release's ``library.db`` asset, the version the explorer serves."""
    request = urllib.request.Request(api_url, headers={"Accept": "application/vnd.github+json"})
    with (opener or _default_opener)(request, timeout=30) as response:
        release: dict[str, Any] = json.load(response)
    for asset in release.get("assets", []):
        if asset.get("name") == ASSET_NAME:
            return str(asset["updated_at"])
    raise LibraryDbInvalidError(f"release has no {ASSET_NAME} asset")


def main(argv: Sequence[str] | None = None) -> int:
    """Fetch, validate and install ``library.db`` plus ``library.version`` into ``--dest-dir``."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest-dir", type=Path, required=True)
    parser.add_argument("--min-rows", type=int, default=DEFAULT_MIN_ROWS)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    dest_dir: Path = args.dest_dir
    try:
        version = fetch_asset_version()
        with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
            staged = Path(tmp) / ASSET_NAME
            download_with_retries(LIBRARY_DB_URL, staged)
            rows = validate_library_db(staged, min_rows=args.min_rows)
            staged.replace(dest_dir / ASSET_NAME)
        (dest_dir / "library.version").write_text(version)
    except (LibraryDbInvalidError, urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        log.error("library.db fetch failed: %s", exc)
        return 1
    log.info("installed library.db version %s with %d library rows", version, rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
