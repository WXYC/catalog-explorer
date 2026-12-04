"""Export the PII-free flowsheet archive from Backend-Service into a read-only ``flowsheet.db`` at deploy time.

Calls Backend-Service's allowlisted, keyset-paginated ``GET /flowsheet/export`` endpoint using the least-privileged
``catalog:read`` service account (the same auth flow ``discogs-etl`` uses for ``/library/catalog``), builds an indexed
SQLite database with ``flowsheet``, ``shows``, ``specialty_shows``, and ``rotation``, validates integrity and row
floors, and writes ``flowsheet.db`` + ``flowsheet.version`` (the max ``flowsheet.add_time``) atomically.

Run as ``python -m catalog_explorer.fetch_flowsheet --dest-dir build``.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import http.cookiejar
import json
import logging
import os
import sqlite3
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_BACKEND_URL = "https://api.wxyc.org"
AUTH_ORIGIN = "https://dj.wxyc.org"
DEFAULT_PAGE_LIMIT = 50_000
DEFAULT_MIN_FLOWSHEET_ROWS = 1_000_000
"""Row floor for ``flowsheet``. Prod held ~2.6M rows on 2026-12-02; far below that is a truncated export."""

EXPORT_TABLES: tuple[str, ...] = ("specialty_shows", "shows", "rotation", "flowsheet")

TABLE_SCHEMAS: dict[str, tuple[tuple[str, str], ...]] = {
    "specialty_shows": (
        ("id", "INTEGER PRIMARY KEY"),
        ("specialty_name", "TEXT"),
        ("description", "TEXT"),
        ("slug", "TEXT"),
        ("short_name", "TEXT"),
        ("tagline", "TEXT"),
        ("logs_playcuts", "INTEGER"),
        ("active", "INTEGER"),
    ),
    "shows": (
        ("id", "INTEGER PRIMARY KEY"),
        ("specialty_id", "INTEGER"),
        ("legacy_show_id", "INTEGER"),
        ("dj_name_override", "TEXT"),
        ("show_name", "TEXT"),
        ("request_mode", "TEXT"),
        ("start_time", "TEXT"),
        ("end_time", "TEXT"),
    ),
    "rotation": (
        ("id", "INTEGER PRIMARY KEY"),
        ("album_id", "INTEGER"),
        ("legacy_library_release_id", "INTEGER"),
        ("rotation_bin", "TEXT"),
        ("add_date", "TEXT"),
        ("kill_date", "TEXT"),
        ("artist_name", "TEXT"),
        ("album_title", "TEXT"),
        ("record_label", "TEXT"),
        ("format_id", "INTEGER"),
        ("label_id", "INTEGER"),
        ("discogs_release_id", "INTEGER"),
    ),
    "flowsheet": (
        ("id", "INTEGER PRIMARY KEY"),
        ("show_id", "INTEGER"),
        ("album_id", "INTEGER"),
        ("legacy_release_id", "INTEGER"),
        ("rotation_id", "INTEGER"),
        ("entry_type", "TEXT"),
        ("track_title", "TEXT"),
        ("track_position", "TEXT"),
        ("album_title", "TEXT"),
        ("artist_name", "TEXT"),
        ("record_label", "TEXT"),
        ("label_id", "INTEGER"),
        ("play_order", "INTEGER"),
        ("request_flag", "INTEGER"),
        ("segue", "INTEGER"),
        ("message", "TEXT"),
        ("spotlight_role", "TEXT"),
        ("spotlight_name", "TEXT"),
        ("add_time", "TEXT"),
        ("radio_hour", "TEXT"),
        ("dj_name", "TEXT"),
        ("release_year", "INTEGER"),
        ("composer", "TEXT"),
    ),
}

INDEXES: tuple[str, ...] = (
    "CREATE INDEX idx_flowsheet_add_time ON flowsheet (add_time DESC)",
    "CREATE INDEX idx_flowsheet_type_add_time ON flowsheet (entry_type, add_time DESC)",
    "CREATE INDEX idx_flowsheet_artist_nocase ON flowsheet (artist_name COLLATE NOCASE, add_time DESC)",
    "CREATE INDEX idx_flowsheet_dj_nocase ON flowsheet (dj_name COLLATE NOCASE, add_time DESC)",
    "CREATE INDEX idx_flowsheet_show_id ON flowsheet (show_id)",
    "CREATE INDEX idx_flowsheet_legacy_release_id ON flowsheet (legacy_release_id)",
    "CREATE INDEX idx_shows_start_time ON shows (start_time DESC)",
    "CREATE INDEX idx_shows_specialty_id ON shows (specialty_id)",
    "CREATE INDEX idx_rotation_bin_kill ON rotation (rotation_bin, kill_date)",
    "CREATE INDEX idx_rotation_legacy_release_id ON rotation (legacy_library_release_id)",
)

FTS_DDL: tuple[str, ...] = (
    (
        "CREATE VIRTUAL TABLE flowsheet_fts USING fts5("
        "artist_name, track_title, album_title, record_label, dj_name, "
        "content=\"flowsheet\", content_rowid='id', tokenize='unicode61 remove_diacritics 2'"
        ")"
    ),
    "INSERT INTO flowsheet_fts(flowsheet_fts) VALUES('rebuild')",
)

RETRYABLE = (
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
    ssl.SSLError,
    http.client.HTTPException,
)

# Re-mint the 15-minute JWT well before expiry during multi-minute full exports.
TOKEN_REFRESH_INTERVAL_SECONDS = 600.0


class FlowsheetDbInvalidError(Exception):
    """The built flowsheet.db failed integrity, schema, or row-floor checks."""


class BackendAuthClient:
    """Authenticate against Backend-Service with the catalog:read service account (or a static token)."""

    def __init__(
        self,
        base_url: str,
        *,
        email: str | None = None,
        password: str | None = None,
        static_token: str | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._email = email
        self._password = password
        self._static_token = static_token
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = opener or urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._cookie_jar)).open
        self._token: str | None = static_token
        self._token_minted_at: float = 0.0
        self._signed_in = False

    def _request_json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Origin": AUTH_ORIGIN, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        with self._opener(req, timeout=30) as resp:
            raw: bytes = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def sign_in(self) -> None:
        if self._static_token:
            return
        if not self._email or not self._password:
            raise RuntimeError("Set BACKEND_CATALOG_EMAIL and BACKEND_CATALOG_PASSWORD (or BACKEND_CATALOG_TOKEN)")
        self._request_json("POST", "/auth/sign-in/email", {"email": self._email, "password": self._password})
        self._signed_in = True
        self.refresh_token()

    def refresh_token(self) -> str:
        if self._static_token:
            return self._static_token
        payload = self._request_json("GET", "/auth/token")
        token = payload.get("token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Backend /auth/token did not return a JWT")
        self._token = token
        self._token_minted_at = time.monotonic()
        return token

    def get_token(self) -> str:
        if self._static_token:
            return self._static_token
        if self._token is None or (time.monotonic() - self._token_minted_at) >= TOKEN_REFRESH_INTERVAL_SECONDS:
            return self.refresh_token()
        return self._token

    def sign_out(self) -> None:
        if not self._signed_in:
            return
        try:
            self._request_json("POST", "/auth/sign-out", {})
        except Exception:  # noqa: BLE001 - best-effort cleanup
            log.warning("best-effort /auth/sign-out failed", exc_info=True)
        finally:
            self._signed_in = False

    def fetch_export_page(self, table: str, *, after_id: int, limit: int, retries: int = 3) -> tuple[bytes, int | None]:
        """Fetch one gzipped NDJSON page and return ``(ndjson_bytes, next_cursor)``."""
        query = urllib.parse.urlencode({"table": table, "after_id": after_id, "limit": limit})
        url = f"{self.base_url}/flowsheet/export?{query}"
        for attempt in range(1, retries + 1):
            headers = {
                "Authorization": f"Bearer {self.get_token()}",
                "Accept": "application/x-ndjson",
                "Accept-Encoding": "gzip",
            }
            req = urllib.request.Request(url, headers=headers)
            try:
                with self._opener(req, timeout=60) as resp:
                    raw: bytes = resp.read()
                    encoding = resp.headers.get("Content-Encoding", "")
                    body = gzip.decompress(raw) if "gzip" in encoding.lower() else raw
                    next_hdr = resp.headers.get("X-Next-Cursor")
                    next_cursor = int(next_hdr) if next_hdr else None
                    return body, next_cursor
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not self._static_token and attempt < retries:
                    log.warning(
                        "401 on %s after_id=%d; refreshing JWT (attempt %d/%d)", table, after_id, attempt, retries
                    )
                    self.refresh_token()
                    continue
                if exc.code >= 500 and attempt < retries:
                    time.sleep(2 * attempt)
                    continue
                raise
            except RETRYABLE:
                if attempt == retries:
                    raise
                time.sleep(2 * attempt)
        raise AssertionError("unreachable")


def _create_schema(conn: sqlite3.Connection) -> None:
    for table, cols in TABLE_SCHEMAS.items():
        col_defs = ", ".join(f"{name} {col_type}" for name, col_type in cols)
        conn.execute(f"CREATE TABLE {table} ({col_defs})")


def _insert_ndjson_page(conn: sqlite3.Connection, table: str, ndjson_bytes: bytes) -> int:
    if not ndjson_bytes:
        return 0
    col_names = [name for name, _ in TABLE_SCHEMAS[table]]
    placeholders = ", ".join("?" for _ in col_names)
    sql = f"INSERT INTO {table} ({', '.join(col_names)}) VALUES ({placeholders})"
    rows: list[tuple[Any, ...]] = []
    for line in ndjson_bytes.splitlines():
        if not line:
            continue
        obj: dict[str, Any] = json.loads(line)
        rows.append(tuple(int(v) if isinstance(v, bool) else v for v in (obj.get(col) for col in col_names)))
    if rows:
        conn.executemany(sql, rows)
    return len(rows)


def validate_flowsheet_db(path: Path, *, min_rows: int) -> tuple[int, str]:
    """Validate SQLite integrity, required tables, and flowsheet row floor. Returns ``(row_count, version)``."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise FlowsheetDbInvalidError(f"cannot open {path}: {exc}") from exc
    try:
        (status,) = conn.execute("PRAGMA integrity_check").fetchone()
        if status != "ok":
            raise FlowsheetDbInvalidError(f"integrity_check failed: {status}")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in EXPORT_TABLES:
            if table not in tables:
                raise FlowsheetDbInvalidError(f"missing table {table}")
        (rows,) = conn.execute("SELECT count(*) FROM flowsheet").fetchone()
        (max_add_time,) = conn.execute("SELECT max(add_time) FROM flowsheet").fetchone()
    except sqlite3.DatabaseError as exc:
        raise FlowsheetDbInvalidError(f"{path} is not a readable SQLite database: {exc}") from exc
    finally:
        conn.close()
    if rows < min_rows:
        raise FlowsheetDbInvalidError(f"flowsheet has {rows} rows, below the row floor of {min_rows}")
    version = str(max_add_time) if max_add_time else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return int(rows), version


