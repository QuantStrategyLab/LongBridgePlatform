"""Sync LongBridge read-only external cash flows (/v1/asset/cashflow) to Console."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from typing import Any
import urllib.parse

from google.cloud import storage

from longbridge_platform.application.external_flow_sync import (
    build_longbridge_external_flow_payload,
    publish_longbridge_external_flows,
)
from longbridge_platform.application.oauth2_readonly import OAuth2ReadOnlyTradeContext

_DEFAULT_CURRENCY_BY_SCOPE = {"HK": "HKD", "SG": "SGD"}


def _extract_oauth_gcs_uri(service_doc: dict[str, Any]) -> str:
    containers = (
        service_doc.get("spec", {})
        .get("template", {})
        .get("spec", {})
        .get("containers", [])
    )
    if not isinstance(containers, list) or not containers:
        return ""
    for env_item in containers[0].get("env", []) or []:
        if isinstance(env_item, dict) and env_item.get("name") == "LONGBRIDGE_OAUTH_TOKEN_GCS_URI":
            return str(env_item.get("value") or "").strip()
    return ""


def _read_gcs_json(gcs_uri: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(gcs_uri)
    if parsed.scheme != "gs" or not parsed.netloc or not parsed.path.lstrip("/"):
        raise ValueError("invalid_gcs_uri")
    client = storage.Client()
    blob = client.bucket(parsed.netloc).blob(parsed.path.lstrip("/"))
    return json.loads(blob.download_as_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync LongBridge external cash flows to Console.")
    parser.add_argument("--service-json-stdin", action="store_true", help="Read Cloud Run service JSON from stdin.")
    parser.add_argument("--lookback-days", type=int, default=30, help="Lookback days (1..30).")
    args = parser.parse_args(argv)

    if os.environ.get("ACCOUNT_FACTS_SYNC_ENABLED") != "true":
        print(json.dumps({"ok": True, "status": "skipped_disabled"}))
        return 0

    sync_url = os.environ.get("ACCOUNT_FACTS_SYNC_URL", "").strip()
    sync_token = os.environ.get("ACCOUNT_FACTS_SYNC_TOKEN", "").strip()
    target_id = os.environ.get("ACCOUNT_HISTORY_TARGET_ID", "").strip()
    source_binding_id = os.environ.get("ACCOUNT_HISTORY_EXPECTED_SOURCE_BINDING_ID", "").strip()
    account_scope = (
        os.environ.get("ACCOUNT_HISTORY_ACCOUNT_SCOPE")
        or os.environ.get("RUNTIME_HEARTBEAT_ACCOUNT_SCOPE")
        or ""
    ).strip().upper()
    if not (sync_url and sync_token and target_id and source_binding_id and account_scope):
        print(json.dumps({"ok": False, "status": "missing_sync_config"}))
        return 1

    token_uri = os.environ.get("LONGBRIDGE_OAUTH_TOKEN_GCS_URI", "").strip()
    if not token_uri and args.service_json_stdin:
        raw_stdin = sys.stdin.read()
        if raw_stdin.strip():
            token_uri = _extract_oauth_gcs_uri(json.loads(raw_stdin))
    if not token_uri:
        print(json.dumps({"ok": True, "status": "skipped_no_oauth_token_uri"}))
        return 0

    token_doc = _read_gcs_json(token_uri)
    access_token = str(token_doc.get("access_token") or "").strip()
    if not access_token:
        print(json.dumps({"ok": False, "status": "missing_access_token"}))
        return 1

    client = OAuth2ReadOnlyTradeContext(None, pinned_access_token=access_token)

    lookback = max(1, min(int(args.lookback_days), 30))
    now_dt = datetime.now(timezone.utc)
    end_date = now_dt.date()
    start_date = end_date - timedelta(days=lookback)
    start_ts = int(datetime(start_date.year, start_date.month, start_date.day, tzinfo=timezone.utc).timestamp())
    end_ts = int(now_dt.timestamp())

    rows = client.cash_flow(start_time=start_ts, end_time=end_ts, size=500, max_pages=20)
    payload = build_longbridge_external_flow_payload(
        rows,
        target_id=target_id,
        source_binding_id=source_binding_id,
        account_scope=account_scope,
        period_start=start_date.isoformat(),
        period_end=end_date.isoformat(),
        default_currency=_DEFAULT_CURRENCY_BY_SCOPE.get(account_scope, "USD"),
    )
    result = publish_longbridge_external_flows(payload, sync_url=sync_url, sync_token=sync_token)
    print(json.dumps({
        "ok": result.get("ok") is True,
        "status": result.get("status"),
        "account_scope": account_scope,
        "period_start": start_date.isoformat(),
        "period_end": end_date.isoformat(),
        "window_count": result.get("window_count"),
        "record_count": result.get("record_count"),
    }))
    return 0 if result.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
