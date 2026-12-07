import base64
import json
import os
import time
from datetime import datetime, timezone

import boto3

ddb = boto3.client("dynamodb")
TABLE = os.environ["SPEND_TABLE"]
CONTEXT_TABLE = os.environ["CONTEXT_TABLE"]
USAGE_TABLE = os.environ.get("USAGE_TABLE", "")
MODELS_TABLE = os.environ.get("MODELS_TABLE", "").strip()
PRICES = json.loads(os.environ.get("PRICE_TABLE") or "{}")
COMPONENT = "usage-record"
_MODELS_PRICE_CACHE = {"expires": 0.0, "prices": {}}
# Asia/Seoul by default for period bucketing (dashboard KST months).
try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo(os.environ.get("ROLLOVER_TIMEZONE", "Asia/Seoul"))
except Exception:
    _TZ = timezone.utc

def log(event, level="info", **fields):
    """Structured JSON log. See budget-check Lambda for the schema convention."""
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

def _fetch_context(req_id):
    # RESPONSE interceptor cannot see request headers for HTTP/inference
    # targets, so the REQUEST interceptor stashes (user, team, api_path, model)
    # keyed by REQUEST_ID. Read it back here.
    if not req_id:
        return "unknown", "default", "", "", ""
    try:
        r = ddb.get_item(TableName=CONTEXT_TABLE, Key={"request_id": {"S": req_id}})
        item = r.get("Item") or {}
        return (
            item.get("user", {}).get("S", "unknown"),
            item.get("team", {}).get("S", "default"),
            item.get("api_path", {}).get("S", ""),
            item.get("model_alias", {}).get("S", ""),
            item.get("provider_model", {}).get("S", ""),
        )
    except Exception as e:
        log("ctx_fetch_failed", level="warn", request_id=req_id, error=str(e))
        return "unknown", "default", "", "", ""


def _load_model_prices():
    """alias → price dict from MODELS_TABLE (60s cache), merged over PRICE_TABLE."""
    now = time.time()
    if _MODELS_PRICE_CACHE["expires"] > now and _MODELS_PRICE_CACHE["prices"]:
        return _MODELS_PRICE_CACHE["prices"]
    prices = dict(PRICES)
    if MODELS_TABLE:
        try:
            start = None
            while True:
                kwargs = {"TableName": MODELS_TABLE}
                if start:
                    kwargs["ExclusiveStartKey"] = start
                page = ddb.scan(**kwargs)
                for item in page.get("Items") or []:
                    alias = (item.get("alias") or {}).get("S")
                    if not alias:
                        continue
                    if (item.get("status") or {}).get("S", "ACTIVE") != "ACTIVE":
                        continue
                    pmid = (item.get("provider_model_id") or {}).get("S") or ""
                    entry = {
                        "in": float((item.get("input_price_per_1k") or {}).get("N") or 0),
                        "out": float((item.get("output_price_per_1k") or {}).get("N") or 0),
                        "input": float((item.get("input_price_per_1k") or {}).get("N") or 0),
                        "output": float((item.get("output_price_per_1k") or {}).get("N") or 0),
                        "cache_read": float((item.get("cache_read_price_per_1k") or {}).get("N") or 0),
                        "cache_write_5m": float(
                            (item.get("cache_creation_5m_price_per_1k") or {}).get("N") or 0
                        ),
                        "cache_write_1h": float(
                            (item.get("cache_creation_1h_price_per_1k") or {}).get("N") or 0
                        ),
                    }
                    prices[alias] = entry
                    if pmid:
                        prices[pmid] = entry
                        if "/" in pmid:
                            prices[pmid.split("/", 1)[1]] = entry
                start = page.get("LastEvaluatedKey")
                if not start:
                    break
        except Exception as e:
            log("models_price_scan_failed", level="warn", error=str(e))
    _MODELS_PRICE_CACHE["prices"] = prices
    _MODELS_PRICE_CACHE["expires"] = now + 60
    return prices