def fetch_flowsheet_db(
    dest_dir: Path,
    *,
    client: BackendAuthClient,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    min_rows: int = DEFAULT_MIN_FLOWSHEET_ROWS,
) -> tuple[int, str]:
    """Export all four tables into ``dest_dir/flowsheet.db`` and ``dest_dir/flowsheet.version``."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    client.sign_in()
    try:
        with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
            staged_db = Path(tmp) / "flowsheet.db"
            conn = sqlite3.connect(staged_db)
            try:
                conn.execute("PRAGMA journal_mode = OFF")
                conn.execute("PRAGMA synchronous = OFF")
                conn.execute("PRAGMA temp_store = MEMORY")
                _create_schema(conn)
                for table in EXPORT_TABLES:
                    after_id = 0
                    total = 0
                    while True:
                        ndjson, next_cursor = client.fetch_export_page(table, after_id=after_id, limit=page_limit)
                        inserted = _insert_ndjson_page(conn, table, ndjson)
                        total += inserted
                        if next_cursor is None:
                            break
                        after_id = next_cursor
                    conn.commit()
                    log.info("exported %s: %d rows", table, total)
                log.info("building indexes, FTS5 table, and running ANALYZE")
                for ddl in INDEXES:
                    conn.execute(ddl)
                for ddl in FTS_DDL:
                    conn.execute(ddl)
                conn.execute("ANALYZE")
                conn.commit()
                conn.execute("PRAGMA journal_mode = DELETE")
            finally:
                conn.close()

            rows, version = validate_flowsheet_db(staged_db, min_rows=min_rows)
            staged_version = Path(tmp) / "flowsheet.version"
            staged_version.write_text(f"{version}\n")
            staged_db.replace(dest_dir / "flowsheet.db")
            staged_version.replace(dest_dir / "flowsheet.version")
            return rows, version
    finally:
        client.sign_out()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[fetch_flowsheet] %(message)s")
    parser = argparse.ArgumentParser(description="Build flowsheet.db from Backend-Service's allowlisted export.")
    parser.add_argument("--dest-dir", type=Path, required=True)
    parser.add_argument("--backend-url", default=os.environ.get("BACKEND_CATALOG_URL", DEFAULT_BACKEND_URL))
    parser.add_argument("--page-limit", type=int, default=DEFAULT_PAGE_LIMIT)
    parser.add_argument("--min-rows", type=int, default=DEFAULT_MIN_FLOWSHEET_ROWS)
    args = parser.parse_args(argv)

    client = BackendAuthClient(
        args.backend_url,
        email=os.environ.get("BACKEND_CATALOG_EMAIL"),
        password=os.environ.get("BACKEND_CATALOG_PASSWORD"),
        static_token=os.environ.get("BACKEND_CATALOG_TOKEN"),
    )
    try:
        rows, version = fetch_flowsheet_db(
            args.dest_dir, client=client, page_limit=args.page_limit, min_rows=args.min_rows
        )
    except Exception as exc:  # noqa: BLE001
        log.error("flowsheet export failed: %s", exc)
        return 1
    log.info("installed flowsheet.db (%d rows, version %s)", rows, version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
