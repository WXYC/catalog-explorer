"""The start command is the one place the read-only and query-limit guarantees are configured; pin them."""

from pathlib import Path

from catalog_explorer.command import build_command


def settings(argv: list[str]) -> dict[str, str]:
    pairs = {}
    for i, arg in enumerate(argv):
        if arg == "--setting":
            pairs[argv[i + 1]] = argv[i + 2]
    return pairs


ARGV = build_command(db_path=Path("/app/library.db"), metadata_path=Path("/app/metadata.yaml"), port=8080)


def test_catalog_is_served_immutable_and_only_immutable() -> None:
    assert ARGV[ARGV.index("-i") + 1] == "/app/library.db"
    assert ARGV.count("/app/library.db") == 1


def test_query_limits_are_set() -> None:
    assert settings(ARGV)["sql_time_limit_ms"] == "3000"
    assert settings(ARGV)["max_returned_rows"] == "2000"


def test_listens_on_the_given_port_on_all_interfaces() -> None:
    assert ARGV[ARGV.index("--port") + 1] == "8080"
    assert ARGV[ARGV.index("--host") + 1] == "0.0.0.0"


def test_metadata_file_is_loaded() -> None:
    assert ARGV[ARGV.index("-m") + 1] == "/app/metadata.yaml"
