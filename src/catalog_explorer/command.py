"""The Datasette start command, built in one place so tests pin the guarantees the running service depends on.

``-i`` serves the catalog immutable (read-only, and Datasette skips change detection). The settings cap how much one
query can cost: Datasette 0.65 takes them as ``--setting`` flags, since it has no ``datasette.yaml``. The Cloudflare
Access gate is not configured here; it is the ``catalog_explorer.plugin`` entry point, which Datasette loads from the
installed package.
"""

from __future__ import annotations

import os
from pathlib import Path

SETTINGS = {
    "sql_time_limit_ms": "3000",
    "max_returned_rows": "2000",
    "default_page_size": "100",
    "allow_facet": "on",
    "allow_download": "on",
}


def build_command(*, db_path: Path, metadata_path: Path, port: int) -> list[str]:
    """Return the ``datasette serve`` argv for serving ``db_path`` read-only on ``port``."""
    argv = ["datasette", "serve", "-i", str(db_path), "-m", str(metadata_path)]
    argv += ["--host", "0.0.0.0", "--port", str(port)]
    for name, value in SETTINGS.items():
        argv += ["--setting", name, value]
    return argv


def main() -> None:
    """Replace this process with Datasette, configured from ``APP_DIR`` (default ``/app``) and ``PORT``."""
    app_dir = Path(os.environ.get("APP_DIR", "/app"))
    argv = build_command(
        db_path=app_dir / "library.db",
        metadata_path=app_dir / "metadata.yaml",
        port=int(os.environ.get("PORT", "8080")),
    )
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    main()
