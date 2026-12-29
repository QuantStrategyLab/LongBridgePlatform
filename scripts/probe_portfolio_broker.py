"""Read-only contract probe. Run with python -m scripts.probe_portfolio_broker."""

import json
import os
import re
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace

from longport import openapi as sdk
from quant_platform_kit.portfolio_book.evidence import cash_exact, load, movements_repeat
from quant_platform_kit.portfolio_book.journal import State
from quant_platform_kit.portfolio_book.reconciliation import _read

from longbridge_platform.application.portfolio_broker import PortfolioBroker, Settings
from scripts.refresh_longport_access_token import APP_KEY_SECRETS, APP_SECRET_SECRETS, TARGET_SECRETS, _access_secret_latest


def probe(trade, quotes, settings, funds, opening, remark, out):
    counts, durations, names = Counter(), Counter(), set()
    out.update(calls=counts, seconds=durations, cash_exact=False)

    def observe(method):
        def read(*args, **kwargs):
            start = monotonic()
            counts[method] += 1
            try:
                rows = getattr(trade if method in reads else quotes, method)(*args, **kwargs)
                if method == "cash_flow":
                    for row in rows:
                        name = row.transaction_flow_name
                        if row.symbol:
                            name = name.replace(row.symbol.split(".")[0], "*")
                        names.add(re.sub(r"\d", "#", name))
                return rows
            finally:
                durations[method] += round(monotonic() - start, 4)
        return read

    reads = ("account_balance", "stock_positions", "history_orders", "today_orders", "history_executions",
             "today_executions", "cash_flow", "order_detail")
    broker = PortfolioBroker(SimpleNamespace(**{k: observe(k) for k in reads}),
                             SimpleNamespace(quote=observe("quote"), depth=observe("depth")), settings)
    since = broker.now().astimezone(broker.zone).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)
    state = State(since, {k: Decimal(v) for k, v in opening.items()}, {})
    first, second = _read(state, broker), _read(state, broker)
    out.update(reads_equal=first is not None and first == second, names=sorted(names),
               all_quotes=bool(funds) and set(broker.quotes(funds)) == set(funds))
    if not first:
        return
    account, orders, fills, movements = first
    final, charged = load(state, broker, orders, fills, movements)
    tags = [r.tag for r in orders.rows if r.tag]
    out.update(states=Counter(r.status for r in orders.rows), remarks=len(tags), remark_echoed=bool(remark and remark in tags),
               final_executed=len(final), charges_present=bool(final) and final <= charged,
               movements=len(movements.rows), movement_ids_equal=movements_repeat(state, broker), opening_present=bool(opening))
    out["cash_exact"] = out["reads_equal"] and cash_exact(state, account)


def main():
    out = {"completed": False}
    try:
        cfg = json.loads(os.environ["PORTFOLIO_SETTINGS"])
        login, funds = cfg.pop("login"), cfg.pop("funds")
        opening, remark = cfg.pop("opening_cash", {}), cfg.pop("expected_remark", None)
        secrets = (APP_KEY_SECRETS, APP_SECRET_SECRETS, TARGET_SECRETS)
        config = sdk.Config(*(_access_secret_latest(os.environ["GCP_PROJECT_ID"], m[login]) for m in secrets),
                            enable_print_quote_packages=False)
        settings = Settings(simulated_account=TARGET_SECRETS[login] == TARGET_SECRETS["paper"], **cfg)
        probe(sdk.TradeContext(config), sdk.QuoteContext(config), settings, funds, opening, remark, out)
        out["completed"] = True
    except Exception:
        pass
    print(json.dumps(out, sort_keys=True))


if __name__ == "__main__":
    main()
