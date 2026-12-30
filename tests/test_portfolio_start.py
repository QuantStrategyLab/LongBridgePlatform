"""Replay the complete launcher with synthetic approval documents and SDK responses."""

import base64
import json
import sys
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as Row

import pytest

book = pytest.importorskip("quant_platform_kit.portfolio_book")
from quant_platform_kit.portfolio_book import job
from quant_platform_kit.portfolio_book.journal import Journal
from quant_platform_kit.risk.pilot_live_cap import parse_pilot_cap_record

from longbridge_platform.application.intraday_calls import Calls
from scripts import start_portfolio as start
from test_portfolio_broker import NOW, Context, cash, movement


def documents(support):
    cap, _ = support._approval(NOW - timedelta(hours=1))
    cap = json.dumps(dict(json.loads(cap), broker="longbridge"))
    record = parse_pilot_cap_record(cap)
    data = support._document(dict(support.LIMITS, signed_at=record.signed_at.isoformat(), broker="longbridge",
                                  valid_until=record.valid_until.isoformat(), cap_record_digest=record.digest,
                                  books=["full", "simplified"], max_facts_age_seconds=90))
    data["lower_limits"] = dict(data, current_step=2, risk_tier="CAPITAL_PRESERVATION", lambda_ref=.35)
    return {"cap": cap, "limits": json.dumps(data)}


class SDK(Context):
    def __init__(self):
        super().__init__()
        self.cash = [cash(1000)]
        self.bars, self.times, self.secrets = [], [], []
        self.expiry = NOW + timedelta(days=10)

    def submit_order(self, *args, **kwargs):
        self.writes.append("write")
        pytest.fail("unexpected broker write")

    cancel_order = replace_order = submit_order

    def history_candlesticks_by_offset(self, symbol, *args):
        self.bars.append((symbol, args[-1].date()))
        return super().history_candlesticks_by_offset(symbol, *args)

    def tick(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def rig(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(book.__file__).resolve().parents[3] / "tests"))
    market = pytest.importorskip("portfolio_book_market")
    market.offline(monkeypatch)
    ctx, store = SDK(), market.MemoryStore()
    store.data.update(documents(pytest.importorskip("portfolio_book_support")))
    store.list = lambda prefix: [name for name in store.data if name.startswith(prefix)]
    store.write_text = lambda path, text, content: store.data.update({path: text})
    store.read_text_versioned = lambda path: (store.read_text(path), "7")
    cfg = dict(login="paper", account_key="account-key", root="gs://example-bucket/book", lane="shadow",
               cap="cap", limits="limits", halt="halt", stop="stop", status="status",
               history_secret="example-history", adapter=dict(source="feed", trade_calls=8))
    ctx.j = Journal(store, cfg["root"] + "/shadow/account-key")
    ctx.cfg, ctx.store = cfg, store

    def secret(self, ref, *, project_id):
        ctx.secrets.append(ref)
        payload = json.dumps({"exp": ctx.expiry.timestamp()}).encode()
        return Row(value="x." + base64.urlsafe_b64encode(payload).decode() + ".x",
                   version_name=f"projects/{project_id}/secrets/{ref}/versions/1")

    init = Calls.__init__

    def timed(self, context, *, quotes=False):
        init(self, context, quotes=quotes, clock=lambda: ctx.now.timestamp(), pause=ctx.tick)
        if not quotes:
            ctx.trade = self

    def launch(role="run"):
        monkeypatch.setenv("PORTFOLIO_SETTINGS", json.dumps(cfg))
        monkeypatch.setattr(sys, "argv", ["start_portfolio", role])
        job.main(job.Platform("longbridge", start.adapter, start.connect, start.closes, start.check))
        out, err = capsys.readouterr()
        assert not ctx.writes and not err
        if role == "run":
            result = json.loads(store.data["status"])
            assert out == f'{result["state"]} {result["reason"]}\n'
            return result
        return json.loads(out) if out else None

    ctx.launch = launch
    monkeypatch.setenv("PORTFOLIO_ACCOUNT", cfg["account_key"])
    monkeypatch.setenv("PORTFOLIO_LOGIN", cfg["login"])
    monkeypatch.setenv("GCP_PROJECT_ID", "example")
    monkeypatch.setattr(Calls, "__init__", timed)
    monkeypatch.setattr(job, "now", lambda: ctx.now)
    monkeypatch.setattr(job.GcpSecretStore, "get_secret_with_metadata", secret)
    monkeypatch.setattr(job, "GcpObjectStore", lambda project: store)
    monkeypatch.setattr(start.sdk, "Config", lambda *args, **kwargs: None)
    monkeypatch.setattr(start.sdk, "TradeContext", lambda config: ctx)
    monkeypatch.setattr(start.sdk, "QuoteContext", lambda config: ctx)
    yield ctx
    assert not ctx.writes


