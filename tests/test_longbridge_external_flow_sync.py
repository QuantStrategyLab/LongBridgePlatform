"""Unit tests for LongBridge read-only external cash-flow classifier and sync."""

from __future__ import annotations

import json
import urllib.error

import pytest

from longbridge_platform.application.external_flow_sync import (
    ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION,
    EXTERNAL_FLOW_SCHEMA_VERSION,
    LONGBRIDGE_EXTERNAL_FLOW_SOURCE,
    build_longbridge_external_flow_payload,
    classify_longbridge_cashflow_row,
    derive_external_flow_sync_url,
    publish_longbridge_external_flows,
)


class _FakeResp:
    def __init__(self, payload: object, status: int = 200) -> None:
        self.status = status
        self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, response: _FakeResp | Exception) -> None:
        self.response = response
        self.requests: list[object] = []

    def open(self, req: object, timeout: float = 15.0) -> _FakeResp:
        self.requests.append(req)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_classifier_accepts_only_explicit_external_deposits_and_withdrawals() -> None:
    # 2026-12-08T00:00:00Z = 1796688000
    dep = classify_longbridge_cashflow_row(
        {
            "transaction_flow_name": "存入资金",
            "currency": "HKD",
            "balance": "1700.00",
            "business_time": "1796688000",
        },
        account_scope="HK",
    )
    assert dep is not None
    ccy, rec = dep
    assert ccy == "HKD"
    assert rec["type"] == "deposit"
    assert rec["amount"] == "1700"
    assert rec["effective_date"] == "2026-12-08"
    assert len(rec["source_ref"]) == 64

    wd = classify_longbridge_cashflow_row(
        {
            "transaction_flow_name": "现金取款",
            "currency": "USD",
            "balance": "-378.75",
            "business_time": "1796688000",
        },
        account_scope="HK",
    )
    assert wd is not None
    assert wd[0] == "USD"
    assert wd[1]["type"] == "withdrawal"
    assert wd[1]["amount"] == "-378.75"

    # Internal trading, fees, FX conversions, dividends, interest, and sweeps must be excluded
    for ignored in (
        {"transaction_flow_name": "货币兑换入账", "currency": "HKD", "balance": "3879.75", "business_time": "1796688000"},
        {"transaction_flow_name": "货币兑换出账", "currency": "USD", "balance": "-495.91", "business_time": "1796688000"},
        {"transaction_flow_name": "股票卖出成交", "currency": "USD", "balance": "866.55", "business_time": "1796688000"},
        {"transaction_flow_name": "股票买入手续费", "currency": "USD", "balance": "-1.31", "business_time": "1796688000"},
        {"transaction_flow_name": "现金分红", "currency": "USD", "balance": "12.50", "business_time": "1796688000"},
        {"transaction_flow_name": "融资利息", "currency": "USD", "balance": "-0.68", "business_time": "1796688000"},
        {"transaction_flow_name": "转入余额通", "currency": "USD", "balance": "-100.00", "business_time": "1796688000"},
        {"transaction_flow_name": "余额通转出", "currency": "USD", "balance": "100.00", "business_time": "1796688000"},
        # Sign mismatch must also be rejected
        {"transaction_flow_name": "存入资金", "currency": "HKD", "balance": "-100.00", "business_time": "1796688000"},
        {"transaction_flow_name": "现金取款", "currency": "HKD", "balance": "100.00", "business_time": "1796688000"},
    ):
        assert classify_longbridge_cashflow_row(ignored, account_scope="HK") is None


