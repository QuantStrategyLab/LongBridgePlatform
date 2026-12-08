"""Read-only LongBridge external cash-flow classifier and Console sync helper."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

EXTERNAL_FLOW_SCHEMA_VERSION = "external_flow.v2"
ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION = "account_external_flow.v1"
LONGBRIDGE_EXTERNAL_FLOW_SOURCE = "longbridge_cashflow"
USER_AGENT = "QSL-LongBridge-ExternalFlow/1.0"

_CURRENCY_RE = re.compile(r"^[A-Z][A-Z0-9]{2,9}$")

# Strictly explicit external deposit / withdrawal labels from LongBridge /v1/asset/cashflow.
# Trades, fees, dividends, interest, FX conversions (货币兑换), and money-market sweeps (余额通)
# are intentionally excluded.
_DEPOSIT_FLOW_NAMES = frozenset({
    "存入资金",
    "资金存入",
    "银行入金",
    "入金",
    "deposit",
    "cash deposit",
    "deposit funds",
    "bank deposit",
})
_WITHDRAWAL_FLOW_NAMES = frozenset({
    "现金取款",
    "提取资金",
    "资金取出",
    "银行出金",
    "出金",
    "withdrawal",
    "cash withdrawal",
    "withdraw funds",
    "bank withdrawal",
})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, "redirect_refused", headers, fp)


def _format_decimal(value: Decimal) -> str:
    normalized = value.quantize(Decimal("0.01")) if value == value.quantize(Decimal("0.01")) else value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _parse_business_date(raw_time: Any) -> str | None:
    if raw_time is None or isinstance(raw_time, bool):
        return None
    text = str(raw_time).strip()
    if not text:
        return None
    if text.isdigit():
        ts = int(text)
        if ts > 10_000_000_000:
            ts //= 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).date().isoformat()
    except ValueError:
        return None


def classify_longbridge_cashflow_row(
    row: Mapping[str, Any],
    *,
    account_scope: str,
    occurrence_index: int = 0,
) -> tuple[str, dict[str, Any]] | None:
    """Classify one LongBridge /v1/asset/cashflow item into (currency, record) or None."""
    if not isinstance(row, Mapping):
        return None
    flow_name = str(row.get("transaction_flow_name") or "").strip()
    flow_key = flow_name.lower()
    if flow_key in _DEPOSIT_FLOW_NAMES:
        expected_type = "deposit"
    elif flow_key in _WITHDRAWAL_FLOW_NAMES:
        expected_type = "withdrawal"
    else:
        return None

    currency = str(row.get("currency") or "").strip().upper()
    if not _CURRENCY_RE.fullmatch(currency):
        return None

    raw_balance = row.get("balance")
    if raw_balance is None or isinstance(raw_balance, bool):
        return None
    try:
        amount = Decimal(str(raw_balance).strip())
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount == 0:
        return None
    if expected_type == "deposit" and amount <= 0:
        return None
    if expected_type == "withdrawal" and amount >= 0:
        return None

    raw_ts = str(row.get("business_time") or "").strip()
    effective_date = _parse_business_date(raw_ts)
    if effective_date is None:
        return None

    # Include any broker-supplied transaction identifier or description, plus a deterministic
    # per-run occurrence ordinal when two distinct rows share identical timestamp/amount/name.
    native_id = str(
        row.get("id")
        or row.get("transaction_id")
        or row.get("business_id")
        or row.get("order_id")
        or ""
    ).strip()
    desc = str(row.get("description") or "").strip()
    amount_text = _format_decimal(amount)
    identity_tail = f"{native_id}\0{desc}" if native_id else f"{desc}\0occ={occurrence_index}"
    source_ref = hashlib.sha256(
        f"{LONGBRIDGE_EXTERNAL_FLOW_SOURCE}\0{account_scope.upper()}\0{raw_ts}\0{currency}\0{amount_text}\0{flow_name}\0{identity_tail}".encode("utf-8")
    ).hexdigest()
    return currency, {
        "source_ref": source_ref,
        "type": expected_type,
        "amount": amount_text,
        "effective_date": effective_date,
        "settlement_date": None,
        "transfer_ref": None,
    }


def build_longbridge_external_flow_payload(
    rows: Sequence[Mapping[str, Any]],
    *,
    target_id: str,
    source_binding_id: str,
    account_scope: str,
    period_start: str,
    period_end: str,
    default_currency: str = "USD",
) -> dict[str, Any]:
    """Build Console account_external_flow.v1 + external_flow.v2 payload over a <=30d date window."""
    start_d = date.fromisoformat(period_start)
    end_d = date.fromisoformat(period_end)
    if end_d < start_d or (end_d - start_d) > timedelta(days=30):
        raise ValueError("external_flow_window_invalid")

    scope = str(account_scope or "").strip().upper()
    by_currency: dict[str, dict[str, dict[str, Any]]] = {}
    occurrence_counts: dict[tuple[str, str, str, str, str], int] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        occ_key = (
            str(row.get("business_time") or "").strip(),
            str(row.get("currency") or "").strip().upper(),
            str(row.get("balance") or "").strip(),
            str(row.get("transaction_flow_name") or "").strip(),
            str(row.get("description") or "").strip(),
        )
        occ_idx = occurrence_counts.get(occ_key, 0)
        classified = classify_longbridge_cashflow_row(row, account_scope=scope, occurrence_index=occ_idx)
        if classified is None:
            continue
        occurrence_counts[occ_key] = occ_idx + 1
        currency, record = classified
        eff_d = date.fromisoformat(record["effective_date"])
        if not (start_d <= eff_d <= end_d):
            continue
        bucket = by_currency.setdefault(currency, {})
        bucket[record["source_ref"]] = record

    if not by_currency:
        fallback_ccy = str(default_currency or "USD").strip().upper()
        if not _CURRENCY_RE.fullmatch(fallback_ccy):
            fallback_ccy = "USD"
        by_currency[fallback_ccy] = {}

    windows = []
    for currency in sorted(by_currency):
        records = sorted(by_currency[currency].values(), key=lambda r: r["source_ref"])
        windows.append({
            "currency": currency,
            "date": period_end,
            "period_start": period_start,
            "period_end": period_end,
            "coverage": "reported",
            "source": LONGBRIDGE_EXTERNAL_FLOW_SOURCE,
            "time_precision": "date",
            "records": records,
        })

    return {
        "schema_version": ACCOUNT_EXTERNAL_FLOW_SCHEMA_VERSION,
        "target_id": target_id,
        "source_binding_id": source_binding_id,
        "account_scope": scope,
        "account_selector": scope,
        "externalFlow": {
            "schema_version": EXTERNAL_FLOW_SCHEMA_VERSION,
            "windows": windows,
        },
    }


def derive_external_flow_sync_url(account_facts_sync_url: str) -> str:
    parsed = urllib.parse.urlparse(str(account_facts_sync_url or "").strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("invalid_sync_url")
    return f"https://{parsed.netloc}/api/account-facts/external-flow/sync"


def publish_longbridge_external_flows(
    payload: Mapping[str, Any],
    *,
    sync_url: str,
    sync_token: str,
    opener: Any = None,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    token = str(sync_token or "").strip()
    if not token:
        return {"ok": False, "status": "missing_sync_token"}
    endpoint = derive_external_flow_sync_url(sync_url)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    http_opener = opener if opener is not None else urllib.request.build_opener(_NoRedirect())
    try:
        with http_opener.open(req, timeout=max(1.0, min(float(timeout_seconds), 30.0))) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(16384)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        return {"ok": False, "status": f"http_{code}"}
    except Exception:
        return {"ok": False, "status": "unreachable"}

    if status != 200:
        return {"ok": False, "status": f"http_{status}"}
    try:
        ack = json.loads(raw.decode("utf-8"))
    except Exception:
        return {"ok": False, "status": "invalid_ack"}
    if not isinstance(ack, dict) or ack.get("ok") is not True or ack.get("stored") is not True:
        return {"ok": False, "status": "invalid_ack"}
    return {
        "ok": True,
        "status": "unchanged" if ack.get("unchanged") is True else "published",
        "window_count": ack.get("window_count"),
        "record_count": ack.get("record_count"),
    }
