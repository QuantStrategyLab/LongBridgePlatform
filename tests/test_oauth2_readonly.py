from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from longbridge_platform.application import broker_reconciliation, oauth2_readonly as oauth
from longbridge_platform.application.runtime_bootstrap_adapters import LongBridgeRuntimeBootstrap


@dataclass
class _FakeResponse:
    status_code: int
    payload: Any

    def json(self) -> Any:
        return self.payload


class _FakeHttp:
    def __init__(self, *, post_responses=(), get_handler=None) -> None:
        self._posts = list(post_responses)
        self._get_handler = get_handler
        self.posts: list[dict[str, Any]] = []
        self.gets: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.posts.append({"url": url, **kwargs})
        return self._posts.pop(0)

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.gets.append({"url": url, **kwargs})
        return self._get_handler(url, kwargs)


class _MemoryStore:
    def __init__(self, record: oauth.OAuthTokenRecord | None, generation: int = 1, *, conflict_once: oauth.OAuthTokenRecord | None = None) -> None:
        self.record = record
        self.generation = generation
        self.conflict_once = conflict_once
        self.always_conflict = False
        self.saves: list[tuple[int | None, oauth.OAuthTokenRecord]] = []

    def load(self) -> tuple[oauth.OAuthTokenRecord, int]:
        if self.record is None:
            raise oauth.LongBridgeOAuthError(oauth.REAUTH_REQUIRED)
        return self.record, self.generation

    def save_optimistic(self, record: oauth.OAuthTokenRecord, *, if_generation_match: int | None) -> int:
        self.saves.append((if_generation_match, record))
        if self.always_conflict:
            raise oauth._GcsPreconditionConflict()
        if self.conflict_once is not None:
            self.record = self.conflict_once
            self.generation += 1
            self.conflict_once = None
            raise oauth._GcsPreconditionConflict()
        if if_generation_match is not None and if_generation_match != self.generation:
            raise oauth._GcsPreconditionConflict()
        self.record = record
        self.generation += 1
        return self.generation


def _cfg(**overrides: Any) -> oauth.LongBridgeOAuthConfig:
    base = {"client_id": "cid-example", "token_gcs_uri": "gs://example-bucket/oauth/hk.json", "refresh_margin_seconds": 300}
    base.update(overrides)
    return oauth.LongBridgeOAuthConfig(**base)


def test_auth_mode_config_and_record_validation() -> None:
    assert oauth.resolve_longbridge_auth_mode(lambda _k, d=None: d) == "legacy"
    assert oauth.resolve_longbridge_auth_mode(lambda _k, d=None: "legacy") == "legacy"
    assert oauth.resolve_longbridge_auth_mode(lambda _k, d=None: "oauth2") == "oauth2"
    with pytest.raises(oauth.LongBridgeOAuthError) as exc:
        oauth.resolve_longbridge_auth_mode(lambda _k, d=None: " oauth2 ")
    assert exc.value.reason_code == oauth.CONFIG_INVALID
    with pytest.raises(oauth.LongBridgeOAuthError):
        _cfg(base_url="https://evil.example.com")
    with pytest.raises(oauth.LongBridgeOAuthError):
        _cfg(token_gcs_uri="gs://example-bucket/../secret.json")
    for bad in ({"access_token": "", "refresh_token": "r", "expires_at": 100}, {"access_token": "a", "refresh_token": "r", "expires_at": True}):
        with pytest.raises(oauth.LongBridgeOAuthError) as rec_exc:
            oauth.OAuthTokenRecord(**bad)
        assert rec_exc.value.reason_code == oauth.STORE_UNAVAILABLE


def test_gcs_store_wraps_client_factory_errors() -> None:
    store = oauth.GcsOAuthTokenStore("gs://example-bucket/t.json", client_factory=lambda: (_ for _ in ()).throw(RuntimeError("adc boom")))
    with pytest.raises(oauth.LongBridgeOAuthError) as load_exc:
        store.load()
    assert load_exc.value.reason_code == oauth.STORE_UNAVAILABLE
    assert "adc boom" not in str(load_exc.value)
    with pytest.raises(oauth.LongBridgeOAuthError) as save_exc:
        store.save_optimistic(oauth.OAuthTokenRecord("at", "rt", 2000), if_generation_match=1)
    assert save_exc.value.reason_code == oauth.STORE_UNAVAILABLE