def test_build_payload_groups_by_currency_filters_window_and_preserves_distinct_same_day_flows() -> None:
    rows = [
        {"transaction_flow_name": "存入资金", "currency": "HKD", "balance": "1700.00", "business_time": "2026-12-02"},
        # Second distinct identical deposit on the same day gets a distinct deterministic source_ref (occ=1)
        {"transaction_flow_name": "存入资金", "currency": "HKD", "balance": "1700.00", "business_time": "2026-12-02"},
        {"transaction_flow_name": "现金取款", "currency": "USD", "balance": "-250.50", "business_time": "2026-12-08"},
        # Out-of-window row excluded
        {"transaction_flow_name": "存入资金", "currency": "HKD", "balance": "500.00", "business_time": "2026-10-01"},
    ]
    payload = build_longbridge_external_flow_payload(
        rows,
        target_id="hk-live",
        source_binding_id="a" * 64,
        account_scope="hk",
        period_start="2026-11-10",
        period_end="2026-12-08",
    )
    assert payload["schema_version"] == ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION
    assert payload["account_scope"] == "HK"
    assert payload["account_selector"] == "HK"
    ext = payload["externalFlow"]
    assert ext["schema_version"] == EXTERNAL_FLOW_SCHEMA_VERSION
    assert [w["currency"] for w in ext["windows"]] == ["HKD", "USD"]
    assert len(ext["windows"][0]["records"]) == 2
    assert len({r["source_ref"] for r in ext["windows"][0]["records"]}) == 2
    # Repeated builds over the same rows remain 100% deterministic
    payload_repeat = build_longbridge_external_flow_payload(
        rows,
        target_id="hk-live",
        source_binding_id="a" * 64,
        account_scope="hk",
        period_start="2026-11-10",
        period_end="2026-12-08",
    )
    assert payload_repeat == payload
    assert ext["windows"][0]["source"] == LONGBRIDGE_EXTERNAL_FLOW_SOURCE
    assert ext["windows"][0]["time_precision"] == "date"
    assert ext["windows"][1]["records"][0]["type"] == "withdrawal"

    with pytest.raises(ValueError, match="external_flow_window_invalid"):
        build_longbridge_external_flow_payload(
            [],
            target_id="hk-live",
            source_binding_id="a" * 64,
            account_scope="HK",
            period_start="2026-10-01",
            period_end="2026-12-08",
        )


def test_derive_url_and_publish_handles_success_and_errors() -> None:
    assert (
        derive_external_flow_sync_url("https://console.example/api/account-facts/sync")
        == "https://console.example/api/account-facts/external-flow/sync"
    )
    with pytest.raises(ValueError):
        derive_external_flow_sync_url("http://console.example/api/account-facts/sync")

    payload = build_longbridge_external_flow_payload(
        [],
        target_id="hk-live",
        source_binding_id="a" * 64,
        account_scope="HK",
        period_start="2026-12-01",
        period_end="2026-12-08",
        default_currency="HKD",
    )
    opener = _FakeOpener(_FakeResp({"ok": True, "stored": True, "unchanged": False, "window_count": 1, "record_count": 0}))
    res = publish_longbridge_external_flows(
        payload,
        sync_url="https://console.example/api/account-facts/sync",
        sync_token="synthetic_sync_token_0001",
        opener=opener,
    )
    assert res["ok"] is True
    assert res["status"] == "published"
    assert len(opener.requests) == 1

    err = publish_longbridge_external_flows(
        payload,
        sync_url="https://console.example/api/account-facts/sync",
        sync_token="synthetic_sync_token_0001",
        opener=_FakeOpener(urllib.error.HTTPError("https://console.example", 503, "down", None, None)),
    )
    assert err == {"ok": False, "status": "http_503"}


def test_oauth_cash_flow_pagination_truncation_and_validation() -> None:
    from longbridge_platform.application.oauth2_readonly import LongBridgeOAuthError, OAuth2ReadOnlyTradeContext

    # Server silently caps page size below requested size=100 (short non-final page 1 + page 2 + empty page 3)
    pages_clamped = {
        1: {"list": [{"id": "1"}, {"id": "2"}]},
        2: {"list": [{"id": "3"}]},
        3: {"list": []},
    }
    ctx = OAuth2ReadOnlyTradeContext(None, pinned_access_token="synthetic-tok")
    ctx._get_json = lambda path, params=None: pages_clamped[params["page"]]  # type: ignore[method-assign]
    rows = ctx.cash_flow(start_time=100, end_time=200, size=100, max_pages=5)
    assert [r["id"] for r in rows] == ["1", "2", "3"]

    # Absent or null 'list' terminates cleanly without spurious truncation
    pages_null_end = {
        1: {"list": [{"id": "10"}]},
        2: {"list": None},
    }
    ctx._get_json = lambda path, params=None: pages_null_end[params["page"]]  # type: ignore[method-assign]
    assert [r["id"] for r in ctx.cash_flow(start_time=100, end_time=200, size=100, max_pages=5)] == ["10"]

    ctx._get_json = lambda path, params=None: {}  # type: ignore[method-assign]
    assert ctx.cash_flow(start_time=100, end_time=200, size=100, max_pages=5) == ()

    # Live LongBridge /v1/asset/cashflow ignores page/size when all rows fit and repeats page 1 on page 2
    repeated_calls = 0

    def _repeated_page(_path: str, params: dict | None = None) -> dict:
        nonlocal repeated_calls
        repeated_calls += 1
        return {"list": [{"id": "x1"}, {"id": "x2"}]}

    ctx._get_json = _repeated_page  # type: ignore[method-assign]
    rows_repeated = ctx.cash_flow(start_time=100, end_time=200, size=100, max_pages=5)
    assert [r["id"] for r in rows_repeated] == ["x1", "x2"]
    assert repeated_calls == 2

    # Repeated page at LongPort's 10,000-row ceiling still fails closed as truncated
    big_page = [{"id": str(i)} for i in range(10000)]
    ctx._get_json = lambda path, params=None: {"list": big_page}  # type: ignore[method-assign]
    with pytest.raises(LongBridgeOAuthError, match="longbridge_cashflow_truncated"):
        ctx.cash_flow(start_time=100, end_time=200, size=100, max_pages=5)

    # When max_pages distinct non-empty pages are exhausted without an empty page, fail closed
    ctx._get_json = lambda path, params=None: {"list": [{"id": f"p{params['page']}-a"}]}  # type: ignore[method-assign]
    with pytest.raises(LongBridgeOAuthError, match="longbridge_cashflow_truncated"):
        ctx.cash_flow(start_time=100, end_time=200, size=2, max_pages=2)

    # Non-list 'list' field or non-mapping item raises upstream error
    ctx._get_json = lambda path, params=None: {"list": "bad"}  # type: ignore[method-assign]
    with pytest.raises(LongBridgeOAuthError):
        ctx.cash_flow(start_time=100, end_time=200, size=2, max_pages=2)
    ctx._get_json = lambda path, params=None: {"list": ["not-a-dict"]}  # type: ignore[method-assign]
    with pytest.raises(LongBridgeOAuthError):
        ctx.cash_flow(start_time=100, end_time=200, size=2, max_pages=2)


