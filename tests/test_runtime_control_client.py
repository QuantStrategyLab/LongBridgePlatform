"""Unit tests for fail-closed Console runtime-control-config client and /run gate."""

from __future__ import annotations

import json
from types import SimpleNamespace
import urllib.error

import pytest

from longbridge_platform.application.runtime_control_client import (
    EXPECTED_SCHEMA,
    apply_runtime_control_gate,
    fetch_runtime_control_config,
)


class _FakeResp:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.status = status
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, response: _FakeResp | Exception) -> None:
        self.response = response
        self.urls: list[str] = []

    def open(self, req: object, timeout: float = 5.0) -> _FakeResp:
        self.urls.append(getattr(req, "full_url", ""))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _base_env(**extra: str) -> dict[str, str]:
    env = {
        "RUNTIME_CONTROL_CONFIG_ENDPOINT": "https://console.example/api/internal/runtime-control-config",
        "RUNTIME_CONTROL_CONFIG_READ_TOKEN": "synthetic_control_token_0001",
    }
    env.update(extra)
    return env


def test_unconfigured_control_plane_is_pass_through() -> None:
    dec = fetch_runtime_control_config(platform="longbridge", account="sg", env={})
    assert dec.configured is False
    assert dec.trading_enabled is True
    assert dec.reason == "control_plane_not_configured"


def test_active_live_enables_trading_including_null_profile() -> None:
    payload = {
        "ok": True,
        "schema_version": EXPECTED_SCHEMA,
        "control": {
            "found": True,
            "observation_role": "active",
            "execution_mode": "live",
            "strategy_profile": None,
            "trading_enabled": True,
            "risk_tier": None,
            "revision": 3,
        },
    }
    opener = _FakeOpener(_FakeResp(payload))
    dec = fetch_runtime_control_config(platform="longbridge", account="hk", env=_base_env(), opener=opener)
    assert dec.ok is True
    assert dec.trading_enabled is True
    assert dec.reason == "control_plane_active"
    assert "platform=longbridge&account=hk" in opener.urls[0]


@pytest.mark.parametrize(
    ("role", "mode", "profile", "raw_enabled"),
    [
        ("paused", "paused", "soxl_soxx_trend_income", False),
        ("snapshot_only", "snapshot_only", "snapshot_only", False),
        ("active", "paper", "soxl_soxx_trend_income", True),
        ("active", "live", "snapshot_only", True),
    ],
)
def test_non_live_or_snapshot_states_disable_trading(
    role: str, mode: str, profile: str, raw_enabled: bool
) -> None:
    payload = {
        "ok": True,
        "schema_version": EXPECTED_SCHEMA,
        "control": {
            "found": True,
            "observation_role": role,
            "execution_mode": mode,
            "strategy_profile": profile,
            "trading_enabled": raw_enabled,
            "risk_tier": None,
            "revision": 1,
        },
    }
    dec = fetch_runtime_control_config(
        platform="longbridge",
        account="sg",
        env=_base_env(),
        opener=_FakeOpener(_FakeResp(payload)),
    )
    assert dec.configured is True
    assert dec.trading_enabled is False


def test_fail_closed_on_network_http_and_schema_errors() -> None:
    for bad in (
        urllib.error.HTTPError("https://console.example", 503, "down", None, None),
        TimeoutError("boom"),
        _FakeResp(b"not-json"),
        _FakeResp({"ok": True, "schema_version": "wrong", "control": {}}),
        _FakeResp({"ok": True, "schema_version": EXPECTED_SCHEMA, "control": {"found": "yes"}}),
    ):
        dec = fetch_runtime_control_config(
            platform="longbridge",
            account="sg",
            env=_base_env(),
            opener=_FakeOpener(bad),
        )
        assert dec.configured is True
        assert dec.ok is False
        assert dec.trading_enabled is False


def test_apply_gate_and_run_strategy_short_circuit_when_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime
    import os

    from longbridge_platform import http_routes

    clamped, dec = apply_runtime_control_gate(
        False,
        platform="longbridge",
        account="sg",
        env=_base_env(),
        fetcher=lambda **_k: fetch_runtime_control_config(
            platform="longbridge",
            account="sg",
            env=_base_env(),
            opener=_FakeOpener(
                _FakeResp(
                    {
                        "ok": True,
                        "schema_version": EXPECTED_SCHEMA,
                        "control": {
                            "found": True,
                            "observation_role": "paused",
                            "execution_mode": "paused",
                            "strategy_profile": "soxl_soxx_trend_income",
                            "trading_enabled": False,
                            "risk_tier": None,
                            "revision": 1,
                        },
                    }
                )
            ),
        ),
    )
    assert clamped is True
    assert dec is not None and dec.trading_enabled is False

    # Verify http_routes.run_strategy skips build_composer when Console control plane is paused
    composer_called = False

    def _boom_composer(**_k):
        nonlocal composer_called
        composer_called = True
        raise AssertionError("build_composer must not be called when paused")

    fake_main = SimpleNamespace(
        _v7_application_candidate_bound=lambda: False,
        RUNTIME_SETTINGS=SimpleNamespace(runtime_target_enabled=True, account_region="SG"),
        os=SimpleNamespace(environ={**os.environ, **_base_env()}),
        datetime=datetime,
        build_composer=_boom_composer,
    )
    monkeypatch.setattr(http_routes, "main", fake_main)
    monkeypatch.setattr(
        "longbridge_platform.application.runtime_control_client.fetch_runtime_control_config",
        lambda **_k: dec,
    )
    assert http_routes.run_strategy() is True
    assert composer_called is False