def test_gcs_store_real_status_translations_and_optimistic_lock() -> None:
    class NotFound(Exception):
        code = 404

    class PreconditionFailed(Exception):
        code = 412

    assert not oauth._is_http_status(PreconditionFailed(), 500)

    state: dict[str, Any] = {"data": None, "generation": 0, "fail_412_once": False, "peer_bytes": None}

    class _FakeBlob:
        generation: int | None = None

        def reload(self) -> None:
            if state["data"] is None:
                raise NotFound("missing")
            self.generation = state["generation"]

        def download_as_bytes(self, *, if_generation_match: int | None = None) -> bytes:
            assert if_generation_match == state["generation"]
            return state["data"]

        def upload_from_string(self, data: bytes, *, content_type: str, if_generation_match: int | None = None) -> None:
            assert content_type == "application/json"
            if state["fail_412_once"]:
                state["fail_412_once"] = False
                state["data"] = state["peer_bytes"]
                state["generation"] += 1
                raise PreconditionFailed("stale generation")
            if if_generation_match is not None and if_generation_match != state["generation"]:
                raise PreconditionFailed("mismatch")
            state["data"] = data
            state["generation"] += 1
            self.generation = state["generation"]

    class _FakeBucket:
        def blob(self, name: str) -> _FakeBlob:
            assert name == "oauth/hk.json"
            return _FakeBlob()

    class _FakeClient:
        def bucket(self, name: str) -> _FakeBucket:
            assert name == "example-bucket"
            return _FakeBucket()

    store = oauth.GcsOAuthTokenStore("gs://example-bucket/oauth/hk.json", client_factory=_FakeClient)
    # Missing blob (404 / NotFound) maps to REAUTH_REQUIRED
    with pytest.raises(oauth.LongBridgeOAuthError) as missing_exc:
        store.load()
    assert missing_exc.value.reason_code == oauth.REAUTH_REQUIRED

    # Save + load round-trip via real GcsOAuthTokenStore
    gen1 = store.save_optimistic(oauth.OAuthTokenRecord("at-1", "rt-1", 1100), if_generation_match=0)
    assert gen1 == 1
    rec1, loaded_gen = store.load()
    assert rec1.access_token == "at-1" and loaded_gen == 1

    # Direct 412 translates to _GcsPreconditionConflict
    with pytest.raises(oauth._GcsPreconditionConflict):
        store.save_optimistic(oauth.OAuthTokenRecord("at-x", "rt-x", 5000), if_generation_match=99)

    # Full OAuthTokenManager race through real GcsOAuthTokenStore adopts peer token on 412
    state["fail_412_once"] = True
    state["peer_bytes"] = oauth.OAuthTokenRecord("at-peer-real", "rt-peer-real", 6000).to_json_bytes()
    http = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "at-mine", "expires_in": 3600})])
    mgr = oauth.OAuthTokenManager(_cfg(), store, http_client=http, clock=lambda: 1000.0)
    assert mgr.get_valid_access_token() == ("at-peer-real", 2)