def _extract_usage(body):
    """Return (uncached_in, out, cache_read, cache_write_5m, cache_write_1h).
    Handles both usage shapes we see in the wild:

    Anthropic Messages:
        {"input_tokens": N,               # already excludes cached reads+writes
         "output_tokens": M,
         "cache_read_input_tokens": R,
         "cache_creation_input_tokens": W,  # total writes this turn
         "cache_creation": {"ephemeral_5m_input_tokens": ..., "ephemeral_1h_input_tokens": ...}}

    OpenAI Responses / Chat Completions:
        {"prompt_tokens": P,             # INCLUDES cached_tokens
         "completion_tokens": M,
         "prompt_tokens_details": {"cached_tokens": R}}
      # OpenAI has no user-facing cache-write concept — cache_write_* = 0.

    Callers get already-decomposed counts so _cost() just multiplies."""
    u = (body or {}).get("usage") or {}
    if not u:
        return 0, 0, 0, 0, 0

    # Anthropic: input_tokens is the uncached portion; caches are separate fields.
    if "input_tokens" in u:
        in_tok = int(u.get("input_tokens") or 0)
        out_tok = int(u.get("output_tokens") or 0)
        cache_read = int(u.get("cache_read_input_tokens") or 0)
        # Prefer the 5m/1h breakdown when present; fall back to lumped total.
        cc = u.get("cache_creation") or {}
        cw_5m = int(cc.get("ephemeral_5m_input_tokens") or 0)
        cw_1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
        if not (cw_5m or cw_1h):
            # Fall back: whole cache_creation_input_tokens counts as 5m.
            cw_5m = int(u.get("cache_creation_input_tokens") or 0)
        return in_tok, out_tok, cache_read, cw_5m, cw_1h

    # OpenAI: cached_tokens is a subset of prompt_tokens — subtract to get uncached.
    if "prompt_tokens" in u:
        prompt = int(u.get("prompt_tokens") or 0)
        out_tok = int(u.get("completion_tokens") or 0)
        cache_read = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        uncached = max(prompt - cache_read, 0)
        return uncached, out_tok, cache_read, 0, 0

    return 0, 0, 0, 0, 0

def _normalize_model(m):
    if not m:
        return "unknown"
    # Strip target prefix: "bedrock-mantle/openai.gpt-5.5" -> "openai.gpt-5.5"
    if "/" in m:
        m = m.split("/", 1)[1]
    # Add provider prefix when bare: "gpt-4o-mini" -> "openai.gpt-4o-mini"
    if "." not in m:
        if m.startswith("gpt-") or m.startswith("o"):
            m = f"openai.{m}"
        elif m.startswith("claude"):
            m = f"anthropic.{m}"
    return m

def _cost(model, in_tok, out_tok, cache_read, cache_write_5m, cache_write_1h, prices=None):
    """Sum: uncached_in * in + out * out + cache_read * cache_read
          + cache_write_5m * cache_write_5m + cache_write_1h * cache_write_1h.
    Accepts both PRICE_TABLE keys (in/out) and Models-table keys (input/output)."""
    table = prices if prices is not None else PRICES
    p = table.get(model) or {}
    if not p:
        return 0.0
    rate_in = p.get("in", p.get("input", 0.0))
    rate_out = p.get("out", p.get("output", 0.0))
    return (
        (in_tok           / 1000.0) * float(rate_in or 0.0) +
        (out_tok          / 1000.0) * float(rate_out or 0.0) +
        (cache_read       / 1000.0) * float(p.get("cache_read", 0.0) or 0.0) +
        (cache_write_5m   / 1000.0) * float(p.get("cache_write_5m", 0.0) or 0.0) +
        (cache_write_1h   / 1000.0) * float(p.get("cache_write_1h", 0.0) or 0.0)
    )

def _emf(user, team, model, api_path, in_tok, out_tok, cache_read, cache_write_5m, cache_write_1h, cost):
    # Embedded Metric Format — no PutMetricData call needed when printed.
    # Cache token counts are 0 for non-cache-aware models; that's fine — CloudWatch
    # still accepts the metric points, they just always plot as zero.
    path_dim = api_path or "unknown"
    print(json.dumps({
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": "AgentCore/InferenceUsage",
                "Dimensions": [["User", "ApiPath", "Model"]],
                "Metrics": [
                    {"Name": "InputTokens",       "Unit": "Count"},
                    {"Name": "OutputTokens",      "Unit": "Count"},
                    {"Name": "CacheReadTokens",   "Unit": "Count"},
                    {"Name": "CacheWrite5mTokens","Unit": "Count"},
                    {"Name": "CacheWrite1hTokens","Unit": "Count"},
                    {"Name": "EstimatedCostUSD",  "Unit": "None"},
                ],
            }],
        },
        "User": user, "Team": team, "ApiPath": path_dim, "Model": model,
        "InputTokens": in_tok, "OutputTokens": out_tok,
        "CacheReadTokens": cache_read,
        "CacheWrite5mTokens": cache_write_5m,
        "CacheWrite1hTokens": cache_write_1h,
        "EstimatedCostUSD": cost,
    }))


