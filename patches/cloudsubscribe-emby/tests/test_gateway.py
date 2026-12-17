"""Startup guards for the DDSRem gateway. Request paths live in tests/test_hardened_emby302_adapter.py."""
from types import SimpleNamespace

import pytest
from isolated_package import load_module

gateway = load_module("core.api.emby_gateway")


def test_default_no_listener(monkeypatch):
    monkeypatch.delenv("CS_EMBY_GATEWAY", raising=False)
    assert gateway.start_for(None) is None


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("CS_EMBY_GATEWAY", "1")
    monkeypatch.setattr(gateway, "scoped_enabled", lambda: True)
    monkeypatch.setattr(gateway, "hardened_downloads", lambda: True)
    return SimpleNamespace(_applied_config={"strm_proxy_enabled": True},
                           _strm_proxy_server=SimpleNamespace(running=True, port=9527))


@pytest.mark.parametrize("guard", ["scoped_enabled", "hardened_downloads"])
def test_requires_both_policies(enabled, guard, monkeypatch):
    monkeypatch.setattr(gateway, guard, lambda: False)
    with pytest.raises(RuntimeError, match="requires signed STRM"):
        gateway.start_for(enabled)


@pytest.mark.parametrize("listener", [None, SimpleNamespace(running=False)])
def test_listener_must_be_live(enabled, listener):
    enabled._strm_proxy_server = listener
    with pytest.raises(RuntimeError, match="STRM listener"):
        gateway.start_for(enabled)


@pytest.mark.parametrize("port", [0, 3000, 8096, 9527, 65536])
def test_reject_conflicting_or_invalid_port(enabled, monkeypatch, port):
    monkeypatch.setenv("CS_EMBY_GATEWAY_PORT", str(port))
    with pytest.raises(ValueError, match="invalid proxy port"):
        gateway.start_for(enabled)
