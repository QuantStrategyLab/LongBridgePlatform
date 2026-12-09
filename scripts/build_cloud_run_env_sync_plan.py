from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
QPK_SRC = ROOT.parent / "QuantPlatformKit" / "src"
UES_SRC = ROOT.parent / "UsEquityStrategies" / "src"
HES_SRC = ROOT.parent / "HkEquityStrategies" / "src"


def _has_catalog_marker(candidate: Path, package_name: str, marker: str) -> bool:
    from quant_platform_kit.common.cloud_run_env_sync import has_catalog_marker

    return has_catalog_marker(candidate, package_name, marker)


def _should_add_local_src(candidate: Path) -> bool:
    if candidate == QPK_SRC:
        return (candidate / "quant_platform_kit" / "common" / "runtime_target.py").exists()
    if candidate == UES_SRC:
        return _has_catalog_marker(
            candidate,
            "us_equity_strategies",
            "russell_top50_leader_rotation",
        )
    if candidate == HES_SRC:
        return _has_catalog_marker(
            candidate,
            "hk_equity_strategies",
            "hk_global_etf_tactical_rotation",
        )
    return True


for candidate in (ROOT, ROOT / "src", QPK_SRC, UES_SRC, HES_SRC):
    if not _should_add_local_src(candidate):
        continue
    candidate_str = str(candidate)
    if candidate_str not in sys.path:
        sys.path.insert(0, candidate_str)

from longbridge_platform.application.runtime_composer import build_durable_physical_account_id  # noqa: E402
from quant_platform_kit.common.cloud_run_env_sync import (  # noqa: E402
    PLATFORM_CONFIG_ENV,
    TARGETS_JSON_ENV,
    coerce_env_value as _shared_coerce_env_value,
    coerce_mapping as _shared_coerce_mapping,
    derive_strategy_env_defaults as _shared_derive_strategy_env_defaults,
    first_non_empty as _shared_first_non_empty,
    load_platform_config as _shared_load_platform_config,
    load_target_entries as _shared_load_target_entries,
    resolve_runtime_target as _shared_resolve_runtime_target,
    runtime_target_enabled as _shared_runtime_target_enabled,
    target_env_value as _shared_target_env_value,
    target_field as _shared_target_field,
)
from scripts.vendor.cloud_run_tags import CONTRACT_VERSION, headroom  # noqa: E402


from longbridge_platform.strategy_registry import (  # noqa: E402
    LONGBRIDGE_PLATFORM,
    describe_platform_runtime_requirements,
    get_platform_profile_status_matrix,
    resolve_strategy_definition,
)


SHARED_TARGET_FALLBACK_ENV = frozenset(
    {
        "GLOBAL_TELEGRAM_CHAT_ID",
        "NOTIFY_LANG",
        "EXECUTION_REPORT_GCS_URI",
        "LIFECYCLE_PERFORMANCE_BUCKET",
        "GOOGLE_CLOUD_PROJECT",
        "LONGBRIDGE_MARKET",
        "LONGBRIDGE_MARKET_CALENDAR",
        "LONGBRIDGE_MARKET_TIMEZONE",
        "LONGBRIDGE_SYMBOL_SUFFIX",
        "LONGBRIDGE_TRADING_CURRENCY",
        # This value is scoped by the GitHub deployment Environment.  Do not
        # silently remove a configured plugin mount merely because a
        # per-service target omits a duplicate copy of it.
        "LONGBRIDGE_STRATEGY_PLUGIN_MOUNTS_JSON",
        # Account-owner fence id is environment-scoped (hk/paper/sg). Allow the
        # GitHub Environment variable to apply even in per-service target mode,
        # otherwise Deploy sync treats it as unset and deletes the Cloud Run env.
        "LONGBRIDGE_PHYSICAL_ACCOUNT_ID",
    }
)
REQUIRED_ENV = (
    "GLOBAL_TELEGRAM_CHAT_ID",
    "NOTIFY_LANG",
    "ACCOUNT_PREFIX",
)

