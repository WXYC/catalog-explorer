"""The real published asset: it fetches whole with its version, and every canned query runs against its schema."""

import re
import sqlite3
from pathlib import Path

import pytest
import yaml

from catalog_explorer import fetch

pytestmark = pytest.mark.external_api


@pytest.fixture(scope="module")
def published(tmp_path_factory: pytest.TempPathFactory) -> Path:
    dest = tmp_path_factory.mktemp("published")
    fetch.fetch_catalog(dest, attempts=3, backoff_seconds=5)
    return dest


def test_published_library_db_passes_the_deploy_time_checks(published: Path) -> None:
    assert (published / "library.version").read_text().endswith("Z")
    assert fetch.validate_library_db(published / "library.db", min_rows=fetch.DEFAULT_MIN_ROWS) > 0


def test_every_canned_query_runs_against_the_published_schema(published: Path) -> None:
    metadata = yaml.safe_load((Path(__file__).parents[2] / "metadata.yaml").read_text())
    conn = sqlite3.connect(f"file:{published / 'library.db'}?mode=ro", uri=True)
    try:
        for query in metadata["databases"]["library"]["queries"].values():
            sql = query["sql"]
            params = {name: "Stereolab" for name in re.findall(r":(\w+)", sql)}
            conn.execute(f"select * from ({sql}) limit 1", params).fetchall()  # raises on a column the schema lacks
    finally:
        conn.close()
