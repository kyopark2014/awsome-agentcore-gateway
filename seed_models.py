#!/usr/bin/env python3
"""Seed / upsert model aliases into the AgentCore Models DynamoDB table.

Usage:
  python3 seed_models.py
  python3 seed_models.py --table agentcore-llm-gateway-models --region us-west-2
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent
DEFAULT_JSON = ROOT / "interceptors" / "default_models.json"
CONFIG = ROOT / "application" / "config.json"


def load_defaults() -> list[dict]:
    return json.loads(DEFAULT_JSON.read_text(encoding="utf-8"))


def resolve_table(cli_table: str | None) -> str:
    if cli_table:
        return cli_table
    env = os.environ.get("MODELS_TABLE", "").strip()
    if env:
        return env
    if CONFIG.exists():
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        if cfg.get("models_table"):
            return str(cfg["models_table"])
    return "agentcore-llm-gateway-models"


def upsert(table: str, region: str, models: list[dict], *, overwrite: bool) -> int:
    ddb = boto3.client("dynamodb", region_name=region)
    now = int(time.time())
    written = 0
    for m in models:
        alias = str(m["alias"]).strip()
        if not alias:
            continue
        if not overwrite:
            existing = ddb.get_item(TableName=table, Key={"alias": {"S": alias}})
            if existing.get("Item"):
                continue
        item = {
            "alias": {"S": alias},
            "provider": {"S": str(m.get("provider") or "BEDROCK")},
            "provider_model_id": {"S": str(m["provider_model_id"])},
            "display_name": {"S": str(m.get("display_name") or alias)},
            "description": {"S": str(m.get("description") or "")},
            "status": {"S": "ACTIVE"},
            "input_price_per_1k": {"N": str(float(m.get("input_price_per_1k") or 0))},
            "output_price_per_1k": {"N": str(float(m.get("output_price_per_1k") or 0))},
            "cache_creation_5m_price_per_1k": {
                "N": str(float(m.get("cache_creation_5m_price_per_1k") or 0))
            },
            "cache_creation_1h_price_per_1k": {
                "N": str(float(m.get("cache_creation_1h_price_per_1k") or 0))
            },
            "cache_read_price_per_1k": {
                "N": str(float(m.get("cache_read_price_per_1k") or 0))
            },
            "updated_at": {"N": str(now)},
        }
        ddb.put_item(TableName=table, Item=item)
        written += 1
        print(f"  ✓ {alias} → {m['provider_model_id']}")
    return written


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--table", default=None)
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    p.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing aliases (default: skip if present)",
    )
    args = p.parse_args()
    table = resolve_table(args.table)
    models = load_defaults()
    print(f"Seeding {len(models)} models into {table} ({args.region})")
    n = upsert(table, args.region, models, overwrite=args.overwrite)
    print(f"Done — wrote {n} rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