# Platform-generic vars: always sourced from GitHub variables / target config.
PLATFORM_GENERIC_ENV = (
    "LONGBRIDGE_DRY_RUN_ONLY",
    "LONGBRIDGE_PHYSICAL_ACCOUNT_ID",
    "LONGBRIDGE_MARKET",
    "LONGBRIDGE_MARKET_CALENDAR",
    "LONGBRIDGE_MARKET_TIMEZONE",
    "LONGBRIDGE_SYMBOL_SUFFIX",
    "LONGBRIDGE_TRADING_CURRENCY",
    "LONGBRIDGE_FEATURE_SNAPSHOT_PATH",
    "LONGBRIDGE_FEATURE_SNAPSHOT_MANIFEST_PATH",
    "LONGBRIDGE_FEATURE_SNAPSHOT_FALLBACK_MODE",
    "LONGBRIDGE_FEATURE_SNAPSHOT_FALLBACK_CACHE_DIR",
    "LONGBRIDGE_FEATURE_SNAPSHOT_MAX_STALE_DAYS",
    "LONGBRIDGE_STRATEGY_CONFIG_PATH",
    "LONGBRIDGE_STRATEGY_PLUGIN_MOUNTS_JSON",
    "LONGBRIDGE_MIN_RESERVED_CASH_USD",
    "LONGBRIDGE_RESERVED_CASH_RATIO",
    "LONGBRIDGE_CASH_ONLY_EXECUTION",
    "LONGBRIDGE_SAFE_HAVEN_CASH_SUBSTITUTE_THRESHOLD_USD",
    "LONGBRIDGE_MARKET_SIGNAL_HANDOFF_INDEX_URI",
    "LONGBRIDGE_MARKET_SIGNAL_HANDOFF_MANIFEST_URI",
    "LONGBRIDGE_MARKET_SIGNAL_CONSUMPTION_AUDIT_URI",
    "LONGBRIDGE_MARKET_SIGNAL_CACHE_DIR",
    "LONGBRIDGE_MARKET_SIGNAL_REQUIRED",
    "LONGBRIDGE_MARKET_SIGNAL_FALLBACK_MODE",
    "LONGBRIDGE_MARKET_SIGNAL_MAX_STALE_DAYS",
    "CASH_ONLY_EXECUTION",
    "RUNTIME_TARGET_ENABLED",
    "EXECUTION_REPORT_GCS_URI",
    "LIFECYCLE_PERFORMANCE_BUCKET",
    "GOOGLE_CLOUD_PROJECT",
    "LONGBRIDGE_DURABLE_EXECUTION_COMMAND_PAPER_ENABLED",
    "LONGBRIDGE_DURABLE_EXECUTION_COMMAND_PAPER_CONSUMER_ENABLED",
    "LONGBRIDGE_EXECUTION_COMMAND_CLOUD_URI",
)

# Paper-only durable-command switches. Live / formal targets must never sync
# these (including from shared GitHub vars); keep them only for explicit paper
# dry-run targets. LIVE_ENABLED is intentionally not in this set.
PAPER_ONLY_DURABLE_COMMAND_ENV = frozenset(
    {
        "LONGBRIDGE_DURABLE_EXECUTION_COMMAND_PAPER_ENABLED",
        "LONGBRIDGE_DURABLE_EXECUTION_COMMAND_PAPER_CONSUMER_ENABLED",
    }
)

# Strategy-derived vars: auto-populated from platform-config.json defaults.
# Each entry maps a platform-config.json path to (env_var_name, default_factory).
# The factory receives the strategy's config dict and returns a string value.
def _derive_strategy_env_defaults(strategy_config: dict) -> dict[str, str]:
    """Derive env var defaults from a strategy's platform-config.json entry."""
    return _shared_derive_strategy_env_defaults(strategy_config)


