"""The real published asset: it exists, carries a version, and passes the same checks the build applies."""

from pathlib import Path

import pytest

from catalog_explorer import fetch


@pytest.mark.external_api
def test_published_library_db_passes_the_build_time_checks(tmp_path: Path) -> None:
    version = fetch.fetch_asset_version()
    assert version.endswith("Z")
    dest = tmp_path / "library.db"
    fetch.download_with_retries(fetch.LIBRARY_DB_URL, dest, attempts=3, backoff_seconds=5)
    assert fetch.validate_library_db(dest, min_rows=fetch.DEFAULT_MIN_ROWS) >= fetch.DEFAULT_MIN_ROWS