def test_shadow_roll_deposit_and_budget_without_stop(rig, monkeypatch):
    rig.launch("provision")
    assert rig.j.head().sequence == 0
    assert rig.j.head().opening_cash == {"USD": 1000}
    original = Calls.__getattr__

    def watch(self, name):
        call = original(self, name)

        def invoke(*args, **kwargs):
            result = call(*args, **kwargs)
            if self.period == 30:
                rig.times.append(self.times[-1])
            return result
        return invoke

    monkeypatch.setattr(Calls, "__getattr__", watch)
    at = rig.now
    first = rig.launch()
    assert first["at"] == at.isoformat() and first["reason"] == "shadow"
    assert first["intended"]["symbol"] == rig.j.head().intended.symbol
    assert len(rig.times) == 13 and rig.times[8] - rig.times[0] >= 30
    assert timedelta(seconds=30) <= rig.now - at < timedelta(minutes=2)
    assert not rig.j.head().attempts and "example-history" in rig.secrets
    rig.flows = [movement("deposit", 30, rig.now)]
    rig.cash = [cash(1030)]
    rig.now = NOW + timedelta(days=2)
    later = rig.launch()
    assert later["broker_reconciliation"] == "exact" and later["state"] == "ready"
    head = rig.j.head()
    assert head.flows == {"USD": 30} and head.risk.trade_date == rig.now.date()
    assert head.risk.day_start_nav_usd == 1030 and not head.attempts
    assert all(b - a >= 30 for a, b in zip(rig.times, rig.times[8:]))


def test_closes_include_opening_held_and_order_symbols(rig):
    rig.cash.append(cash(7, "EUR"))
    rig.channels = [[Row(symbol="OLD.US", quantity=D(2), available_quantity=D(2), currency="USD")]]
    rig.launch("provision")
    assert rig.j.head().opening_positions == {"OLD": 2} and rig.j.head().opening_cash["EUR"] == 7
    rig.channels[0][0].symbol = "NEW.US"
    rig.orders = [Row(order_id="example", submitted_at=rig.now, side="Buy", order_type="LO", time_in_force="Day",
                      outside_rth="RTHOnly", symbol="DAY.US", quantity=D(1), price=D(4), currency="USD",
                      status="Canceled", executed_quantity=D(0), remark=None)]
    rig.launch()
    funds = json.loads(rig.store.data["limits"])["allowed_symbols"]
    assert {s for s, _ in rig.bars} == {"OLD.US", "NEW.US", "DAY.US"} | {s + ".US" for s in funds}


def test_wrong_token_provenance(rig, monkeypatch):
    rig.launch("provision")
    monkeypatch.setattr(job.GcpSecretStore, "get_secret_with_metadata",
                        lambda *a, **kw: Row(version_name="wrong", value="sensitive"))
    monkeypatch.setattr(start.sdk, "TradeContext", lambda config: pytest.fail("SDK touched"))
    assert rig.launch()["state"] == "waiting_for_broker"
    assert "sensitive" not in rig.store.data["status"]


def test_outages_and_status_failure(rig):
    rig.launch("provision")

    def outage(*args):
        raise RuntimeError("private broker response")

    rig.account_balance = outage
    assert rig.launch()["state"] == "waiting_for_broker"
    assert "private" not in rig.store.data["status"]
    rig.expiry = NOW.replace(hour=16)
    assert rig.launch()["reason"] == "unavailable"
    assert rig.j.head().sequence == 0
    rig.store.write_text = outage
    with pytest.raises(SystemExit, match="^Portfolio start failed$"):
        rig.launch()


def test_probe_completion_and_failure(rig):
    report = rig.launch("probe")
    assert report["reads_equal"] is report["all_quotes"] is True and report["remark_echoed"] is False
    assert not {"account-key", "1000"} & set(json.dumps(report).replace('"', " ").split())
    assert rig.ranges and len(rig.store.data) == 2
    rig.account_balance = lambda: 1 / 0
    with pytest.raises(SystemExit):
        rig.launch("probe")


def test_session_exposes_only_reads_and_a_live_token(rig):
    trade, _ = start.session("paper")
    assert set(vars(trade)) == set(start.READS)
    rig.expiry = NOW.replace(hour=16, minute=10)
    with pytest.raises(ValueError, match="expiry"):
        start.session("paper")


def test_only_manual_main_can_deploy():
    workflow = Path(".github/workflows/deploy-portfolio.yml").read_text()
    assert workflow.split("on:\n", 1)[1].split("permissions:", 1)[0].startswith("  workflow_dispatch:\n")
    assert "    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'\n" in workflow
    for item in ("environment: longbridge-paper", "options: [keep, shadow, probe]", "default: keep",
                 "persist-credentials: false", "fetch-depth: 0", "inputs.commit || github.sha",
                 "secrets.PORTFOLIO_DEPLOY_PROVIDER", "secrets.PORTFOLIO_DEPLOYER",
                 "uv run --no-sync python -m quant_platform_kit.portfolio_book.deploy"):
        assert item in workflow
    assert "INTRADAY_" not in workflow
