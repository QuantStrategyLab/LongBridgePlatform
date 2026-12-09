"""Thin re-export of the QuantPlatformKit digest-candidate archive publisher."""

from __future__ import annotations

from quant_platform_kit.notifications.digest_archive import (
    _SAFE,
    _read,
    emit,
    main,
)

__all__ = [
    "_SAFE",
    "_read",
    "emit",
    "main",
]
