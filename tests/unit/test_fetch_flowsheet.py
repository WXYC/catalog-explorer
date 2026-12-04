"""Tests for the flowsheet.db exporter: pagination, gzip decoding, auth lifecycle, and validation."""

from __future__ import annotations

import gzip
import io
import json
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from catalog_explorer.fetch_flowsheet import (
    BackendAuthClient,
    FlowsheetDbInvalidError,
    fetch_flowsheet_db,
    validate_flowsheet_db,
)


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        self._bio = io.BytesIO(body)
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._bio.read()

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def test_fetch_flowsheet_db_paginates_decompresses_and_validates(tmp_path: Path) -> None:
    calls: list[str] = []
    pages: dict[tuple[str, int], tuple[list[dict[str, Any]], int | None]] = {
        ("specialty_shows", 0): (
            [{"id": 1, "specialty_name": "Backyard BBQ", "slug": "bbq", "logs_playcuts": True, "active": True}],
            None,
        ),
        ("shows", 0): (
            [{"id": 10, "specialty_id": 1, "show_name": "BBQ Hour", "start_time": "2026-12-01T20:00:00Z"}],
            None,
        ),
        ("rotation", 0): (
            [
                {
                    "id": 5,
                    "album_id": 100,
                    "legacy_library_release_id": 42,
                    "rotation_bin": "H",
                    "artist_name": "Stereolab",
                }
            ],
            None,
        ),
        ("flowsheet", 0): (
            [
                {
                    "id": 1,
                    "show_id": 10,
                    "legacy_release_id": 42,
                    "entry_type": "track",
                    "artist_name": "Stereolab",
                    "track_title": "French Disko",
                    "request_flag": True,
                    "segue": False,
                    "add_time": "2026-12-01T20:05:00Z",
                    "dj_name": "DJ Test",
                }
            ],
            1,
        ),
        ("flowsheet", 1): (
            [
                {
                    "id": 2,
                    "show_id": 10,
                    "legacy_release_id": 42,
                    "entry_type": "track",
                    "artist_name": "Juana Molina",
                    "track_title": "Eras",
                    "request_flag": False,
                    "segue": True,
                    "add_time": "2026-12-01T20:10:00Z",
                    "dj_name": "DJ Test",
                }
            ],
            None,
        ),
    }

    def fake_opener(req: Any, timeout: int = 30) -> _FakeResponse:
        parsed = urlparse(req.full_url)
        calls.append(f"{req.get_method()} {parsed.path}")
        if parsed.path == "/auth/sign-in/email":
            return _FakeResponse(b'{"user": {}}')
        if parsed.path == "/auth/token":
            return _FakeResponse(b'{"token": "jwt-123"}')
        if parsed.path == "/auth/sign-out":
            return _FakeResponse(b"{}")
        if parsed.path == "/flowsheet/export":
            assert req.headers["Authorization"] == "Bearer jwt-123"
            qs = parse_qs(parsed.query)
            table = qs["table"][0]
            after_id = int(qs["after_id"][0])
            rows, next_cursor = pages[(table, after_id)]
            ndjson = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
            hdrs: dict[str, str] = {"Content-Encoding": "gzip"}
            if next_cursor is not None:
                hdrs["X-Next-Cursor"] = str(next_cursor)
            return _FakeResponse(gzip.compress(ndjson), hdrs)
        raise AssertionError(f"unexpected URL: {req.full_url}")

    client = BackendAuthClient("https://api.wxyc.org", email="svc@wxyc.invalid", password="pw", opener=fake_opener)
    rows, version = fetch_flowsheet_db(tmp_path, client=client, page_limit=1, min_rows=2)

    assert rows == 2
    assert version == "2026-12-01T20:10:00Z"
    assert (tmp_path / "flowsheet.version").read_text() == "2026-12-01T20:10:00Z\n"
    assert calls[0] == "POST /auth/sign-in/email"
    assert calls[1] == "GET /auth/token"
    assert calls[-1] == "POST /auth/sign-out"

    conn = sqlite3.connect(tmp_path / "flowsheet.db")
    try:
        artists = [r[0] for r in conn.execute("SELECT artist_name FROM flowsheet ORDER BY id")]
        assert artists == ["Stereolab", "Juana Molina"]
        fts_hits = [
            r[0]
            for r in conn.execute(
                "SELECT f.artist_name FROM flowsheet f "
                "WHERE f.id IN ("
                "SELECT rowid FROM flowsheet_fts WHERE flowsheet_fts MATCH 'artist_name:\"Juana Molina\"'"
                ")"
            )
        ]
        assert fts_hits == ["Juana Molina"]
        (fts_sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'flowsheet_fts'").fetchone()
        assert 'content="flowsheet"' in fts_sql
        (show_name,) = conn.execute("SELECT show_name FROM shows WHERE id = 10").fetchone()
        assert show_name == "BBQ Hour"
    finally:
        conn.close()


def test_validate_flowsheet_db_rejects_below_row_floor(tmp_path: Path) -> None:
    db_path = tmp_path / "flowsheet.db"
    conn = sqlite3.connect(db_path)
    for t in ("specialty_shows", "shows", "rotation"):
        conn.execute(f"CREATE TABLE {t} (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE flowsheet (id INTEGER PRIMARY KEY, add_time TEXT)")
    conn.execute("INSERT INTO flowsheet VALUES (1, '2026-12-01T00:00:00Z')")
    conn.commit()
    conn.close()

    with pytest.raises(FlowsheetDbInvalidError, match="below the row floor"):
        validate_flowsheet_db(db_path, min_rows=10)