def test_token_manager_cache_refresh_race_and_redaction() -> None:
    # Fresh hit avoids HTTP
    store = _MemoryStore(oauth.OAuthTokenRecord("at-fresh", "rt-1", 5000), generation=3)
    http = _FakeHttp()
    mgr = oauth.OAuthTokenManager(_cfg(), store, http_client=http, clock=lambda: 1000.0)
    assert mgr.get_valid_access_token() == ("at-fresh", 3)
    assert http.posts == []

    # Expiring refreshes, rotates refresh_token, and uses if_generation_match
    expiring_store = _MemoryStore(oauth.OAuthTokenRecord("at-old", "rt-old", 1100), generation=4)
    http2 = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600})])
    mgr2 = oauth.OAuthTokenManager(_cfg(), expiring_store, http_client=http2, clock=lambda: 1000.0)
    assert mgr2.get_valid_access_token() == ("at-new", 5)
    assert expiring_store.saves[0][0] == 4 and expiring_store.record.refresh_token == "rt-new"

    # GCS 412 race adopts peer's fresh token without clobbering
    peer_rec = oauth.OAuthTokenRecord("at-peer", "rt-peer", 6000)
    race_store = _MemoryStore(oauth.OAuthTokenRecord("at-old", "rt-old", 1100), generation=7, conflict_once=peer_rec)
    http3 = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "at-mine", "expires_in": 3600})])
    mgr3 = oauth.OAuthTokenManager(_cfg(), race_store, http_client=http3, clock=lambda: 1000.0)
    assert mgr3.get_valid_access_token() == ("at-peer", 8)
    assert race_store.record == peer_rec

    # Repeated 412 fails closed with concurrency conflict
    conflict_store = _MemoryStore(oauth.OAuthTokenRecord("at-old", "rt-old", 1100), generation=9)
    conflict_store.always_conflict = True
    http4 = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "x", "expires_in": 3600}) for _ in range(4)])
    with pytest.raises(oauth.LongBridgeOAuthError) as conf_exc:
        oauth.OAuthTokenManager(_cfg(), conflict_store, http_client=http4, clock=lambda: 1000.0).get_valid_access_token()
    assert conf_exc.value.reason_code == oauth.CONCURRENCY_CONFLICT

    # invalid_grant fails closed without leaking secrets
    bad_http = _FakeHttp(post_responses=[_FakeResponse(400, {"error": "invalid_grant", "error_description": "secret-leak-xyz"})])
    with pytest.raises(oauth.LongBridgeOAuthError) as reauth_exc:
        oauth.OAuthTokenManager(_cfg(client_secret="top-secret-cs"), _MemoryStore(oauth.OAuthTokenRecord("tok-secret", "ref-secret", 1050)), http_client=bad_http, clock=lambda: 1000.0).get_valid_access_token()
    assert reauth_exc.value.reason_code == oauth.REAUTH_REQUIRED
    for leak in ("tok-secret", "ref-secret", "top-secret-cs", "secret-leak-xyz"):
        assert leak not in str(reauth_exc.value)


def _snapshot_http_handler(url: str, kwargs: dict[str, Any], *, drop_net_assets: bool = False, drop_stock_info: bool = False) -> _FakeResponse:
    assert kwargs["headers"]["Authorization"].startswith("Bearer ")
    assert "X-Api-Signature" not in kwargs["headers"]
    if url.endswith("/v1/asset/account"):
        row = {
            "currency": "HKD", "total_cash": "1200.5", "net_assets": "5200.5", "buy_power": "1200.5", "risk_level": "1",
            "cash_infos": [{"currency": "HKD", "available_cash": "1200.5", "frozen_cash": "0", "settling_cash": "0"}],
        }
        if drop_net_assets:
            row.pop("net_assets")
        return _FakeResponse(200, {"code": 0, "data": {"list": [row]}})
    if url.endswith("/v1/asset/stock"):
        ch: dict[str, Any] = {"account_channel": "lb"}
        if not drop_stock_info:
            ch["stock_info"] = [{"symbol": "0700.HK", "currency": "HKD", "quantity": "10"}]
        return _FakeResponse(200, {"code": 0, "data": {"list": [ch]}})
    if url.endswith("/v1/trade/order/history"):
        return _FakeResponse(200, {"code": 0, "data": {"orders": [{"order_id": "O1", "status": "NewStatus", "symbol": "0700.HK", "currency": "HKD", "side": "Buy", "order_type": "LO", "quantity": "10", "executed_quantity": "0", "submitted_at": "1733356800", "updated_at": "1733356805"}]}})
    if url.endswith("/v1/trade/execution/history"):
        return _FakeResponse(200, {"code": 0, "data": {"trades": [{"order_id": "O1", "trade_id": "T1", "symbol": "0700.HK", "trade_done_at": "1733356800", "quantity": "10", "price": "400.5", "side": "Buy", "currency": "HKD"}]}})
    return _FakeResponse(200, {"code": 0, "data": {"trades": []}})


