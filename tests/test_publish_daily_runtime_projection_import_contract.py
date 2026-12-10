"""Import and direct-execution contract for the daily runtime projection CLI."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_projection_cli_imports_as_package_and_runs_directly() -> None:
    module = importlib.import_module("scripts.publish_daily_runtime_projection")

    assert module._helpers.__name__ == "scripts._daily_runtime_projection_helpers"
    assert module._prefix is module._helpers._prefix
    assert module._Rejected is module._helpers._Rejected

    env = dict(os.environ)
    env.pop("RUNTIME_DAILY_PROJECTION_ENABLED", None)
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "publish_daily_runtime_projection.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout.strip() == "daily runtime projection disabled"
