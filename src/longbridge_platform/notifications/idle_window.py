"""Decide whether a window without reports was really idle."""
from __future__ import annotations

import json
from datetime import timedelta


def require_idle_window(env, target, start, end):
    """Absence is not proof of a healthy no-run window. Fail closed for expected runs."""
    raw = env.get("DIGEST_NOTIFICATION_SCHEDULE_JSON")
    if not raw:
        raise ValueError("candidate_source_absent")
    from quant_platform_kit.common.runtime_heartbeat_policy import filter_due_targets
    schedule = json.loads(raw)
    if not isinstance(schedule, dict):
        raise ValueError("candidate_due_source_absent")
    # The target names the market. Without it a closed day looks like a missed run.
    due, evaluated = filter_due_targets(
        [{**target, **schedule}], since=start, now=end - timedelta(microseconds=1),
        publication_grace=timedelta(0), warning_logger=lambda message: None)
    if not evaluated or due:
        raise ValueError("candidate_due_source_absent")
