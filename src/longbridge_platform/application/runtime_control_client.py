"""Thin broker adapter delegating Console runtime-control checks to QuantPlatformKit."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from quant_platform_kit.common.runtime_control_client import (
    CONTROL_ACCOUNT_ENV,
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    DEFAULT_TIMEOUT_SECONDS,
    EXPECTED_SCHEMA,
    RuntimeControlDecision,
    USER_AGENT,
    _NoRedirect,
    _fail_closed,
    _valid_endpoint,
    apply_runtime_control_gate as _qpk_apply_runtime_control_gate,
    fetch_runtime_control_config as _qpk_fetch_runtime_control_config,
    is_control_plane_paused_report,
    is_explicit_control_plane_pause,
)


def fetch_runtime_control_config(
    *,
    platform: str,
    account: str,
    env: Mapping[str, str] | None = None,
    opener: Any = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    allow_null_strategy_profile: bool = True,
) -> RuntimeControlDecision:
    """Query Console runtime-control config allowing null strategy_profile for LongBridge."""
    return _qpk_fetch_runtime_control_config(
        platform=platform,
        account=account,
        env=env,
        opener=opener,
        timeout_seconds=timeout_seconds,
        allow_null_strategy_profile=allow_null_strategy_profile,
    )


def apply_runtime_control_gate(
    dry_run_only: bool,
    *,
    platform: str,
    account: str,
    env: Mapping[str, str] | None = None,
    fetcher: Any = None,
) -> tuple[bool, RuntimeControlDecision | None]:
    """Clamp live cycles when Console control plane disables trading."""
    clamped, decision = _qpk_apply_runtime_control_gate(
        dry_run_only,
        platform=platform,
        account=account,
        env=env,
        fetcher=fetch_runtime_control_config if fetcher is None else fetcher,
    )
    return bool(clamped), decision


__all__ = [
    "CONTROL_ACCOUNT_ENV",
    "CONTROL_ENDPOINT_ENV",
    "CONTROL_TOKEN_ENV",
    "DEFAULT_TIMEOUT_SECONDS",
    "EXPECTED_SCHEMA",
    "RuntimeControlDecision",
    "USER_AGENT",
    "_NoRedirect",
    "_fail_closed",
    "_valid_endpoint",
    "apply_runtime_control_gate",
    "fetch_runtime_control_config",
    "is_control_plane_paused_report",
    "is_explicit_control_plane_pause",
]
