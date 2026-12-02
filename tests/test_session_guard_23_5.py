"""Offline verification of the US equity session guard around the 23/5 move.

The only clock-based order-entry gate in this runtime is
``longbridge_platform.entrypoints.cloud_run.is_market_open_now``.  It is called
by ``POST /run`` before a rebalance cycle is built, so these tests exercise the
production adapter while freezing its module-level ``datetime``.  They never
touch a broker or the network.

The separate submission-time guarantee is enforced by the QPK
``SessionGuardedExecutionPort`` wired through
``longbridge_platform.application.runtime_broker_adapters``; the refusal and
cancel-after-close tests live in ``tests/test_request_handling.py``,
``tests/test_rebalance_service.py`` and ``tests/test_runtime_broker_adapters.py``.
"""

from __future__ import annotations

from datetime import datetime

import pytest
import pytz

from longbridge_platform.entrypoints import cloud_run

_NY = pytz.timezone("America/New_York")


def _guard_at(monkeypatch, local_iso: str):
    fixed = _NY.localize(datetime.fromisoformat(local_iso))

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed

    monkeypatch.setattr(cloud_run, "datetime", _FrozenDateTime)
    return cloud_run.is_market_open_now(
        calendar_name="NYSE", timezone_name="America/New_York"
    )


@pytest.mark.parametrize(
    ("local_iso", "expected"),
    [
        # First full week after the 2026-12-06 23/5 switch: regular hours only.
        ("2026-12-07T09:29:59", False),
        ("2026-12-07T09:30:00", True),
        ("2026-12-07T12:00:00", True),
        ("2026-12-07T15:59:59", True),
        ("2026-12-07T16:00:00", False),
        ("2026-12-07T16:00:01", False),
        # Overnight / extended / 23/5 night sessions are outside the gate.
        ("2026-12-07T20:30:00", False),
        ("2026-12-08T03:00:00", False),
        ("2026-12-06T20:00:00", False),
        # Weekend, both sides of the switch.
        ("2026-12-05T12:00:00", False),
        ("2026-12-06T12:00:00", False),
        # Holidays near the switch.
        ("2026-11-26T12:00:00", False),
        ("2026-12-25T12:00:00", False),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_regular_and_night_session_boundaries(monkeypatch, local_iso, expected):
    assert _guard_at(monkeypatch, local_iso) == (expected, None)


@pytest.mark.parametrize(
    ("local_iso", "expected"),
    [
        # Day after Thanksgiving 2026 (early close 13:00 ET).
        ("2026-11-27T09:30:00", True),
        ("2026-11-27T12:59:59", True),
        ("2026-11-27T13:00:00", False),
        ("2026-11-27T13:00:01", False),
        ("2026-11-27T16:00:00", False),
        # Christmas Eve 2026 (early close 13:00 ET).
        ("2026-12-24T09:30:00", True),
        ("2026-12-24T12:59:59", True),
        ("2026-12-24T13:00:00", False),
        ("2026-12-24T13:00:01", False),
        ("2026-12-24T16:00:00", False),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_half_day_sessions_close_at_1300_et(monkeypatch, local_iso, expected):
    assert _guard_at(monkeypatch, local_iso) == (expected, None)


@pytest.mark.parametrize(
    ("local_iso", "expected"),
    [
        # Friday before the 2026-11-01 fall-back (EDT, UTC-4).
        ("2026-10-30T09:29:59", False),
        ("2026-10-30T09:30:00", True),
        ("2026-10-30T15:59:59", True),
        ("2026-10-30T16:00:00", False),
        # Monday after the fall-back (EST, UTC-5).
        ("2026-11-02T09:29:59", False),
        ("2026-11-02T09:30:00", True),
        ("2026-11-02T15:59:59", True),
        ("2026-11-02T16:00:00", False),
        # Friday before the 2027-03-14 spring-forward (EST, UTC-5).
        ("2027-03-12T09:29:59", False),
        ("2027-03-12T09:30:00", True),
        ("2027-03-12T15:59:59", True),
        ("2027-03-12T16:00:00", False),
        # Monday after the spring-forward (EDT, UTC-4).
        ("2027-03-15T09:29:59", False),
        ("2027-03-15T09:30:00", True),
        ("2027-03-15T15:59:59", True),
        ("2027-03-15T16:00:00", False),
    ],
    ids=lambda value: value if isinstance(value, str) else str(value),
)
def test_dst_boundaries_on_both_sides_of_2026_11_01_and_2027_03_14(
    monkeypatch, local_iso, expected
):
    assert _guard_at(monkeypatch, local_iso) == (expected, None)


@pytest.mark.parametrize(
    ("local_date", "expected_abbrev", "expected_offset"),
    [
        # Friday before the 2026-11-01 fall-back.
        ("2026-10-30", "EDT", "-0400"),
        # Monday after the fall-back.
        ("2026-11-02", "EST", "-0500"),
        # Friday before the 2027-03-14 spring-forward.
        ("2027-03-12", "EST", "-0500"),
        # Monday after the spring-forward.
        ("2027-03-15", "EDT", "-0400"),
    ],
)
def test_dst_transition_labels_match_the_boundary_dates(
    local_date, expected_abbrev, expected_offset
):
    """Guard against mislabelled DST comments/ids around the 2026-2027 changes."""
    local_noon = _NY.localize(datetime.fromisoformat(f"{local_date}T12:00:00"))
    assert local_noon.strftime("%Z") == expected_abbrev
    assert local_noon.strftime("%z") == expected_offset


def test_calendar_exception_fails_closed(monkeypatch):
    """A calendar adapter/source failure is refused, not treated as open."""
    fixed = _NY.localize(datetime(2026, 12, 7, 12, 0, 0))

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed

    def _raise_calendar_error(_name):
        raise RuntimeError("synthetic calendar failure")

    monkeypatch.setattr(cloud_run, "datetime", _FrozenDateTime)
    monkeypatch.setattr(cloud_run.mcal, "get_calendar", _raise_calendar_error)

    opened, error = cloud_run.is_market_open_now(
        calendar_name="NYSE", timezone_name="America/New_York"
    )
    assert opened is False
    assert isinstance(error, RuntimeError)
    assert str(error) == "synthetic calendar failure"