def test_readonly_context_e2e_retry_and_missing_fields_fail_closed() -> None:
    store = _MemoryStore(oauth.OAuthTokenRecord("at-1", "rt-1", 9000), generation=2)
    calls = {"n": 0}

    def retry_handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResponse(401, {"code": 401003})
        return _snapshot_http_handler(url, kwargs)

    http = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "at-2", "expires_in": 3600})], get_handler=retry_handler)
    mgr = oauth.OAuthTokenManager(_cfg(), store, http_client=http, clock=lambda: 1000.0)
    ctx = oauth.OAuth2ReadOnlyTradeContext(mgr, http_client=http)
    assert not hasattr(ctx, "submit_order") and not hasattr(ctx, "cancel_order")

    now = datetime(2024, 12, 6, 12, 0, tzinfo=timezone.utc)
    obs = broker_reconciliation.collect_read_only_reconciliation_observations(None, ctx, account_scope="HK", now=now, include_broker_balances=True)
    assert obs.open_orders[0]["status"] == "NEW"
    assert obs.positions[0]["symbol"] == "0700.HK" and obs.broker_reported_balances[0]["net_assets"] == "5200.5"
    assert obs.financing and obs.financing[0]["buy_power"] == "1200.5"

    # Pinned snapshot token refuses mid-call 401 token swap so source_binding cannot go stale
    pinned_ctx = oauth.OAuth2ReadOnlyTradeContext(mgr, http_client=_FakeHttp(get_handler=lambda u, k: _FakeResponse(401, {"code": 401003})), pinned_access_token="at-2")
    with pytest.raises(oauth.LongBridgeOAuthError) as pin_exc:
        pinned_ctx.account_balance()
    assert pin_exc.value.reason_code == oauth.REAUTH_REQUIRED

    # Missing net_assets or missing stock_info must fail closed (never coerce to "0" or [])
    for drop_kwargs in ({"drop_net_assets": True}, {"drop_stock_info": True}):
        bad_ctx = oauth.OAuth2ReadOnlyTradeContext(mgr, http_client=_FakeHttp(get_handler=lambda u, k, dk=drop_kwargs: _snapshot_http_handler(u, k, **dk)))
        payload, code = broker_reconciliation.run_read_only_account_snapshot(
            enabled=True, account_scope="HK",
            build_read_only_contexts=lambda c=bad_ctx: (None, c, broker_reconciliation.build_account_snapshot_source_binding(version_name="oauth2-gcs-gen:2", project_id="p", service="svc", revision="rev", account_scope="HK")),
            collect_evidence=broker_reconciliation.collect_read_only_reconciliation_observations,
            now_reader=lambda: now,
        )
        assert code == 503 and payload["status"] == "blocked"