def _write_usage_event(user, api_path, model, in_tok, out_tok, cache_read,
                       cache_write_5m, cache_write_1h, cost, req_id,
                       status_code=200, latency_ms=0.0, detail=""):
    """Append one usage fact for D1 dashboard / monitoring (user × api_path × model)."""
    if not USAGE_TABLE or user == "unknown":
        return False
    now = datetime.now(_TZ)
    iso = now.isoformat(timespec="milliseconds")
    period = now.strftime("%Y-%m")
    day = now.strftime("%Y-%m-%d")
    sk = f"TS#{iso}#{req_id or 'noreqid'}"
    total_tokens = in_tok + out_tok + cache_read + cache_write_5m + cache_write_1h
    ok = 1 if int(status_code or 0) < 400 else 0
    item = {
        "pk": {"S": f"USER#{user}"},
        "sk": {"S": sk},
        "user_id": {"S": user},
        "period": {"S": period},
        "date": {"S": day},
        "api_path": {"S": api_path or "unknown"},
        "model": {"S": model or "unknown"},
        "input_tokens": {"N": str(in_tok)},
        "output_tokens": {"N": str(out_tok)},
        "cache_read_tokens": {"N": str(cache_read)},
        "cache_write_5m_tokens": {"N": str(cache_write_5m)},
        "cache_write_1h_tokens": {"N": str(cache_write_1h)},
        "total_tokens": {"N": str(total_tokens)},
        "cost_usd": {"N": f"{cost:.8f}"},
        "request_id": {"S": req_id or ""},
        "created_at": {"N": str(int(time.time()))},
        "status_code": {"N": str(int(status_code or 0))},
        "ok": {"N": str(ok)},
        "latency_ms": {"N": f"{float(latency_ms):.2f}"},
    }
    if detail:
        item["detail"] = {"S": str(detail)[:500]}
    try:
        ddb.put_item(TableName=USAGE_TABLE, Item=item)
        return True
    except Exception as e:
        log("usage_put_failed", level="error", user=user, request_id=req_id, error=str(e))
        return False

def _bump_spend(user, cost):
    # Schema v2: one row per user, both counters as attrs on that row.
    # DDB's ADD creates attrs on first use, so no init step needed.
    # daily_spend_usd + monthly_spend_usd are reset by the rollover Lambda
    # (see cloudformation/rollover-lambda.yaml). Missing == 0.
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"USER#{user}"}},
        UpdateExpression="ADD daily_spend_usd :c, monthly_spend_usd :c SET updated_at = :ts",
        ExpressionAttributeValues={
            ":c":  {"N": f"{cost}"},
            ":ts": {"N": f"{int(time.time())}"},
        },
    )

# RESPONSE interceptor for HTTP/inference targets:
#   passthrough -> {"http": {}}   (gateway uses original response)
# We never modify the body; usage is recorded out-of-band via EMF + DDB.
PASS = {"interceptorOutputVersion": "1.0", "http": {}}

def _decode_body(body, content_type=""):
    """Decode gateway response body into a dict carrying `model` and `usage`.

    Non-streaming (application/json): base64 -> JSON object.
    Streaming (text/event-stream): the gateway buffers the whole SSE stream and
    hands it to us as one base64 blob. We parse SSE events, walk from the tail
    to find the terminal event that carries `usage`, and return that JSON. Works
    for OpenAI Responses (`response.completed`), OpenAI Chat Completions
    (final chunk with `usage`), and Anthropic Messages (`message_delta` +
    `message_stop`) formats.
    """
    if isinstance(body, dict):
        return body
    if not body:
        return {}

    try:
        raw = base64.b64decode(body).decode("utf-8", errors="replace")
    except Exception as e:
        log("body_b64_decode_failed", level="error", error=str(e))
        return {}

    is_sse = "event-stream" in (content_type or "") or raw.lstrip().startswith("data:") or raw.lstrip().startswith("event:")

    if not is_sse:
        try:
            return json.loads(raw)
        except Exception as e:
            log("body_json_parse_failed", level="error", error=str(e), body_head=raw[:80])
            return {}

    # Parse SSE. Walk events; keep the last one that carries usage — that's the
    # terminal event for both OpenAI Responses (`response.completed`) and
    # Anthropic Messages streaming (`message_delta`).
    merged = {}
    model_seen = None
    for chunk in raw.split("\n\n"):
        data_lines = [ln[5:].lstrip() for ln in chunk.split("\n") if ln.startswith("data:")]
        if not data_lines:
            continue
        payload = "\n".join(data_lines).strip()
        if payload in ("[DONE]", ""):
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue

        # OpenAI Responses: {"response": {..., "usage": {...}}}
        inner_resp = obj.get("response") if isinstance(obj, dict) else None
        if isinstance(inner_resp, dict) and inner_resp.get("usage"):
            merged = inner_resp
            continue

        # OpenAI Chat Completions streaming: {"usage": {...}} on final chunk
        # Anthropic Messages `message_delta`: {"usage": {"output_tokens": ...}}
        # Anthropic `message_start`: {"message": {"usage": {"input_tokens": ...}}}
        if isinstance(obj, dict):
            if obj.get("usage") and isinstance(obj["usage"], dict):
                merged.setdefault("usage", {}).update(obj["usage"])
            msg = obj.get("message")
            if isinstance(msg, dict):
                if msg.get("usage"):
                    merged.setdefault("usage", {}).update(msg["usage"])
                if msg.get("model"):
                    model_seen = msg["model"]
            if obj.get("model"):
                model_seen = obj["model"]

    if model_seen and not merged.get("model"):
        merged["model"] = model_seen
    return merged

