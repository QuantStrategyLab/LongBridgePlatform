"""Offline caller regressions; all target identities are synthetic."""
from __future__ import annotations
import json
import pytest
from scripts import build_cloud_run_env_sync_plan as planner


def _plan(service, runtime_service=None):
    return planner.build_sync_plan({
        "PLATFORM_CONFIG_JSON": "{}",
        "CLOUD_RUN_SERVICE_TARGETS_JSON": json.dumps({
            "defaults": {"GLOBAL_TELEGRAM_CHAT_ID": "fake-chat", "NOTIFY_LANG": "en"},
            "targets": [{"service": service, "account_prefix": "PAPER", "runtime_target": {
                "platform_id": "longbridge", "strategy_profile": "tqqq_growth_income",
                "deployment_selector": "PAPER", "account_scope": "PAPER",
                "account_selector": ["PAPER"], "execution_mode": "paper", "dry_run_only": True,
                "service_name": service if runtime_service is None else runtime_service,
            }}],
        }),
    })["targets"][0]


@pytest.mark.parametrize("service", ["invalid/name", " x", "UPPER", "x" * 50, 0, False])
def test_plan_rejects_exact_invalid_service_without_echo(service):
    with pytest.raises(ValueError) as error:
        _plan(service)
    assert str(service) not in str(error.value)


@pytest.mark.parametrize("runtime_service", [" fake-service ", 0, False])
def test_plan_rejects_runtime_service_whitespace_instead_of_renaming(runtime_service):
    with pytest.raises(ValueError):
        _plan("fake-service", runtime_service)


@pytest.mark.parametrize("length", [20, 34, 45, 46, 48])
def test_plan_reports_budget_without_granting_tag_or_traffic_authority(length):
    target = _plan("s" * length)
    preflight = target["tag_preflight"]
    assert preflight["headroom"] == 46 - length
    assert preflight["tag_status"] == ("AVAILABLE" if length < 46 else "TAG_IMPOSSIBLE")
    assert preflight["traffic_authority"] is False
    assert target["service_name"] == "s" * length


def test_plan_service_identity_mismatch_does_not_echo_names():
    with pytest.raises(ValueError) as error:
        _plan("fake-sensitive-service", "fake-other-service")
    assert "fake-sensitive-service" not in str(error.value)
    assert "fake-other-service" not in str(error.value)


@pytest.mark.parametrize("service", [0, False])
def test_plan_invalid_configured_service_cannot_fall_back_to_runtime(service):
    with pytest.raises(ValueError):
        _plan(service, "fake-service")