# All vars that can appear as env values (union of platform-generic + strategy-derived).
OPTIONAL_TARGET_ENV = PLATFORM_GENERIC_ENV + (
    "INCOME_LAYER_ENABLED",
    "INCOME_LAYER_START_USD",
    "INCOME_LAYER_MAX_RATIO",
    "INCOME_THRESHOLD_USD",
    "QQQI_INCOME_RATIO",
    "SPYI_INCOME_RATIO",
    "OPTION_OVERLAY_ENABLED",
    "OPTION_GROWTH_OVERLAY_ENABLED",
    "OPTION_INCOME_OVERLAY_ENABLED",
    "OPTION_INCOME_OVERLAY_RECIPE",
    "OPTION_INCOME_OVERLAY_START_USD",
    "OPTION_INCOME_OVERLAY_NAV_RISK_RATIO",
    "OPTION_GROWTH_OVERLAY_RECIPE",
    "OPTION_GROWTH_OVERLAY_START_USD",
    "OPTION_GROWTH_OVERLAY_NAV_BUDGET_RATIO",
    "DCA_MODE",
    "DCA_BASE_INVESTMENT_USD",
    "IBIT_ZSCORE_EXIT_ENABLED",
    "IBIT_ZSCORE_EXIT_MODE",
    "IBIT_ZSCORE_EXIT_PARKING_SYMBOL",
    "IBIT_ZSCORE_EXIT_RISK_REDUCED_EXPOSURE",
    "IBIT_ZSCORE_EXIT_RISK_OFF_EXPOSURE",
    "IBIT_ZSCORE_EXIT_ALLOW_OUTSIDE_EXECUTION_WINDOW",
)

SCHEDULER_TIME_DEFAULTS = {
    "main_time": "45 15",
    "probe_time": "35 9,15",
    "precheck_time": "45 9",
}
SCHEDULER_TIME_ENV = {
    "main_time": "CLOUD_SCHEDULER_MAIN_TIME",
    "probe_time": "CLOUD_SCHEDULER_PROBE_TIME",
    "precheck_time": "CLOUD_SCHEDULER_PRECHECK_TIME",
}


def _load_platform_config(env: Mapping[str, str]) -> dict:
    """Load platform-config.json from env, the bundle, or QuantRuntimeSettings."""
    return _shared_load_platform_config(
        env,
        bundled_path=ROOT / "platform-config.json",
        gh_repo="QuantStrategyLab/QuantRuntimeSettings",
    )


def build_sync_plan(env: Mapping[str, str] = os.environ) -> dict[str, object]:
    platform_config = _load_platform_config(env)
    target_entries, defaults, per_service_mode = _load_target_entries(env)
    status_rows = {
        str(row["canonical_profile"]): {
            **row,
            **describe_platform_runtime_requirements(
                str(row["canonical_profile"]),
                platform_id=LONGBRIDGE_PLATFORM,
            ),
        }
        for row in get_platform_profile_status_matrix()
    }
    planned_targets = [
        _build_target_plan(
            target=target,
            defaults=defaults,
            env=env,
            status_rows=status_rows,
            per_service_mode=per_service_mode,
            platform_config=platform_config,
        )
        for target in target_entries
    ]
    if not planned_targets:
        raise ValueError(
            f"{TARGETS_JSON_ENV}, CLOUD_RUN_SERVICES, or CLOUD_RUN_SERVICE is required"
        )
    return {
        "mode": "per_service" if per_service_mode else "legacy",
        "targets": planned_targets,
    }


def _load_target_entries(
    env: Mapping[str, str],
) -> tuple[list[dict[str, object]], Mapping[str, object], bool]:
    return _shared_load_target_entries(
        env,
        targets_json_env=TARGETS_JSON_ENV,
    )