def test_sync_script_exit_codes_and_gcs_uri_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "sync_longbridge_external_flows.py"
    spec = importlib.util.spec_from_file_location("sync_longbridge_external_flows", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    svc = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {"env": [{"name": "LONGBRIDGE_OAUTH_TOKEN_GCS_URI", "value": "gs://example-bucket/hk.json"}]}
                    ]
                }
            }
        }
    }
    assert mod._extract_oauth_gcs_uri(svc) == "gs://example-bucket/hk.json"
    assert mod._extract_oauth_gcs_uri({}) == ""

    monkeypatch.setenv("ACCOUNT_FACTS_SYNC_ENABLED", "false")
    assert mod.main([]) == 0

    monkeypatch.setenv("ACCOUNT_FACTS_SYNC_ENABLED", "true")
    for k in (
        "ACCOUNT_FACTS_SYNC_URL",
        "ACCOUNT_FACTS_SYNC_TOKEN",
        "ACCOUNT_HISTORY_TARGET_ID",
        "ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID",
        "ACCOUNT_HISTORY_ACCOUNT_SCOPE",
        "RUNTIME_HEARTBEAT_ACCOUNT_SCOPE",
        "LONGBRIDGE_OAUTH_TOKEN_GCS_URI",
    ):
        monkeypatch.delenv(k, raising=False)
    assert mod.main([]) == 1

    monkeypatch.setenv("ACCOUNT_FACTS_SYNC_URL", "https://console.example/api/account-facts/sync")
    monkeypatch.setenv("ACCOUNT_FACTS_SYNC_TOKEN", "synthetic_sync_token_0001")
    monkeypatch.setenv("ACCOUNT_HISTORY_TARGET_ID", "longbridge/hk")
    monkeypatch.setenv("ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID", "a" * 64)
    monkeypatch.setenv("ACCOUNT_HISTORY_ACCOUNT_SCOPE", "HK")
    monkeypatch.setenv("LONGBRIDGE_OAUTH_TOKEN_GCS_URI", "gs://example-bucket/hk.json")

    monkeypatch.setattr(mod, "_read_gcs_json", lambda _uri: {"access_token": ""})
    assert mod.main([]) == 1

    monkeypatch.setattr(mod, "_read_gcs_json", lambda _uri: {"access_token": "synthetic-access"})
    seen_calls: list[dict[str, object]] = []

    class _FakeCtx:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def cash_flow(self, **kwargs: object) -> tuple[dict[str, object], ...]:
            seen_calls.append(kwargs)
            return ()

    monkeypatch.setattr(mod, "OAuth2ReadOnlyTradeContext", _FakeCtx)
    monkeypatch.setattr(mod, "publish_longbridge_external_flows", lambda *_a, **_kw: {"ok": False, "status": "http_503"})
    assert mod.main([]) == 1
    assert seen_calls[-1]["size"] == 100 and seen_calls[-1]["max_pages"] == 50

    monkeypatch.setattr(
        mod,
        "publish_longbridge_external_flows",
        lambda *_a, **_kw: {"ok": True, "status": "published", "window_count": 1, "record_count": 0},
    )
    assert mod.main([]) == 0