def lambda_handler(event, context):
    t0 = time.perf_counter()
    data = event.get("http") or {}
    resp = data.get("gatewayResponse") or {}
    status = resp.get("statusCode", 200)
    req_id = _request_id(context)

    latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    if status >= 400:
        err_head = ""
        try:
            raw = resp.get("body") or ""
            if isinstance(raw, str) and raw:
                err_head = base64.b64decode(raw).decode("utf-8", errors="replace")[:300]
        except Exception:
            err_head = ""
        user, team, api_path, model_alias, provider_model = "unknown", "default", "", "", ""
        try:
            user, team, api_path, model_alias, provider_model = _fetch_context(req_id)
        except Exception:
            pass
        model = model_alias or _normalize_model(provider_model) or "unknown"
        _write_usage_event(
            user, api_path, model, 0, 0, 0, 0, 0, 0.0, req_id,
            status_code=status, latency_ms=latency_ms, detail=err_head or f"HTTP {status}",
        )
        log(
            "upstream_error",
            level="warn",
            request_id=req_id,
            user=user,
            api_path=api_path,
            model=model,
            status_code=status,
            body_head=err_head or None,
            latency_ms=latency_ms,
        )
        return PASS

    try:
        user, team, api_path, model_alias, provider_model = _fetch_context(req_id)
        content_type = (resp.get("contentType") or resp.get("headers", {}).get("content-type") or "") if isinstance(resp.get("headers"), dict) else (resp.get("contentType") or "")
        is_streaming = "event-stream" in (content_type or "")
        resp_body = _decode_body(resp.get("body"), content_type)

        prices = _load_model_prices()
        # Prefer operator alias for ledger dimensions / pricing.
        model = model_alias or _normalize_model(resp_body.get("model") or provider_model)
        in_tok, out_tok, cache_read, cache_write_5m, cache_write_1h = _extract_usage(resp_body)
        total_in = in_tok + cache_read + cache_write_5m + cache_write_1h
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)

        if total_in == 0 and out_tok == 0:
            # Still record a zero-token success for monitoring continuity.
            _write_usage_event(
                user, api_path, model or "unknown", 0, 0, 0, 0, 0, 0.0, req_id,
                status_code=status, latency_ms=latency_ms, detail="no_usage",
            )
            log("no_usage_found", level="info", request_id=req_id, user=user, team=team,
                api_path=api_path, model=model, streaming=is_streaming, status_code=status,
                latency_ms=latency_ms)
            return PASS

        cost = _cost(
            model, in_tok, out_tok, cache_read, cache_write_5m, cache_write_1h,
            prices=prices,
        )
        priced = model in prices

        # Bump spend FIRST (durable ledger), then emit EMF. If DDB
        # fails, emit a bump_failed log with the full snapshot so ops
        # can reconcile the missed charge from logs — otherwise the
        # user gets a free inference (billing leak).
        bumped = False
        if cost > 0 and user != "unknown":
            try:
                _bump_spend(user, cost)
                bumped = True
            except Exception as e:
                log("bump_failed", level="error",
                    request_id=req_id, user=user, team=team, api_path=api_path,
                    model=model,
                    input_tokens=in_tok, output_tokens=out_tok,
                    cache_read_tokens=cache_read,
                    cache_write_5m_tokens=cache_write_5m,
                    cache_write_1h_tokens=cache_write_1h,
                    cost_usd=round(cost, 6), error=str(e))

        usage_written = _write_usage_event(
            user, api_path, model, in_tok, out_tok, cache_read,
            cache_write_5m, cache_write_1h, cost, req_id,
            status_code=status, latency_ms=latency_ms,
        )

        _emf(user, team, model, api_path, in_tok, out_tok, cache_read,
             cache_write_5m, cache_write_1h, cost)

        log("usage_recorded",
            request_id=req_id, user=user, team=team, api_path=api_path, model=model,
            input_tokens=in_tok, output_tokens=out_tok,
            cache_read_tokens=cache_read,
            cache_write_5m_tokens=cache_write_5m,
            cache_write_1h_tokens=cache_write_1h,
            cost_usd=round(cost, 6), priced=priced, spend_recorded=bumped,
            usage_recorded=usage_written,
            streaming=is_streaming, status_code=status,
            latency_ms=latency_ms)
    except Exception as e:
        log("record_failed", level="error", request_id=req_id, error=str(e),
            latency_ms=round((time.perf_counter() - t0) * 1000, 2))

    return PASS