def _build_target_plan(
    *,
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    status_rows: Mapping[str, Mapping[str, object]],
    per_service_mode: bool,
    platform_config: dict,
) -> dict[str, object]:
    service_name = _first_non_empty(
        _shared_target_field(target, "service", "service_name", "cloud_run_service"),
        _shared_target_field(defaults, "service", "service_name", "cloud_run_service"),
    )
    runtime_target = _resolve_runtime_target(target, defaults, env, per_service_mode)
    if service_name is None:
        service_name = runtime_target.get("service_name")
    if not service_name:
        raise ValueError("Each Cloud Run sync target requires service/service_name")

    # Validate original values; never shorten, trim or otherwise rename a target.
    if not isinstance(service_name, str) or not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,47}[a-z0-9])?", service_name):
        raise ValueError("Cloud Run exact service name is invalid")
    runtime_target_service = runtime_target.get("service_name")
    if runtime_target_service is not None and (
        not isinstance(runtime_target_service, str)
        or not re.fullmatch(r"[a-z](?:[a-z0-9-]{0,47}[a-z0-9])?", runtime_target_service)
    ):
        raise ValueError("Cloud Run exact runtime service name is invalid")
    if runtime_target_service is not None and runtime_target_service != service_name:
        raise ValueError("Cloud Run exact service identity does not match")
    runtime_target["service_name"] = service_name

    raw_profile = str(runtime_target.get("strategy_profile") or "").strip()
    if not raw_profile:
        raise ValueError(f"Target {service_name} runtime_target.strategy_profile is required")
    definition = resolve_strategy_definition(raw_profile, platform_id=LONGBRIDGE_PLATFORM)
    canonical_profile = definition.profile
    runtime_target["strategy_profile"] = canonical_profile

    status = status_rows.get(canonical_profile)
    if status is None:
        supported = ", ".join(sorted(status_rows))
        raise ValueError(
            f"Unsupported STRATEGY_PROFILE={raw_profile!r} for {service_name}; supported: {supported}"
        )
    if not status.get("eligible") or not status.get("enabled"):
        raise ValueError(
            f"STRATEGY_PROFILE={raw_profile!r} is not eligible/enabled for {service_name}: {status}"
        )

    # Resolve strategy defaults from platform-config.json
    strategies_cfg = platform_config.get("strategies", {}) if platform_config else {}
    strategy_config = strategies_cfg.get(canonical_profile, {})
    strategy_defaults = _derive_strategy_env_defaults(strategy_config)

    # Overrides from RUNTIME_TARGET_JSON take precedence over strategy defaults
    overrides = runtime_target.get("overrides") if isinstance(runtime_target, Mapping) else None
    if isinstance(overrides, Mapping):
        for key, value in overrides.items():
            strategy_defaults[str(key).upper()] = _coerce_env_value(value) or ""

    env_values: dict[str, str] = {}
    missing: list[str] = []
    for name in REQUIRED_ENV:
        value = _target_env_value(
            target, defaults, env, name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=name in SHARED_TARGET_FALLBACK_ENV,
        )
        if value is None and name == "ACCOUNT_PREFIX":
            value = _coerce_env_value(
                _first_non_empty(
                    runtime_target.get("account_scope"),
                    runtime_target.get("deployment_selector"),
                )
            )
        if value is None:
            missing.append(f"{service_name}:{name}")
        else:
            env_values[name] = value

    env_values["STRATEGY_PROFILE"] = canonical_profile
    env_values["RUNTIME_TARGET_JSON"] = json.dumps(
        runtime_target, separators=(",", ":"), sort_keys=True,
    )

    remove_env_vars: list[str] = []
    allow_paper_only_flags = _is_explicit_paper_dry_run_target(runtime_target, env_values)
    for name in OPTIONAL_TARGET_ENV:
        # 1. Explicit GitHub variable
        value = _target_env_value(
            target, defaults, env, name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=name in SHARED_TARGET_FALLBACK_ENV,
        )
        if name == "RUNTIME_TARGET_ENABLED" and service_name == str(
            env.get("CLOUD_RUN_SERVICE") or ""
        ).strip():
            value = _coerce_env_value(env.get(name)) or value
        # 2. runtime_target-derived
        if value is None and name == "LONGBRIDGE_DRY_RUN_ONLY":
            dry_run_value = runtime_target.get("dry_run_only")
            if dry_run_value is not None:
                value = _coerce_env_value(dry_run_value)
        # 3. Strategy default from platform-config.json
        if value is None:
            value = strategy_defaults.get(name)
        # 4. Override from RUNTIME_TARGET_JSON.overrides
        if value is None and isinstance(overrides, Mapping):
            override_value = overrides.get(name) or overrides.get(name.lower())
            if override_value is not None:
                value = _coerce_env_value(override_value)

        if name == "RUNTIME_TARGET_ENABLED" and value is None:
            value = "true"

        if name == "LONGBRIDGE_PHYSICAL_ACCOUNT_ID" and value is None:
            # Match runtime fallback: lb:<LONGPORT_SECRET_NAME> is the durable
            # credential-binding identity when no explicit account id is set.
            secret_name = _first_non_empty(
                env_values.get("LONGPORT_SECRET_NAME"),
                _target_env_value(
                    target,
                    defaults,
                    env,
                    "LONGPORT_SECRET_NAME",
                    per_service_mode=per_service_mode,
                    allow_shared_fallback=True,
                ),
                env.get("LONGPORT_SECRET_NAME"),
            )
            if secret_name:
                value = build_durable_physical_account_id(secret_name)

        if name in PAPER_ONLY_DURABLE_COMMAND_ENV and not allow_paper_only_flags:
            # Live / formal targets: never deploy paper-only switches, and
            # explicitly remove any leftover Cloud Run values.
            remove_env_vars.append(name)
            continue

        if value is None:
            # Do not delete LONGBRIDGE_PHYSICAL_ACCOUNT_ID from Cloud Run when
            # unset in the plan — wiping it re-opens the account-owner fence.
            if name != "LONGBRIDGE_PHYSICAL_ACCOUNT_ID":
                remove_env_vars.append(name)
        else:
            env_values[name] = value

    if _runtime_target_enabled(env_values):
        _validate_profile_inputs(
            service_name=service_name,
            env_values=env_values,
            status=status,
            missing=missing,
        )
    if missing:
        raise ValueError(
            "Cloud Run env sync target values are missing:\n"
            + "\n".join(f"  - {item}" for item in missing)
        )

    return {
        "service_name": service_name,
        "tag_preflight": {
            "contract_version": CONTRACT_VERSION,
            "headroom": headroom(service_name),
            "tag_status": "AVAILABLE" if headroom(service_name) > 0 else "TAG_IMPOSSIBLE",
            "traffic_authority": False,
        },
        "strategy_profile": canonical_profile,
        "env": env_values,
        "scheduler": _build_scheduler_plan(
            runtime_target=runtime_target,
            target=target,
            defaults=defaults,
            env=env,
            env_values=env_values,
            per_service_mode=per_service_mode,
        ),
        "remove_env_vars": sorted(set(remove_env_vars) - set(env_values)),
    }


