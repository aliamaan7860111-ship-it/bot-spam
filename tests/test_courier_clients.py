"""Courier API clients by code: Filex and Expo share one platform (2026-12-29)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "execution"))

import courier_clients as cc  # noqa: E402


def test_expo_uses_its_own_env(monkeypatch):
    monkeypatch.setenv("EXPO_USERNAME", "u"); monkeypatch.setenv("EXPO_PASSWORD", "p")
    monkeypatch.setenv("EXPO_ACCOUNT_NUMBER", "A1"); monkeypatch.delenv("EXPO_API_BASE", raising=False)
    cc._clients.clear()
    c = cc.get_client("expo")
    assert c.api_base == "https://Shipperapi.expoexpress.ae"
    assert c.username == "u" and c.account == "A1"


def test_unknown_courier_refused():
    with pytest.raises(ValueError):
        cc.get_client("aramex")


def test_names():
    assert cc.label("expo") == "Expo" and cc.label("filex") == "Filex"


def test_configured_needs_all_three(monkeypatch):
    monkeypatch.setenv("EXPO_USERNAME", "u"); monkeypatch.setenv("EXPO_PASSWORD", "p")
    monkeypatch.delenv("EXPO_ACCOUNT_NUMBER", raising=False)
    assert cc.configured("expo") is False
    monkeypatch.setenv("EXPO_ACCOUNT_NUMBER", "A1")
    assert cc.configured("expo") is True
    assert cc.configured("aramex") is False
