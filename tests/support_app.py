"""Shared setup for tests that build the real app: a tiny catalog on disk and a complete Access config."""

from pathlib import Path

import pytest
from support_cf_access import AUD, SALT, TEAM, StubJWKClient
from tests_fixtures import make_library_db

from catalog_explorer import app as app_module
from catalog_explorer.access import AccessVerifier

ROOT_VARIABLES = ("CATALOG_EXPLORER_ROOT", "LAMBDA_TASK_ROOT")


def install_app_root(root: Path, monkeypatch: pytest.MonkeyPatch, *, via: str, version: str) -> None:
    """Write a 3-row catalog into ``root``, point ``via`` at it, and configure the gate with a stub key set.

    Call ``app_module.gate_settings.cache_clear()`` before building the app and again when the test ends.
    """
    make_library_db(root / "library.db", rows=3)
    (root / "library.version").write_text(f"{version}\n")
    (root / "metadata.yaml").write_text("title: test\n")
    for name in ROOT_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(via, str(root))
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", TEAM)
    monkeypatch.setenv("CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("QUERY_LOG_SALT", SALT.decode())
    monkeypatch.delenv("DEPLOYED_COMMIT", raising=False)
    monkeypatch.setattr(app_module, "_init_logging", lambda: None)
    monkeypatch.setattr(app_module, "make_verifier", lambda config: AccessVerifier(config, jwks_client=StubJWKClient()))