def test_bootstrap_routing_classification_and_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    env = {"LONGBRIDGE_AUTH_MODE": "oauth2", "LONGBRIDGE_OAUTH_CLIENT_ID": "cid-1", "LONGBRIDGE_OAUTH_TOKEN_GCS_URI": "gs://example-bucket/oauth.json"}
    store = _MemoryStore(oauth.OAuthTokenRecord("at-snap", "rt-snap", 4_100_000_000), generation=7)
    monkeypatch.setattr(oauth, "GcsOAuthTokenStore", lambda _uri: store)
    boot = LongBridgeRuntimeBootstrap(
        project_id="p", secret_name="s", token_refresh_threshold_days=30,
        fetch_token_from_secret_fn=lambda *_: "legacy", refresh_token_if_needed_fn=lambda t, **_: t,
        build_contexts_fn=lambda *_: ("q", "t"), calculate_strategy_indicators_fn=lambda _: {},
        env_reader=lambda k, d="": env.get(k, d),
    )
    with pytest.raises(oauth.LongBridgeOAuthError) as exc:
        boot.build_contexts()
    assert exc.value.reason_code == oauth.READONLY_ONLY
    q_ro, t_ro = boot.build_read_only_contexts()
    assert q_ro is None and isinstance(t_ro, oauth.OAuth2ReadOnlyTradeContext) and t_ro._pinned_access_token is None
    q_s, t_s, ver = boot.build_account_snapshot_contexts(fetch_token_with_metadata_fn=lambda *_: (_ for _ in ()).throw(AssertionError("legacy unused")))
    assert q_s is None and ver == "oauth2-gcs-gen:7" and t_s._pinned_access_token == "at-snap"

    assert broker_reconciliation._classify_account_snapshot_failure(oauth.LongBridgeOAuthError(oauth.REAUTH_REQUIRED)) == "broker_token_expired"
    assert broker_reconciliation._classify_account_snapshot_failure(oauth.LongBridgeOAuthError(oauth.CONFIG_INVALID)) == "broker_auth_rejected"
    assert broker_reconciliation._classify_account_snapshot_failure(oauth.LongBridgeOAuthError(oauth.CONCURRENCY_CONFLICT)) == "collection_error"

    # CLI auth-url PKCE S256
    assert oauth.main(["auth-url", "--client-id", "cid-1", "--redirect-uri", "http://127.0.0.1:60355/cb"]) == 0
    url_out = json.loads(capsys.readouterr().out)
    qs = parse_qs(urlsplit(url_out["authorize_url"]).query)
    expected_ch = base64.urlsafe_b64encode(hashlib.sha256(url_out["code_verifier"].encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert qs["code_challenge"] == [expected_ch] and qs["scope"] == ["account.read"]

    # Invalid URI fails BEFORE hitting /oauth2/token (preserves one-time code)
    boot_http = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "tok-boot", "refresh_token": "ref-boot", "expires_in": 3600})])
    with pytest.raises(oauth.LongBridgeOAuthError) as uri_exc:
        oauth.bootstrap_oauth_token_to_gcs(client_id="cid-1", redirect_uri="http://127.0.0.1/cb", code="code1", code_verifier="ver1", token_gcs_uri="https://bad", http_client=boot_http)
    assert uri_exc.value.reason_code == oauth.CONFIG_INVALID and boot_http.posts == []

    # 412 conflict during bootstrap maps cleanly to LongBridgeOAuthError (never raw _GcsPreconditionConflict)
    conflict_store = _MemoryStore(oauth.OAuthTokenRecord("old", "old", 5000), generation=1)
    conflict_store.always_conflict = True
    with pytest.raises(oauth.LongBridgeOAuthError) as boot_conf:
        oauth.bootstrap_oauth_token_to_gcs(client_id="cid-1", redirect_uri="http://127.0.0.1/cb", code="code1", code_verifier="ver1", token_gcs_uri="gs://example-bucket/t.json", if_generation_match=1, http_client=boot_http, store=conflict_store)
    assert boot_conf.value.reason_code == oauth.CONCURRENCY_CONFLICT

    # Valid bootstrap prints zero secrets
    ok_store = _MemoryStore(None, generation=0)
    ok_http = _FakeHttp(post_responses=[_FakeResponse(200, {"access_token": "secret-at-999", "refresh_token": "secret-rt-999", "expires_in": 3600})])
    res = oauth.bootstrap_oauth_token_to_gcs(client_id="cid-1", redirect_uri="http://127.0.0.1/cb", code="code2", code_verifier="ver2", token_gcs_uri="gs://example-bucket/t.json", http_client=ok_http, store=ok_store, clock=lambda: 1000.0)
    assert res["ok"] is True and res["generation"] == 1
    assert "secret-at-999" not in json.dumps(res) and "secret-rt-999" not in json.dumps(res)


