"""Build-time fetch: download the public library.db with retries and refuse a file that isn't a whole catalog."""

import io
import json
import urllib.error
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from tests_fixtures import make_library_db

from catalog_explorer import fetch
from catalog_explorer.fetch import LibraryDbInvalidError


def test_valid_catalog_returns_its_row_count(tmp_path: Path) -> None:
    db = make_library_db(tmp_path / "library.db", rows=3)
    assert fetch.validate_library_db(db, min_rows=3) == 3


@pytest.mark.parametrize(
    ("rows", "drop", "min_rows", "reason"),
    [
        (2, None, 3, "row floor"),
        (3, "library", 1, "missing table library"),
        (3, "compilation_track_artist", 1, "missing table compilation_track_artist"),
        (3, "streaming_links", 1, "missing table streaming_links"),
    ],
)
def test_incomplete_catalog_is_rejected(
    tmp_path: Path, rows: int, drop: str | None, min_rows: int, reason: str
) -> None:
    db = make_library_db(tmp_path / "library.db", rows=rows, drop=drop)
    with pytest.raises(LibraryDbInvalidError, match=reason):
        fetch.validate_library_db(db, min_rows=min_rows)


def test_file_that_is_not_sqlite_is_rejected(tmp_path: Path) -> None:
    db = tmp_path / "library.db"
    db.write_bytes(b"<html>Not Found</html>")
    with pytest.raises(LibraryDbInvalidError):
        fetch.validate_library_db(db, min_rows=1)


class FakeResponse(io.BytesIO):
    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def scripted_opener(outcomes: list[bytes | Exception]) -> Callable[..., FakeResponse]:
    queue: Iterator[bytes | Exception] = iter(outcomes)

    def opener(url: Any, timeout: float = 0) -> FakeResponse:
        outcome = next(queue)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)

    return opener


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid", code, "error", {}, None)  # type: ignore[arg-type]


def test_download_retries_through_a_transient_404(tmp_path: Path) -> None:
    sleeps: list[float] = []
    dest = tmp_path / "library.db"
    fetch.download_with_retries(
        "https://example.invalid/library.db",
        dest,
        attempts=3,
        backoff_seconds=5,
        opener=scripted_opener([http_error(404), b"payload"]),
        sleep=sleeps.append,
    )
    assert dest.read_bytes() == b"payload"
    assert sleeps == [5]


def test_download_gives_up_after_its_attempts(tmp_path: Path) -> None:
    dest = tmp_path / "library.db"
    with pytest.raises(urllib.error.HTTPError):
        fetch.download_with_retries(
            "https://example.invalid/library.db",
            dest,
            attempts=2,
            backoff_seconds=1,
            opener=scripted_opener([http_error(404), http_error(404)]),
            sleep=lambda _: None,
        )
    assert not dest.exists()


def test_asset_version_is_the_library_db_assets_updated_at() -> None:
    release = {
        "assets": [
            {"name": "other.bin", "updated_at": "2026-11-01T00:00:00Z"},
            {"name": "library.db", "updated_at": "2026-12-01T01:35:50Z"},
        ]
    }
    opener = scripted_opener([json.dumps(release).encode()])
    assert fetch.fetch_asset_version("https://example.invalid/release", opener=opener) == "2026-12-01T01:35:50Z"


def test_main_writes_the_validated_file_and_its_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = make_library_db(tmp_path / "source.db", rows=3)
    release = json.dumps({"assets": [{"name": "library.db", "updated_at": "2026-12-01T01:35:50Z"}]}).encode()
    opener = scripted_opener([release, source.read_bytes()])
    monkeypatch.setattr(fetch, "_default_opener", opener)
    out = tmp_path / "out"
    out.mkdir()

    assert fetch.main(["--dest-dir", str(out), "--min-rows", "3"]) == 0
    assert fetch.validate_library_db(out / "library.db", min_rows=3) == 3
    assert (out / "library.version").read_text() == "2026-12-01T01:35:50Z"


def test_main_fails_and_leaves_no_file_when_the_catalog_is_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_library_db(tmp_path / "source.db", rows=2)
    release = json.dumps({"assets": [{"name": "library.db", "updated_at": "2026-12-01T01:35:50Z"}]}).encode()
    monkeypatch.setattr(fetch, "_default_opener", scripted_opener([release, source.read_bytes()]))
    out = tmp_path / "out"
    out.mkdir()

    assert fetch.main(["--dest-dir", str(out), "--min-rows", "3"]) == 1
    assert not (out / "library.db").exists()
    assert not (out / "library.version").exists()
