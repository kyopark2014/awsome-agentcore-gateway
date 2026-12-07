# Inference-target envelope (verified live 2026-06-24 on agentcore-control 1.43.36):
#   event = {
#     "interceptorInputVersion": "1.0",
#     "http": {
#       "gatewayRequest":  {"path": "/v1/...", "httpMethod": "POST",
#                           "headers": {...}, "body": "<base64-str>"},
#       "gatewayResponse": null,
#     },
#   }
# Body is base64-encoded; pass-through must echo the same string back unchanged.
import base64
import json
import os
import time
from datetime import datetime, timezone

import boto3

ddb = boto3.client("dynamodb")
TABLE = os.environ["SPEND_TABLE"]
CONTEXT_TABLE = os.environ["CONTEXT_TABLE"]
MONTHLY_BUDGET_DEFAULT = float(os.environ["MONTHLY_BUDGET_USD"])
DAILY_BUDGET_DEFAULT = float(os.environ["DAILY_BUDGET_USD"])
CLAIM = os.environ["USER_CLAIM"]
ENFORCE = os.environ.get("ENFORCE", "true").lower() == "true"
OVERRIDE_TTL_SECONDS = int(os.environ.get("OVERRIDE_TTL_SECONDS", "60"))
ROLLOVER_TZ = os.environ.get("ROLLOVER_TIMEZONE", "Etc/UTC")
# Allowlist of routable models = keys of PRICE_TABLE. Reject inbound
# requests whose `model` isn't in this set — otherwise an unpriced
# model would spend at cost=$0 and bypass budget enforcement.
try:
    _ALLOWED_MODELS = frozenset(json.loads(os.environ.get("PRICE_TABLE", "{}")).keys())
except Exception:
    _ALLOWED_MODELS = frozenset()
COMPONENT = "budget-check"

# Schema v2 (this file):
#   pk = USER#<user>
#   attrs (all optional): daily_cap_usd, monthly_cap_usd,
#                         daily_spend_usd, monthly_spend_usd, updated_at
# Missing caps → fall back to CFN defaults (MONTHLY_BUDGET_USD / DAILY_BUDGET_USD).
# Missing spend attrs → treat as 0 (fresh user or just-rolled-over).

# In-Lambda cache of a user's full state row — 60s TTL. Trades DDB read cost vs
# how fast admin changes (cap adjustments) propagate.
_STATE_CACHE = {}  # {user: (state_dict, expires_at)}

def log(event, level="info", **fields):
    """Emit a single JSON log line. Fields land as top-level keys in CloudWatch
    so Logs Insights can filter/aggregate directly (`fields user, model | stats sum(cost_usd) by user`)."""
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

def _request_id(context):
    try:
        return (context.client_context.custom or {}).get("REQUEST_ID")
    except Exception:
        return None

def _stash_context(req_id, user, team, api_path=""):
    """Write (user, team, api_path) keyed by REQUEST_ID for the RESPONSE
    interceptor to read back. Returns True on success. If this fails,
    the RESPONSE side falls back to user='unknown' — spend gets
    recorded against nobody. Caller MUST block the request on False
    in enforce mode to avoid silent misattribution."""
    if not req_id:
        return False
    ttl = int(time.time()) + 300  # 5 min — request -> response gap is sub-second
    try:
        item = {
            "request_id": {"S": req_id},
            "user": {"S": user},
            "team": {"S": team},
            "ttl": {"N": str(ttl)},
        }
        if api_path:
            item["api_path"] = {"S": api_path}
        ddb.put_item(TableName=CONTEXT_TABLE, Item=item)
        return True
    except Exception as e:
        log("ctx_stash_failed", level="error", request_id=req_id, user=user, error=str(e))
        return False

def _decode_jwt(token):
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    p = parts[1] + "=" * (-len(parts[1]) % 4)
    return json.loads(base64.urlsafe_b64decode(p))

