"""The real published asset: it exists, carries a version, passes the build-time checks, and runs every canned query."""

import re
import sqlite3
from pathlib import Path

import pytest
import yaml

from catalog_explorer import fetch


@pytest.mark.external_api
def test_published_library_db_passes_the_build_time_checks(tmp_path: Path) -> None:
    version = fetch.fetch_asset_version()
    assert version.endswith("Z")
    dest = tmp_path / "library.db"
    fetch.download_with_retries(fetch.LIBRARY_DB_URL, dest, attempts=3, backoff_seconds=5)
    assert fetch.validate_library_db(dest, min_rows=fetch.DEFAULT_MIN_ROWS) >= fetch.DEFAULT_MIN_ROWS


@pytest.mark.external_api
def test_every_canned_query_runs_against_the_published_schema(tmp_path: Path) -> None:
    dest = tmp_path / "library.db"
    fetch.download_with_retries(fetch.LIBRARY_DB_URL, dest, attempts=3, backoff_seconds=5)
    metadata = yaml.safe_load((Path(__file__).parents[2] / "metadata.yaml").read_text())
    queries = metadata["databases"]["library"]["queries"]
    conn = sqlite3.connect(f"file:{dest}?mode=ro", uri=True)
    for name, query in queries.items():
        sql = query["sql"]
        params = {name: "Stereolab" for name in re.findall(r":(\w+)", sql)}
        conn.execute(f"select * from ({sql}) limit 1", params).fetchall()  # raises on a column the schema lacks
    conn.close()