def test_account_read_scope_403308_allows_snapshot_but_keeps_reconcile_fail_closed() -> None:
    store = _MemoryStore(oauth.OAuthTokenRecord("at-acct-only", "rt-1", 9000), generation=4)
    now = datetime(2024, 12, 6, 12, 0, tzinfo=timezone.utc)

    def account_read_only_handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        if "/v1/trade/" in url:
            return _FakeResponse(403, {"code": 403308, "message": "Target API's scope is not in authorized scopes"})
        return _snapshot_http_handler(url, kwargs)

    mgr = oauth.OAuthTokenManager(_cfg(), store, http_client=_FakeHttp(), clock=lambda: 1000.0)
    ctx = oauth.OAuth2ReadOnlyTradeContext(mgr, http_client=_FakeHttp(get_handler=account_read_only_handler))

    # Default reconciliation stays strictly fail-closed on 403308
    with pytest.raises(broker_reconciliation.LongBridgeReconciliationReadError) as rec_exc:
        broker_reconciliation.collect_read_only_reconciliation_observations(None, ctx, account_scope="HK", now=now)
    assert isinstance(rec_exc.value.__cause__, oauth.LongBridgeOAuthError)
    assert rec_exc.value.__cause__.reason_code == oauth.SCOPE_NOT_AUTHORIZED
    assert broker_reconciliation._classify_account_snapshot_failure(rec_exc.value) == "broker_auth_rejected"

    # /account-snapshot succeeds with balances/cash/positions/financing and empty incomplete order/execution views
    binding = broker_reconciliation.build_account_snapshot_source_binding(
        version_name="oauth2-gcs-gen:4", project_id="p", service="svc", revision="rev", account_scope="HK", stable_binding=True
    )
    payload, status = broker_reconciliation.run_read_only_account_snapshot(
        enabled=True,
        account_scope="HK",
        build_read_only_contexts=lambda: (None, ctx, binding),
        collect_evidence=broker_reconciliation.collect_read_only_reconciliation_observations,
        now_reader=lambda: now,
    )
    assert status == 200
    assert payload["broker_reported_balances"] == [{"currency": "HKD", "net_assets": "5200.5", "total_cash": "1200.5"}]
    assert payload["positions"] == [{"symbol": "0700.HK", "currency": "HKD", "quantity": "10"}]
    assert payload["known_non_terminal_orders_7d"] == []
    assert payload["recent_orders_7d"] == []
    assert payload["known_recent_executions_7d_count"] == 0
    assert payload["open_orders_complete"] is False and payload["recent_orders_complete"] is False and payload["recent_executions_complete"] is False

    # Forward reconciliation stays strictly fail-closed even if allow_unauthorized_trade_history=True
    forward_anchor = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)
    forward_now = datetime(2026, 11, 6, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(broker_reconciliation.LongBridgeReconciliationReadError) as fwd_exc:
        broker_reconciliation.collect_read_only_reconciliation_observations(
            None,
            ctx,
            account_scope="HK",
            now=forward_now,
            forward_anchor=forward_anchor,
            forward_previous_cutoff=forward_anchor,
            allow_unauthorized_trade_history=True,
        )
    assert isinstance(fwd_exc.value.__cause__, oauth.LongBridgeOAuthError)
    assert fwd_exc.value.__cause__.reason_code == oauth.SCOPE_NOT_AUTHORIZED

    # 403308 on /v1/asset/account or /v1/asset/stock, or non-403308 403 on trade endpoints MUST still fail closed
    for fail_handler in (
        lambda u, k: _FakeResponse(403, {"code": 403308}) if u.endswith("/v1/asset/account") else _snapshot_http_handler(u, k),
        lambda u, k: _FakeResponse(403, {"code": 403308}) if u.endswith("/v1/asset/stock") else _snapshot_http_handler(u, k),
        lambda u, k: _FakeResponse(403, {"code": 403205}) if "/v1/trade/" in u else _snapshot_http_handler(u, k),
    ):
        bad_ctx = oauth.OAuth2ReadOnlyTradeContext(mgr, http_client=_FakeHttp(get_handler=fail_handler))
        err_payload, err_status = broker_reconciliation.run_read_only_account_snapshot(
            enabled=True,
            account_scope="HK",
            build_read_only_contexts=lambda c=bad_ctx: (None, c, binding),
            collect_evidence=broker_reconciliation.collect_read_only_reconciliation_observations,
            now_reader=lambda: now,
        )
        assert err_status == 503 and err_payload["status"] == "blocked"
