"""Thin re-export of the QuantPlatformKit routine-to-digest routing rules."""

from __future__ import annotations

from quant_platform_kit.notifications.digest_routing import (
    daily_digest_enabled,
    defer_routine_cycle_to_digest,
    immediate_plugin_signals,
    routine_notification,
)

__all__ = [
    "daily_digest_enabled",
    "defer_routine_cycle_to_digest",
    "immediate_plugin_signals",
    "routine_notification",
]
