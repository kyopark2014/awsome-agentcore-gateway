"""Rollover Lambda.

Invoked by two EventBridge Scheduler rules — one at local-midnight daily,
one at local-midnight on the 1st of the month. Payload: {"period": "daily"}
or {"period": "monthly"}.

For each user in SpendTable:
  1. Read the current *_spend_usd counter.
  2. Write {period, date, user, spend_usd, cap_usd} to S3.
  3. Atomically subtract the archived amount from the counter — preserves
     any concurrent RESPONSE-side increments. Skip if idempotency marker
     (last_*_rollover_ts) is newer than the invocation window (this run
     already happened).
"""

import base64  # noqa: F401 (unused, kept for symmetry with interceptor style)
import gzip
import io
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal

import boto3

TABLE = os.environ["SPEND_TABLE"]
BUCKET = os.environ["ARCHIVE_BUCKET"]
ROLLOVER_TZ = os.environ.get("ROLLOVER_TIMEZONE", "Etc/UTC")

ddb = boto3.client("dynamodb")
s3 = boto3.client("s3")

COMPONENT = "rollover"

def log(event, level="info", **fields):
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "level": level,
        "component": COMPONENT,
        "event": event,
    }
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    print(json.dumps(rec, default=str))

def _local_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(ROLLOVER_TZ))
    except Exception as e:
        log("timezone_fallback", level="warn",
            configured_tz=ROLLOVER_TZ, error=str(e))
        return datetime.now(timezone.utc)

def _period_key(period, now):
    # For "daily" this key names YESTERDAY's date (the one we're archiving).
    # For "monthly" it names the month we just closed.
    from datetime import timedelta
    if period == "daily":
        yday = now - timedelta(days=1)
        return yday.strftime("%Y-%m-%d")
    else:
        # Monthly runs at 00:00 on the 1st — the month we're archiving is
        # the previous calendar month.
        y, m = now.year, now.month
        if m == 1:
            y, m = y - 1, 12
        else:
            m -= 1
        return f"{y:04d}-{m:02d}"

def _s3_prefix(period, key):
    # Athena-friendly Hive partition layout.
    if period == "daily":
        y, m, d = key.split("-")
        return f"period=daily/year={y}/month={m}/day={d}"
    else:
        y, m = key.split("-")
        return f"period=monthly/year={y}/month={m}"

def _scan_users():
    paginator = ddb.get_paginator("scan")
    # Filter to LIVE rows only (v2 pk pattern USER#<user>). Old-shape rows
    # (composite-key USER#<user>#YYYY-MM) will get filtered out by the
    # attribute check — they don't have daily_spend_usd / monthly_spend_usd.
    for page in paginator.paginate(TableName=TABLE):
        for item in page.get("Items", []):
            pk = item["pk"]["S"]
            if not pk.startswith("USER#") or "#" in pk[5:]:
                continue  # legacy row from v1 schema — skip
            yield item

def _archive_and_reset(item, period, key, run_ts):
    user = item["pk"]["S"].split("#", 1)[1]
    spend_attr = "daily_spend_usd" if period == "daily" else "monthly_spend_usd"
    cap_attr   = "daily_cap_usd"   if period == "daily" else "monthly_cap_usd"
    # Idempotency: track the *period key* we last archived (e.g. "2026-07-11"
    # or "2026-07"), not a wallclock timestamp. A retry within the same
    # period sees the same key and skips; a legitimate next-period run
    # sees a different key and proceeds. Ts marker kept for observability.
    period_attr = "last_daily_period" if period == "daily" else "last_monthly_period"
    ts_attr     = "last_daily_rollover_ts" if period == "daily" else "last_monthly_rollover_ts"

    spent = float(item.get(spend_attr, {}).get("N", "0"))
    cap = item.get(cap_attr, {}).get("N")
    cap = float(cap) if cap is not None else None
    last_period = item.get(period_attr, {}).get("S", "")

    if last_period == key:
        return None

    record = {
        "period": period,
        "date": key,
        "user": user,
        "spend_usd": round(spent, 6),
        "cap_usd": cap,
        "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }

    if spent == 0.0:
        # No-spend users don't need an S3 record, but we DO need to bump the
        # marker so a retry within the same period doesn't re-scan them.
        ddb.update_item(
            TableName=TABLE,
            Key={"pk": {"S": item["pk"]["S"]}},
            UpdateExpression=f"SET {period_attr} = :k, {ts_attr} = :ts",
            ExpressionAttributeValues={
                ":k":  {"S": key},
                ":ts": {"N": str(run_ts)},
            },
        )
        return record

    # Subtract-what-we-archived (not blind zero) — preserves any in-flight
    # RESPONSE-side increments that landed between the read and the write.
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": item["pk"]["S"]}},
        UpdateExpression=(
            f"ADD {spend_attr} :neg_archived "
            f"SET {period_attr} = :k, {ts_attr} = :ts, updated_at = :ts"
        ),
        ExpressionAttributeValues={
            ":neg_archived": {"N": str(-spent)},
            ":k":  {"S": key},
            ":ts": {"N": str(run_ts)},
        },
    )
    return record

def lambda_handler(event, context):
    t0 = time.perf_counter()
    period = (event or {}).get("period")
    if period not in ("daily", "monthly"):
        log("bad_input", level="error", event=event)
        raise ValueError(f"period must be 'daily' or 'monthly', got {period!r}")

    now = _local_now()
    key = _period_key(period, now)
    run_ts = int(time.time())

    records = []
    scanned = 0
    archived = 0
    for item in _scan_users():
        scanned += 1
        try:
            rec = _archive_and_reset(item, period, key, run_ts)
        except Exception as e:
            log("user_rollover_failed", level="error",
                user=item.get("pk", {}).get("S"), error=str(e))
            continue
        if rec:
            records.append(rec)
            archived += 1

    # Write archive (JSONL, gzipped) if anything to archive.
    s3_key = None
    if records:
        s3_key = f"{_s3_prefix(period, key)}/users-{run_ts}.jsonl.gz"
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="w") as gz:
            for r in records:
                gz.write((json.dumps(r) + "\n").encode())
        s3.put_object(
            Bucket=BUCKET,
            Key=s3_key,
            Body=buf.getvalue(),
            ContentType="application/x-ndjson",
            ContentEncoding="gzip",
        )

    log("rollover_complete",
        period=period, archive_date=key,
        users_scanned=scanned, users_archived=archived,
        s3_key=s3_key,
        duration_ms=round((time.perf_counter() - t0) * 1000, 2))
    return {"period": period, "archived": archived, "s3_key": s3_key}

