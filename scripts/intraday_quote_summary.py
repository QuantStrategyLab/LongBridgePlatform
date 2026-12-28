"""Reduce the two public observation windows without SDK or cloud access."""

import json
import os

CHECKS = [*range(30, 361, 30), 388]


def book_metrics(info, book, pushed, normal, age, rtt):
    bid, ask = book.bids[0], book.asks[0]
    sides = all(x.price and x.price > 0 and x.volume > 0 and x.price * 100 == int(x.price * 100)
                for x in (bid, ask))
    info.update(normal=normal, trade_age_s=round(age, 3), valid_sides=sides)
    if not sides:
        return
    info["spread_bps"] = round(float(20000 * (ask.price - bid.price) / (ask.price + bid.price)), 3)
    if pushed and pushed.bids and pushed.asks:
        info["stream_matches"] = (bid.price, ask.price) == (pushed.bids[0].price, pushed.asks[0].price)
    info["fresh"] = normal and bid.price <= ask.price and 0 <= age <= 60 and rtt <= 2


def measurements(out, feeds, lags, counts, final, first, stop):
    # Only expose per-minute share counts to the workflow equality test.
    # Neither the console nor the summary contains the individual observations.
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            for key, bars in {**feeds, "history": final}.items():
                values = [bars.get(i, {}).get("v") for i in range(195)]  # Before the 12:45 restart.
                print(f"{key}_counts={json.dumps(values)}", file=output)
    for path, rows in feeds.items():
        delays = sorted(lags[path].values())
        compared = rows.keys() & final.keys()
        percentiles = {"p50": .5, "p95": .95, "max": 1}
        out[path] = dict(
            counts[path], minutes=len(delays), gaps=max(0, stop - first - len(delays)),
            lag_s={p: delays[int((len(delays) - 1) * q)] for p, q in percentiles.items()} if delays else {},
            compared=len(compared), changed=sum(rows[i] != final[i] for i in compared),
            volume_changes=sum(rows[i]["v"] != final[i]["v"] for i in compared),
        )


def check_counts(path, samples, final):
    misses, changes = {5: 0, 60: 0}, 0
    for n in CHECKS:
        for offset in misses:
            sample = samples.get(f"{n}+{offset}")
            if not sample:
                continue
            if path == "books":
                misses[offset] += not all(b["fresh"] for b in sample["books"].values())
            else:
                target = sample[path]["target"]
                misses[offset] += target == "unknown"
                changes += target != "unknown" and final.get(str(n), "unknown") not in (target, "unknown")
    return misses, changes


def completed_verdict(path, final, windows, volume_matches):
    if path != "books" and any(final.get(str(n), "unknown") == "unknown" for n in CHECKS):
        return None, "missing_final_history"
    if path != "books" and volume_matches is not None and not volume_matches.get(path):
        return False, "morning_volume_changed"
    if path == "poll" and any(w[path]["changed"] or w[path].get("revisions") for w in windows):
        return False, "poll_finality"
    return True, "all_checks_passed"


def verdicts(*windows, volume_matches=None):
    samples = {key: value for w in windows for key, value in w.get("checks", {}).items()}
    final = windows[-1].get("replay", {})
    missing = [item for w in windows for item in w.get("missing", [])]
    result = {}
    for path in ("poll", "stream", "books"):
        misses, changes = check_counts(path, samples, final)
        value, reason = None, "incomplete_session"
        if not samples and missing:
            reason = missing[0]
        elif changes:
            value, reason = False, "target_changed"
        elif path != "books" and missing:
            reason = missing[0]
        elif misses[60]:
            value, reason = False, "stale_or_invalid_book" if path == "books" else "incomplete_prefix_at_60s"
        elif len(samples) == 2 * len(CHECKS):
            value, reason = completed_verdict(path, final, windows, volume_matches)
        result["books_fresh" if path == "books" else f"usable_{path}"] = dict(
            value=value, reason=reason, misses_5s=misses[5], misses_60s=misses[60], disagreements=changes)
    return result


if __name__ == "__main__":
    windows = [json.loads(os.environ.get(key) or "{}") for key in ("MORNING", "AFTERNOON")]
    matches = {p: os.environ.get(p.upper() + "_MATCH") == "true" for p in ("poll", "stream")}
    print(json.dumps(verdicts(*windows, volume_matches=matches)))
