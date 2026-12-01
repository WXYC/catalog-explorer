"""Datasette calls the asgi_wrapper hook more than once per boot; setup must still happen once."""

import pytest

from catalog_explorer import plugin


def test_repeated_hook_calls_set_up_logging_and_the_verifier_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"logging": 0, "verifier": 0}
    monkeypatch.setenv("CF_ACCESS_TEAM_DOMAIN", "wxyc.cloudflareaccess.com")
    monkeypatch.setenv("CF_ACCESS_AUD", "aud")
    monkeypatch.setenv("QUERY_LOG_SALT", "salt")
    monkeypatch.setattr(plugin, "_init_logging", lambda: calls.__setitem__("logging", calls["logging"] + 1))

    def fake_verifier(config: object) -> object:
        calls["verifier"] += 1
        return object()

    monkeypatch.setattr(plugin, "make_verifier", fake_verifier)
    plugin.gate_settings.cache_clear()

    plugin.asgi_wrapper(None)
    plugin.asgi_wrapper(None)

    assert calls == {"logging": 1, "verifier": 1}


def test_incomplete_config_is_reported_once_however_often_the_gate_is_built(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("CF_ACCESS_TEAM_DOMAIN", "CF_ACCESS_AUD", "QUERY_LOG_SALT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(plugin, "_init_logging", lambda: None)
    plugin.gate_settings.cache_clear()

    async def app(scope: object, receive: object, send: object) -> None:
        return None

    with caplog.at_level("ERROR"):
        for _ in range(2):
            plugin.asgi_wrapper(None)(app)

    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "Cloudflare Access config is incomplete; refusing every request except GET /healthz"
    ]
