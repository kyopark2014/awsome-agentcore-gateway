#!/usr/bin/env python3
"""
E2E smoke test for AgentCore Gateway + Interceptor + DDB.

Goal:
  1) Obtain OIDC access token (auth-helper/oidc-token.py)
  2) Call inference endpoint once (/v1/messages or /v1/responses)
  3) Verify DynamoDB SpendTable + UsageTable got updated

This script does NOT require a full admin-dashboard runtime; it only
checks the billing/ledger side effects that the ECS D1 dashboard reads.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import boto3


def _read_config(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f) or {}


def _jwt_payload_no_verify(jwt: str) -> dict[str, Any]:
    parts = jwt.split(".")
    if len(parts) < 2:
        return {}
    payload_b64 = parts[1]
    payload_b64 += "=" * (-len(payload_b64) % 4)
    raw = base64.urlsafe_b64decode(payload_b64)
    return json.loads(raw)


def _get_env_or_fail(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise RuntimeError(f"Missing required env var: {name}")
    return v


def _get_access_token() -> str:
    """
    Uses auth-helper/oidc-token.py.

    Note: If refresh cache is missing/expired, the helper may open a browser
    for PKCE flow. In that case you must complete the login manually.
    """

    helper = os.path.join(os.path.dirname(__file__), "..", "auth-helper", "oidc-token.py")
    helper = os.path.abspath(helper)
    cmd = [sys.executable, helper]
    token = subprocess.check_output(cmd, text=True).strip()
    if not token or len(token.split(".")) != 3:
        # We expect an access token (JWT) for AgentCore CUSTOM_JWT.
        raise RuntimeError("auth-helper returned an unexpected token format.")
    return token


def _pick_test_model_and_path(price_table_json: str) -> Tuple[str, str]:
    """
    Returns (model_for_request, path_suffix).

    Interceptor side normalizes model by:
      - stripping "/" prefix (target/model)
      - if '.' missing, it prefixes openai./anthropic. based on the bare name

    For better compatibility with connector expectations we send the "bare"
    model (strip provider prefix) but still ensure it matches PriceTable via
    interceptor normalization.
    """
    price_table = json.loads(price_table_json or "{}")
    keys = list(price_table.keys())
    if not keys:
        raise RuntimeError("PRICE_TABLE_JSON is empty; cannot pick a test model.")

    first = keys[0]
    if first.startswith("anthropic."):
        bare = first.split(".", 1)[1]
        return bare, "/v1/messages"
    if first.startswith("openai."):
        bare = first.split(".", 1)[1]
        return bare, "/v1/responses"

    # Fallback: operator must override via TEST_PATH/TEST_MODEL.
    raise RuntimeError(
        "Cannot infer smoke-test request path from PRICE_TABLE_JSON key. "
        "Set TEST_MODEL and TEST_PATH explicitly."
    )


def _ddb_num(item: dict[str, Any], attr: str, default: float = 0.0) -> float:
    v = item.get(attr)
    if not v:
        return default
    try:
        return float(v.get("N", default))
    except Exception:
        return default


def _get_spend_snapshot(ddb: Any, spend_table: str, user: str) -> dict[str, float]:
    resp = ddb.get_item(
        TableName=spend_table, Key={"pk": {"S": f"USER#{user}"}}
    )
    item = resp.get("Item") or {}
    return {
        "daily_spend_usd": _ddb_num(item, "daily_spend_usd", 0.0),
        "monthly_spend_usd": _ddb_num(item, "monthly_spend_usd", 0.0),
        "daily_cap_usd": _ddb_num(item, "daily_cap_usd", 0.0),
        "monthly_cap_usd": _ddb_num(item, "monthly_cap_usd", 0.0),
    }


def _get_latest_usage(ddb: Any, usage_table: str, user: str) -> Optional[dict[str, Any]]:
    resp = ddb.query(
        TableName=usage_table,
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": f"USER#{user}"}},
        Limit=1,
        ScanIndexForward=False,
        ProjectionExpression="sk, created_at, cost_usd, api_path, model, input_tokens, output_tokens",
    )
    items = resp.get("Items") or []
    if not items:
        return None
    return items[0]


def _inference_call(
    inference_base_url: str,
    path: str,
    token: str,
    model_for_request: str,
    timeout_s: int = 60,
) -> tuple[int, str]:
    url = inference_base_url.rstrip("/") + path
    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    # Keep payload minimal — we only need usage side effects.
    if path == "/v1/messages":
        headers["anthropic-version"] = "bedrock-2023-05-31"
        body = {
            "model": model_for_request,
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "Say 'ok' in one short sentence."}],
        }
    elif path == "/v1/responses":
        body = {
            "model": model_for_request,
            "input": "Say 'ok' in one short sentence.",
            "max_output_tokens": 8,
        }
    else:
        raise RuntimeError(f"Unsupported TEST_PATH for smoke test: {path}")

    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = resp.status
            text = resp.read().decode("utf-8", errors="replace")
            return status, text
    except urllib.error.HTTPError as e:
        status = e.code
        text = e.read().decode("utf-8", errors="replace") if hasattr(e, "read") else str(e)
        return status, text


@dataclass(frozen=True)
class SmokeResult:
    ok: bool
    inference_status: int
    used_model: str
    used_path: str
    before_spend: dict[str, float]
    after_spend: dict[str, float]
    before_usage_created_at: Optional[int]
    after_usage_created_at: Optional[int]
    response_preview: str
    error: Optional[str] = None


def main() -> int:
    try:
        config_path = os.environ.get("CONFIG_PATH", "application/config.json")
        config = _read_config(config_path)
        inference_base_url = config["inference_base_url"]
        spend_table = config["spend_table"]
        usage_table = config.get("usage_table") or ""
        if not spend_table:
            raise RuntimeError("config.json missing spend_table")
        if not usage_table:
            raise RuntimeError("config.json missing usage_table")

        region = os.environ.get("AWS_REGION", "").strip()
        if not region:
            region = os.environ.get("AWS_DEFAULT_REGION", "").strip()
        if not region:
            raise RuntimeError("Missing AWS_REGION/AWS_DEFAULT_REGION")

        price_table_json = os.environ.get("PRICE_TABLE_JSON", "").strip()
        if not price_table_json:
            raise RuntimeError(
                "Missing PRICE_TABLE_JSON. This script needs it to pick a priced model "
                "(otherwise the interceptor will reject/charge cost=$0)."
            )

        # Decide which request to send.
        forced_model = os.environ.get("TEST_MODEL", "").strip()
        forced_path = os.environ.get("TEST_PATH", "").strip()

        if forced_model and forced_path:
            model_for_request = forced_model
            path = forced_path
        else:
            model_for_request, path = _pick_test_model_and_path(price_table_json)

        # Acquire token + derive user id for DDB key.
        token = _get_access_token()
        payload = _jwt_payload_no_verify(token)

        user_claim = (config.get("user_claim") or os.environ.get("USER_CLAIM") or "sub").strip()
        # Mirrors request_interceptor's fallback chain (best-effort for smoke testing).
        user = (
            payload.get(user_claim)
            or payload.get("email")
            or payload.get("username")
            or payload.get("preferred_username")
            or payload.get("sub")
            or payload.get("client_id")
        )
        if not user:
            raise RuntimeError("Cannot derive user id from access token claims.")
        user = str(user)

        ddb = boto3.client("dynamodb", region_name=region)
        before_spend = _get_spend_snapshot(ddb, spend_table, user)
        before_usage = _get_latest_usage(ddb, usage_table, user)
        before_created_at = None
        if before_usage and before_usage.get("created_at", {}).get("N"):
            before_created_at = int(before_usage["created_at"]["N"])

        timeout_s = int(os.environ.get("SMOKE_TIMEOUT_S", "60"))
        wait_after_call_s = float(os.environ.get("SMOKE_WAIT_AFTER_CALL_S", "3.0"))

        status, resp_text = _inference_call(
            inference_base_url=inference_base_url,
            path=path,
            token=token,
            model_for_request=model_for_request,
            timeout_s=timeout_s,
        )

        # Give RESPONSE interceptor + DDB writes a moment.
        time.sleep(wait_after_call_s)

        after_spend = _get_spend_snapshot(ddb, spend_table, user)
        after_usage = _get_latest_usage(ddb, usage_table, user)
        after_created_at = None
        if after_usage and after_usage.get("created_at", {}).get("N"):
            after_created_at = int(after_usage["created_at"]["N"])

        daily_delta = after_spend["daily_spend_usd"] - before_spend["daily_spend_usd"]
        if daily_delta <= 0.0:
            raise RuntimeError(
                "SpendTable did not increase. Likely causes: "
                "PRICE_TABLE_JSON missing the model key, or enforcement denied the request."
            )

        if usage_table and before_created_at is not None and after_created_at is not None:
            if after_created_at <= before_created_at:
                raise RuntimeError("UsageTable did not get a new item after the call.")

        preview = resp_text[:300].replace("\n", " ")
        res = SmokeResult(
            ok=True,
            inference_status=status,
            used_model=model_for_request,
            used_path=path,
            before_spend=before_spend,
            after_spend=after_spend,
            before_usage_created_at=before_created_at,
            after_usage_created_at=after_created_at,
            response_preview=preview,
        )

        print(json.dumps(res.__dict__, indent=2))
        return 0

    except Exception as e:
        # Always print a compact error for CI-like logs.
        err = {"ok": False, "error": str(e)}
        print(json.dumps(err, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