def _build_scheduler_plan(
    *,
    runtime_target: Mapping[str, object],
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    env_values: Mapping[str, str],
    per_service_mode: bool,
) -> dict[str, str]:
    runtime_scheduler = runtime_target.get("scheduler") if isinstance(runtime_target, Mapping) else {}
    if not isinstance(runtime_scheduler, Mapping):
        runtime_scheduler = {}
    market = str(env_values.get("LONGBRIDGE_MARKET") or "").strip().upper()
    timezone = str(
        runtime_scheduler.get("timezone") or env_values.get("LONGBRIDGE_MARKET_TIMEZONE") or ""
    ).strip()
    if not timezone:
        timezone = "Asia/Hong_Kong" if market == "HK" else "America/New_York"

    scheduler = {"timezone": timezone}
    for key, env_name in SCHEDULER_TIME_ENV.items():
        configured_value = _target_env_value(
            target, defaults, env, env_name,
            per_service_mode=per_service_mode,
            allow_shared_fallback=True,
        )
        scheduler[key] = _validate_scheduler_time(
            key,
            str(runtime_scheduler.get(key) or configured_value or SCHEDULER_TIME_DEFAULTS[key]),
        )
    return scheduler


def _validate_scheduler_time(name: str, value: str) -> str:
    fields = value.split()
    if len(fields) == 5 and fields[2] != "*" and fields[4] != "*":
        raise ValueError(
            f"{name} cannot constrain both day-of-month and day-of-week; "
            "Cloud Scheduler applies OR semantics to those fields"
        )
    return value


