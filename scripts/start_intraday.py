"""Protected PAPER start program. Run as python -m scripts.start_intraday ROLE."""

import json
import os
import sys
from datetime import datetime, timedelta

from longport import openapi as sdk
from quant_platform_kit.cloud.gcp_provider import GcpObjectStore, GcpSecretStore

from longbridge_platform.application.broker_reconciliation import _normalize_order, _read_collection
from longbridge_platform.application.intraday_broker import NY, TERMINAL, _cash, _positions, require
from longbridge_platform.application.intraday_calls import Calls
from longbridge_platform.application.intraday_feed import Feed
from longbridge_platform.entrypoints.intraday import Binding, Job, Settings, exit_only, now_et, primary
from scripts.refresh_longport_access_token import (
    APP_KEY_SECRETS, APP_SECRET_SECRETS, TARGET_SECRETS, decode_token_expiry_unix,
)


def connect(s, env):
    project, account = env["GCP_PROJECT_ID"], env["LONGBRIDGE_PHYSICAL_ACCOUNT_ID"]
    require(env["INTRADAY_SCOPE"] == "PAPER" and account == s.account and account
            and s.credential == TARGET_SECRETS["paper"], "paper_binding")
    require(type(s.shadow) is bool and s.cap > 0 and s.daily_limit > 0 and s.reserve >= 0, "settings")

    def read(ref):
        item = GcpSecretStore().get_secret_with_metadata(ref, project_id=project)
        prefix = f"projects/{project}/secrets/{ref}/versions/"
        require(item.version_name and item.version_name.startswith(prefix) and item.value.strip(), "paper_secret")
        return item.value.strip()

    token = read(s.credential)
    expiry = datetime.fromtimestamp(decode_token_expiry_unix(token), NY)
    now = now_et()
    require(expiry > max(now, now.replace(hour=16, minute=10, second=0, microsecond=0)), "expiry")
    config = sdk.Config(read(APP_KEY_SECRETS["paper"]), read(APP_SECRET_SECRETS["paper"]), token,
                        enable_print_quote_packages=False)
    quotes = Calls(sdk.QuoteContext(config), quotes=True)
    # Use the SDK directly, with no retrying execution adapter.
    return Binding("PAPER", account, TARGET_SECRETS["paper"], expiry, sdk.TradeContext(config), quotes, Feed(quotes))


def provision(settings, binding, store):
    job = Job(settings, binding, store, backup=False)
    trade, notices = job.trade, {}
    now = now_et()
    since = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = since.date()
    prior = binding.quotes.trading_days(sdk.Market.US, day - timedelta(days=28), day - timedelta(days=1))
    previous = max(set(prior.trading_days) | set(prior.half_trading_days), default=None)
    require(previous and previous < day, "calendar_unavailable")
    start = datetime.combine(previous, since.time(), NY)
    history = _read_collection(trade, "history_orders", start_at=start, end_at=now)
    require(len(history) < 1000, "history_incomplete")
    require(all(_normalize_order(o)["status"] in TERMINAL and o.submitted_at.astimezone(NY) < since
                for o in history), "active_account")
    require(not _read_collection(trade, "today_orders") and not _read_collection(trade, "today_executions"),
            "active_account")
    require(not _positions(trade, notices) and not notices, "holdings")
    account = _cash(trade, notices, scope=binding.scope)
    require(not _read_collection(trade, "cash_flow", start_at=since, end_at=now, page=1, size=100), "cash_activity")
    require(job.log.seed(since, account["cash"]), "already_seeded")


def main():
    try:
        _, role = sys.argv
        run = {"primary": primary, "exit_only": exit_only, "provision": provision}[role]
        settings = Settings(**json.loads(os.environ["INTRADAY_SETTINGS"]))
        run(settings, connect(settings, os.environ), GcpObjectStore(os.environ["GCP_PROJECT_ID"]))
    except Exception:
        raise SystemExit("Intraday PAPER start failed") from None


if __name__ == "__main__":
    main()