def _user_id(headers):
    # Fallback chain covers all common OIDC + IdP variations we've seen:
    #   Cognito user access token: `username`, `sub` (uuid), NO `email`
    #   Cognito M2M access token: `client_id`, `sub` (== client_id)
    #   Okta/Auth0/Entra user access tokens: `email` or `preferred_username`, `sub`
    # UserClaim env var lets operators pin one; the ordering here is a safety net.
    auth = (headers or {}).get("authorization") or (headers or {}).get("Authorization") or ""
    if not auth.lower().startswith("bearer "):
        return "unknown", "default"
    claims = _decode_jwt(auth.split(" ", 1)[1])
    return (
        claims.get(CLAIM)
        or claims.get("email")
        or claims.get("username")
        or claims.get("preferred_username")
        or claims.get("cognito:username")
        or claims.get("sub")
        or claims.get("client_id")
        or "unknown",
        claims.get("custom:team") or claims.get("team") or "default",
    )

def _user_pk(user):
    return f"USER#{user}"

def _lookup_state(user):
    """One GetItem. Returns (daily_spend, daily_cap, monthly_spend, monthly_cap).
    Caps fall back to the CFN defaults if the row has no per-user override.
    Spend attrs fall back to 0 if the row doesn't exist yet."""
    now = time.time()
    cached = _STATE_CACHE.get(user)
    if cached and cached[1] > now:
        s = cached[0]
        return (s["daily_spend"], s["daily_cap"],
                s["monthly_spend"], s["monthly_cap"])

    try:
        resp = ddb.get_item(TableName=TABLE, Key={"pk": {"S": _user_pk(user)}})
        item = resp.get("Item") or {}
    except Exception as e:
        log("ddb_get_failed", level="error", user=user, error=str(e))
        if cached:
            # Use stale cache rather than fall back to zero-spend
            s = cached[0]
            return (s["daily_spend"], s["daily_cap"],
                    s["monthly_spend"], s["monthly_cap"])
        return 0.0, DAILY_BUDGET_DEFAULT, 0.0, MONTHLY_BUDGET_DEFAULT

    def _num(attr, default):
        v = item.get(attr, {}).get("N")
        return float(v) if v is not None else default

    state = {
        "daily_spend":   _num("daily_spend_usd", 0.0),
        "daily_cap":     _num("daily_cap_usd",   DAILY_BUDGET_DEFAULT),
        "monthly_spend": _num("monthly_spend_usd", 0.0),
        "monthly_cap":   _num("monthly_cap_usd", MONTHLY_BUDGET_DEFAULT),
    }
    _STATE_CACHE[user] = (state, now + OVERRIDE_TTL_SECONDS)
    return (state["daily_spend"], state["daily_cap"],
            state["monthly_spend"], state["monthly_cap"])

