"""A slot on a closed market day is idle, on an open day it is a missed run."""
import datetime as dt
import json

import pytest

from longbridge_platform.notifications import unified
import test_notification_consolidation as consolidation


@pytest.mark.parametrize("calendar, zone, clock, now, idle", [
    # NYSE: Christmas Day, Saturday and Sunday are idle, Monday is a missed run.
    ("NYSE", "America/New_York", "45 15 25-29 * *", dt.datetime(2026, 12, 26, 1, 35), True),
    ("NYSE", "America/New_York", "45 15 25-29 * *", dt.datetime(2026, 12, 27, 1, 35), True),
    ("NYSE", "America/New_York", "45 15 25-29 * *", dt.datetime(2026, 12, 28, 1, 35), True),
    ("NYSE", "America/New_York", "45 15 25-29 * *", dt.datetime(2026, 12, 29, 1, 35), False),
])
def test_closed_market_day_is_idle_and_open_day_still_fails(calendar, zone, clock, now, idle):
    env = consolidation.binding_env("sg", "SG", False)
    env["EXECUTION_REPORT_GCS_URI"] = "gs://example-bucket/archive"
    target = {**json.loads(env["RUNTIME_TARGET_JSON"]), "market": "US", "market_calendar": calendar, "market_timezone": zone}
    env["RUNTIME_TARGET_JSON"] = json.dumps(target)
    env["DIGEST_NOTIFICATION_SCHEDULE_JSON"] = json.dumps({"scheduler": {"main_time": clock, "timezone": zone}})
    store = consolidation.MemoryStore()
    now = now.replace(tzinfo=dt.timezone.utc)
    if not idle:
        with pytest.raises(ValueError, match="candidate_due_source_absent"):
            unified.emit_archived(env, now=now, read=lambda args: [], store=store)
        assert not store.backing
        return
    unified.emit_archived(env, now=now, read=lambda args: [], store=store)
    row = next(iter(store.backing.values()))[1]["runs"][0]
    assert row["actually_ran"] is False and row["scheduled_idle"] is True


@pytest.mark.parametrize("schedule", ["[]", "null", '"text"'])
def test_malformed_schedule_is_never_an_idle_day(schedule):
    env = consolidation.binding_env("sg", "SG", False)
    env["EXECUTION_REPORT_GCS_URI"] = "gs://example-bucket/archive"
    env["DIGEST_NOTIFICATION_SCHEDULE_JSON"] = schedule
    store = consolidation.MemoryStore()
    with pytest.raises(ValueError, match="candidate_due_source_absent"):
        unified.emit_archived(env, now=dt.datetime(2026, 12, 27, 1, 35, tzinfo=dt.timezone.utc),
                              read=lambda args: [], store=store)
    assert not store.backing
