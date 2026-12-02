"""Deploy-time fetch: a consistent, retried download of library.db, refusing anything short of a whole catalog."""

import http.client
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


def test_asset_version_is_the_library_db_assets_updated_at() -> None:
    release = {
        "assets": [
            {"name": "other.bin", "updated_at": "2026-11-01T00:00:00Z"},
            {"name": "library.db", "updated_at": "2026-12-01T01:35:50Z"},
        ]
    }
    opener = scripted_opener([json.dumps(release).encode()])
    assert fetch.fetch_asset_version(opener) == "2026-12-01T01:35:50Z"


def release(version: str | None) -> bytes:
    assets = [{"name": "library.db", "updated_at": version}] if version else [{"name": "other.bin"}]
    return json.dumps({"assets": assets}).encode()


V1 = "2026-12-01T01:35:50Z"
V2 = "2026-12-02T01:35:50Z"


@pytest.fixture
def catalog(tmp_path: Path) -> bytes:
    return make_library_db(tmp_path / "source.db", rows=3).read_bytes()


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


def run_fetch(out: Path, outcomes: list[bytes | Exception], sleeps: list[float], *, attempts: int = 3) -> str:
    return fetch.fetch_catalog(
        out, min_rows=3, attempts=attempts, backoff_seconds=5, opener=scripted_opener(outcomes), sleep=sleeps.append
    )


def test_a_clean_fetch_installs_the_catalog_and_its_version(out: Path, catalog: bytes) -> None:
    sleeps: list[float] = []
    assert run_fetch(out, [release(V1), catalog, release(V1)], sleeps) == V1
    assert fetch.validate_library_db(out / "library.db", min_rows=3) == 3
    assert (out / "library.version").read_text() == V1
    assert sleeps == []


@pytest.mark.parametrize(
    ("first_attempt", "why"),
    [
        ([release(None)], "asset deleted mid-clobber"),
        ([release(V1), http_error(404)], "download 404 mid-clobber"),
        ([release(V1), http.client.IncompleteRead(b"partial")], "body cut short"),
        ([release(V1), ConnectionResetError("reset")], "connection reset"),
        ([http_error(403)], "release API rate limit"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_transient_failures_are_retried(out: Path, catalog: bytes, first_attempt: list[Any], why: str) -> None:
    sleeps: list[float] = []
    assert run_fetch(out, [*first_attempt, release(V1), catalog, release(V1)], sleeps) == V1
    assert sleeps == [5]


def test_an_asset_replaced_during_the_download_is_fetched_again(out: Path, catalog: bytes) -> None:
    sleeps: list[float] = []
    version = run_fetch(out, [release(V1), catalog, release(V2), release(V2), catalog, release(V2)], sleeps)
    assert version == V2
    assert (out / "library.version").read_text() == V2


def test_it_gives_up_after_its_attempts_and_installs_nothing(out: Path) -> None:
    with pytest.raises(urllib.error.HTTPError):  # the last attempt's error surfaces
        run_fetch(out, [release(V1), http.client.IncompleteRead(b""), release(V1), http_error(404)], [], attempts=2)
    assert list(out.iterdir()) == []


def test_a_short_catalog_is_refused_without_retrying(out: Path, tmp_path: Path) -> None:
    short = make_library_db(tmp_path / "short.db", rows=2).read_bytes()
    sleeps: list[float] = []
    with pytest.raises(LibraryDbInvalidError, match="row floor"):
        run_fetch(out, [release(V1), short, release(V1)], sleeps)
    assert sleeps == []
    assert list(out.iterdir()) == []


def test_the_release_lookup_is_authenticated_when_a_token_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_example")
    seen: list[Any] = []

    def opener(request: Any, timeout: float = 0) -> FakeResponse:
        seen.append(request)
        return FakeResponse(release(V1))

    fetch.fetch_asset_version(opener)
    assert seen[0].get_header("Authorization") == "Bearer ghs_example"


def test_main_reports_success(out: Path, catalog: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "_default_opener", scripted_opener([release(V1), catalog, release(V1)]))
    assert fetch.main(["--dest-dir", str(out), "--min-rows", "3"]) == 0
    assert (out / "library.version").read_text() == V1


def test_main_reports_failure_without_a_traceback(out: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failures: list[bytes | Exception] = [http.client.IncompleteRead(b"")] * 20
    monkeypatch.setattr(fetch, "_default_opener", scripted_opener([release(V1), *failures]))
    monkeypatch.setattr("catalog_explorer.fetch.time.sleep", lambda _: None)
    assert fetch.main(["--dest-dir", str(out), "--min-rows", "3"]) == 1
    assert list(out.iterdir()) == []


def test_a_local_failure_is_not_retried(tmp_path: Path, catalog: bytes) -> None:
    sleeps: list[float] = []
    with pytest.raises(FileNotFoundError):
        run_fetch(tmp_path / "missing-dir", [release(V1), catalog, release(V1)], sleeps)
    assert sleeps == []