def _validate_profile_inputs(
    *,
    service_name: str,
    env_values: Mapping[str, str],
    status: Mapping[str, object],
    missing: list[str],
) -> None:
    if bool(status.get("requires_snapshot_artifacts")) and not env_values.get(
        "LONGBRIDGE_FEATURE_SNAPSHOT_PATH"
    ):
        missing.append(f"{service_name}:LONGBRIDGE_FEATURE_SNAPSHOT_PATH")
    if bool(status.get("requires_snapshot_manifest_path")) and not env_values.get(
        "LONGBRIDGE_FEATURE_SNAPSHOT_MANIFEST_PATH"
    ):
        missing.append(f"{service_name}:LONGBRIDGE_FEATURE_SNAPSHOT_MANIFEST_PATH")
    if (
        bool(status.get("requires_strategy_config_path"))
        and str(status.get("config_source_policy") or "none") == "env_only"
        and not env_values.get("LONGBRIDGE_STRATEGY_CONFIG_PATH")
    ):
        missing.append(f"{service_name}:LONGBRIDGE_STRATEGY_CONFIG_PATH")


def _runtime_target_enabled(env_values: Mapping[str, str]) -> bool:
    return _shared_runtime_target_enabled({}, env_values)


def _is_explicit_paper_dry_run_target(
    runtime_target: Mapping[str, object],
    env_values: Mapping[str, str],
) -> bool:
    """Paper-only durable flags are allowed only for explicit paper dry-run."""
    dry_run_raw = env_values.get("LONGBRIDGE_DRY_RUN_ONLY")
    if dry_run_raw is None:
        dry_run_raw = _coerce_env_value(runtime_target.get("dry_run_only"))
    dry_run = str(dry_run_raw or "").strip().lower() in {"1", "true", "yes", "on"}
    execution_mode = str(runtime_target.get("execution_mode") or "").strip().lower()
    return dry_run and execution_mode == "paper"


def _resolve_runtime_target(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    per_service_mode: bool,
) -> dict[str, object]:
    del per_service_mode  # The shared helper derives per-service mode from env.
    return _shared_resolve_runtime_target(
        target,
        defaults,
        env,
        targets_json_env=TARGETS_JSON_ENV,
    )


def _target_env_value(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    env: Mapping[str, str],
    env_name: str,
    *,
    per_service_mode: bool,
    allow_shared_fallback: bool,
) -> str | None:
    target_env = _coerce_mapping(target.get("env") or {})
    for source in (target, target_env):
        for candidate_key in (env_name, env_name.lower()):
            if candidate_key in source:
                return _coerce_env_value(source[candidate_key])
    value = _shared_target_env_value(
        target,
        defaults,
        env,
        env_name,
        shared_fallback_env=(env_name,) if allow_shared_fallback else (),
        allow_root_fallback=not per_service_mode,
    )
    return value or None


def _target_field(
    target: Mapping[str, object],
    defaults: Mapping[str, object],
    name: str,
) -> object | None:
    value = _shared_target_field(target, name)
    if value is None:
        value = _shared_target_field(defaults, name)
    return value


_coerce_mapping = _shared_coerce_mapping


def _coerce_env_value(value: object) -> str | None:
    return _shared_coerce_env_value(value) or None


def _first_non_empty(*values: object | None) -> object | None:
    """Return the first non-empty value without coercing its original type."""
    if not _shared_first_non_empty(*values):
        return None
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="Print compact JSON.")
    parser.add_argument(
        "--platform-config",
        help="Path or inline JSON for platform-config.json.  "
             "Also read from PLATFORM_CONFIG_JSON env var.",
    )
    args = parser.parse_args()

    if args.platform_config:
        os.environ[PLATFORM_CONFIG_ENV] = args.platform_config

    try:
        plan = build_sync_plan()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(plan, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
