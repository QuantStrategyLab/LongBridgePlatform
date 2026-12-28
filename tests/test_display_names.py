import importlib.util
import json
from pathlib import Path
from unittest.mock import patch


def load_resolver():
    root = Path(__file__).resolve().parents[1]
    path = root / "src/longbridge_platform/notifications/display_names.py"
    spec = importlib.util.spec_from_file_location("display_names_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.display_name


def test_display_mapping_and_unknown_names_do_not_rewrite_inputs():
    resolve = load_resolver()
    identity = {"platform": "longbridge", "account_key": "hk", "strategy_profile": "global_etf_rotation"}
    original = dict(identity)
    assert resolve("account_aliases", identity["account_key"]) == "HK"
    assert resolve("accounts", "paper", platform=identity["platform"]) == "paper"
    assert resolve("lanes", "paper", "zh") == "模拟"
    assert resolve("strategies", identity["strategy_profile"], "en") == "Global ETF Rotation"
    assert resolve("strategies", "legacy_profile") == "legacy_profile"
    assert resolve("strategies", "custom", fallback="Operator label") == "Operator label"
    assert resolve("strategies", "global_macro_etf_rotation", "en") == "Global ETF Rotation"
    assert identity == original


def test_display_overrides_and_bad_configuration_keep_alerts_renderable():
    resolve = load_resolver()
    override = {"strategies": {"global_etf_rotation": {"en": "Custom ETF"}}, "accounts": {"longbridge": {"hk": "custom live"}}}
    with patch.dict("os.environ", {"QSL_DISPLAY_NAMES_JSON": json.dumps(override)}):
        assert resolve("strategies", "global_etf_rotation", "en") == "Custom ETF"
        assert resolve("accounts", "hk", platform="longbridge") == "custom live"
        assert resolve("accounts", "hk", platform="other") == "hk"
    for raw in ("{", "[]", "null", '{"strategy_aliases":{"custom":[]},"strategies":[]}'):
        with patch.dict("os.environ", {"QSL_DISPLAY_NAMES_JSON": raw}):
            assert resolve("strategies", "custom", fallback="Urgent") == "Urgent"