def _next_reset_iso(limit_hit):
    """Best-effort 'when does this cap reset' for the 403 details field.
    Falls back to midnight-UTC (or start-of-next-month UTC) if zoneinfo isn't
    available. Not used for enforcement — purely informational."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(ROLLOVER_TZ)
    except Exception:
        tz = timezone.utc
    now = datetime.now(tz)
    if limit_hit == "daily":
        from datetime import timedelta
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return tomorrow.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    else:
        y, m = now.year, now.month
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1
        next_month = now.replace(year=y, month=m, day=1, hour=0, minute=0, second=0, microsecond=0)
        return next_month.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

# HTTP-target interceptor contract (verified against AWS docs 2026-06-24):
#   REQUEST passthrough  -> {"http": {}}                 # gateway uses original request
#   REQUEST short-circuit -> {"http": {"transformedGatewayResponse":
#       {"statusCode": int, "headers": {...},
#        "body": "<base64>", "contentType": "application/json"}}}
# path/httpMethod are immutable — never include them in output.

def _passthrough():
    return {"interceptorOutputVersion": "1.0", "http": {}}

def _service_unavailable(reason):
    """503 — retriable transient failure. Used when the identity-
    stash write to DDB fails: rather than let the call through and
    misattribute the spend to 'unknown' on the RESPONSE side, block
    here so the client retries and (probably) succeeds next time."""
    body_str = json.dumps({"error": {
        "type": "service_unavailable",
        "code": "IDENTITY_STASH_FAILED",
        "message": f"Temporary error attributing this request. Retry. ({reason})",
    }})
    return {
        "interceptorOutputVersion": "1.0",
        "http": {"transformedGatewayResponse": {
            "statusCode": 503,
            "headers": {"content-type": "application/json", "retry-after": "1"},
            "body": base64.b64encode(body_str.encode()).decode(),
            "contentType": "application/json",
        }},
    }

def _normalize_model(m):
    """Match the RESPONSE Lambda's normalization so REQUEST checks the
    same model IDs that RESPONSE will price against. Strip target
    prefix and add provider prefix on bare names."""
    if not m:
        return None
    if "/" in m:
        m = m.split("/", 1)[1]
    if "." not in m:
        if m.startswith("gpt-") or m.startswith("o"):
            m = f"openai.{m}"
        elif m.startswith("claude"):
            m = f"anthropic.{m}"
    return m

def _extract_model_from_body(b64_body):
    """Best-effort parse of a base64-encoded JSON request body to pull
    the `model` field. Returns (normalized_model_or_None, decode_ok_bool).
    decode_ok=False means we couldn't parse the body at all — caller
    can decide whether to fail open or closed on that."""
    if not b64_body:
        return None, False
    try:
        raw = base64.b64decode(b64_body).decode("utf-8", errors="replace")
        data = json.loads(raw)
    except Exception:
        return None, False
    return _normalize_model(data.get("model")), True

def _reject_bad_model(code, message, model=None):
    """400 — request rejected before it hits the model. Used when
    `model` field is missing or not in PriceTable. Never charge the
    user; log at warn."""
    body_str = json.dumps({"error": {
        "type": "invalid_request_error",
        "code": code,
        "message": message,
        "details": {"model": model} if model else {},
    }})
    return {
        "interceptorOutputVersion": "1.0",
        "http": {"transformedGatewayResponse": {
            "statusCode": 400,
            "headers": {"content-type": "application/json"},
            "body": base64.b64encode(body_str.encode()).decode(),
            "contentType": "application/json",
        }},
    }

def _deny(user, limit_hit, spent, limit_usd):
    # limit_hit ∈ {"daily", "monthly"}. Client-facing message names which cap
    # blocked the request and when it resets. OpenAI-shaped envelope so SDKs
    # and CLIs (Codex, Anthropic SDK) surface it cleanly.
    resets_at = _next_reset_iso(limit_hit)
    friendly = (
        f"{limit_hit.capitalize()} usage budget exceeded — resets at "
        f"{resets_at}. Contact your admin to raise the limit sooner."
    )
    body_str = json.dumps({"error": {
        "type": "budget_exceeded",
        "code": "BUDGET_EXCEEDED",
        "message": friendly,
        "details": {
            "user": user,
            "limit_hit": limit_hit,
            "spent_usd": round(spent, 6),
            "limit_usd": limit_usd,
            "resets_at": resets_at,
        },
    }})
    body_b64 = base64.b64encode(body_str.encode()).decode()
    return {
        "interceptorOutputVersion": "1.0",
        "http": {"transformedGatewayResponse": {
            # 403 (not 429) — Codex retries 429 as transient rate-limits,
            # swallowing our error body. 403 = permanently denied at this
            # identity for the current period.
            "statusCode": 403,
            "headers": {"content-type": "application/json"},
            "body": body_b64,
            "contentType": "application/json",
        }},
    }

def lambda_handler(event, context):
    t0 = time.perf_counter()
    data = event.get("http") or {}
    req = data.get("gatewayRequest", {})
    headers = {k.lower(): v for k, v in (req.get("headers") or {}).items()}
    req_id = _request_id(context)
    path = req.get("path")
    method = req.get("httpMethod")

    user, team = _user_id(headers)
    # Normalize to /v1/... form used in dashboards (strip gateway /inference prefix).
    api_path = path or ""
    if api_path.startswith("/inference"):
        api_path = api_path[len("/inference") :] or "/"
    # Stash identity so the RESPONSE interceptor can find it (gatewayRequest
    # is null in the RESPONSE event for HTTP/inference targets). If this
    # fails and the user is known, block with 503 so the client retries —
    # otherwise RESPONSE would attribute spend to 'unknown' (silent leak).
    stashed = _stash_context(req_id, user, team, api_path=api_path)
    if not stashed and req_id and user != "unknown" and ENFORCE:
        log("budget_check", level="error",
            request_id=req_id, path=path, http_method=method,
            user=user, team=team, outcome="block_stash_failed",
            latency_ms=round((time.perf_counter() - t0) * 1000, 2))
        return _service_unavailable("context stash write failed")

    if user == "unknown":
        log("budget_check", request_id=req_id, path=path, http_method=method,
            user="unknown", outcome="allow_anonymous",
            latency_ms=round((time.perf_counter() - t0) * 1000, 2))
        return _passthrough()

    # Model allowlist check. Skip paths that legitimately have no
    # `model` field in their body: /v1/models (catalog listing) and
    # anything similar. Gateway forwards these as POST regardless of
    # the client's actual HTTP verb, so we can't just check method.
    # Rejecting unknown models on inference paths closes a budget-
    # bypass hole: an unpriced model would compute cost=0 in the
    # RESPONSE Lambda and never move the spend counter, letting a
    # user spend infinitely.
    _CATALOG_PATHS = ("/v1/models",)
    _is_catalog = any((path or "").endswith(p) for p in _CATALOG_PATHS)
    if _ALLOWED_MODELS and not _is_catalog:
        model, ok = _extract_model_from_body(req.get("body"))
        if not ok:
            log("budget_check", level="warn",
                request_id=req_id, path=path, http_method=method,
                user=user, team=team, outcome="block_body_unparseable",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2))
            if ENFORCE:
                return _reject_bad_model(
                    "MODEL_MISSING",
                    "Request body could not be parsed as JSON. Ensure Content-Type "
                    "is application/json and body contains a `model` field.")
        elif not model:
            log("budget_check", level="warn",
                request_id=req_id, path=path, http_method=method,
                user=user, team=team, outcome="block_model_missing",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2))
            if ENFORCE:
                return _reject_bad_model(
                    "MODEL_MISSING",
                    "Request is missing the `model` field. Every inference call "
                    "must specify which model to route to.")
        elif model not in _ALLOWED_MODELS:
            log("budget_check", level="warn",
                request_id=req_id, path=path, http_method=method,
                user=user, team=team, model=model, outcome="block_model_unknown",
                latency_ms=round((time.perf_counter() - t0) * 1000, 2))
            if ENFORCE:
                return _reject_bad_model(
                    "MODEL_NOT_PRICED",
                    f"Model {model!r} is not in the operator's price table. "
                    "Contact your admin to add it before use.",
                    model=model)

    daily_spend, daily_cap, monthly_spend, monthly_cap = _lookup_state(user)

    # Daily check runs first — user hits daily cap before hitting monthly in
    # any month where daily × 30 <= monthly. Order matters only for the
    # "which one wins" log field; both are always evaluated.
    limit_hit = None
    spent = 0.0
    limit = 0.0
    if daily_spend >= daily_cap:
        limit_hit, spent, limit = "daily", daily_spend, daily_cap
    elif monthly_spend >= monthly_cap:
        limit_hit, spent, limit = "monthly", monthly_spend, monthly_cap

    log_common = dict(
        request_id=req_id, path=path, http_method=method,
        user=user, team=team,
        daily_spend_usd=round(daily_spend, 6),  daily_cap_usd=daily_cap,
        monthly_spend_usd=round(monthly_spend, 6), monthly_cap_usd=monthly_cap,
        enforce=ENFORCE,
        latency_ms=round((time.perf_counter() - t0) * 1000, 2),
    )

    if limit_hit and ENFORCE:
        log("budget_check", level="warn",
            outcome=f"block_{limit_hit}", limit_hit=limit_hit,
            **log_common)
        return _deny(user, limit_hit, spent, limit)

    log("budget_check",
        outcome=("allow_over_budget" if limit_hit else "allow"),
        limit_hit=limit_hit,
        **log_common)
    return _passthrough()

