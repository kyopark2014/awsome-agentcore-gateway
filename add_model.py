#!/usr/bin/env python3
"""DynamoDB Models 테이블에 모델 alias 를 등록·조회·활성/비활성합니다.

AgentCore Gateway D1 에서는 Aurora admin-api 대신 `MODELS_TABLE`(DDB)이 SoT 입니다.
REQUEST interceptor 가 ACTIVE alias → provider_model_id 로 재작성하고 가격을 적용합니다.

사용:
  python3 add_model.py --list
  python3 add_model.py claude-sonnet-4-6 \\
    --preset bedrock \\
    --provider-model-id global.anthropic.claude-sonnet-4-6 \\
    --input-price 0.003 --output-price 0.015
  python3 add_model.py gpt-5.4 \\
    --preset bedrock-runtime-openai \\
    --provider-model-id openai.gpt-5.4 \\
    --endpoint-url https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1 \\
    --input-price 0.00125 --output-price 0.01
  python3 add_model.py claude-sonnet-4-6 --activate
  python3 add_model.py claude-sonnet-4-6 --deactivate
  python3 add_model.py claude-sonnet-4-6 --delete

--preset (provider 기본값; AgentCore Inference Target 은 Bedrock connector 중심):
  bedrock                 → BEDROCK
  bedrock-runtime-openai  → BEDROCK_RUNTIME_OPENAI
  mantle-openai           → BEDROCK_MANTLE_OPENAI
  mantle-anthropic        → BEDROCK_MANTLE
  openmodel               → OPENMODEL

설정: application/config.json (또는 GATEWAY_CONFIG)
  models_table / region
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent
TAG = "add_model"

PRESETS: dict[str, str] = {
    "bedrock": "BEDROCK",
    "bedrock-runtime-openai": "BEDROCK_RUNTIME_OPENAI",
    "runtime-openai": "BEDROCK_RUNTIME_OPENAI",
    "gpt-runtime": "BEDROCK_RUNTIME_OPENAI",
    "mantle-openai": "BEDROCK_MANTLE_OPENAI",
    "codex": "BEDROCK_MANTLE_OPENAI",
    "mantle-anthropic": "BEDROCK_MANTLE",
    "mantle": "BEDROCK_MANTLE",
    "openmodel": "OPENMODEL",
}


def log(msg: str) -> None:
    print(f"\033[1;36m[{TAG}]\033[0m {msg}")


def ok(msg: str) -> None:
    print(f"\033[1;32m[{TAG}]\033[0m {msg}")


def err(msg: str) -> None:
    print(f"\033[1;31m[{TAG}:err]\033[0m {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    err(msg)
    raise SystemExit(code)


def load_config() -> dict[str, str]:
    path = Path(
        os.environ.get("GATEWAY_CONFIG") or ROOT / "application" / "config.json"
    ).expanduser()
    if not path.is_file():
        die(f"config 파일이 없습니다: {path}")
    cfg = json.loads(path.read_text())

    def get(*keys: str, default: str = "") -> str:
        for k in keys:
            v = cfg.get(k)
            if v not in (None, ""):
                return str(v)
        return default

    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or get("region", "aws_region", default="us-west-2")
    )
    table = os.environ.get("MODELS_TABLE") or get("models_table")
    inference = get(
        "public_inference_base_url", "inference_base_url", "anthropic_base_url"
    )
    if not table:
        die(f"models_table 이 비어 있습니다. config.json 을 확인하세요: {path}")

    return {
        "config_path": str(path),
        "region": region,
        "models_table": table,
        "inference_base_url": inference.rstrip("/") if inference else "",
    }


def ddb_client(region: str):
    return boto3.client("dynamodb", region_name=region)


def _s(item: dict[str, Any], key: str, default: str = "") -> str:
    v = item.get(key) or {}
    return str(v.get("S") or default)


def _n(item: dict[str, Any], key: str, default: str = "0") -> str:
    v = item.get(key) or {}
    return str(v.get("N") or default)


def apply_preset(name: str, provider: str) -> str:
    key = name.strip().lower()
    if key not in PRESETS:
        die(
            f"알 수 없는 --preset: {name}\n"
            "허용: bedrock | bedrock-runtime-openai | mantle-openai | "
            "mantle-anthropic | openmodel"
        )
    return provider or PRESETS[key]


def scan_models(ddb, table: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"TableName": table}
    while True:
        resp = ddb.scan(**kwargs)
        items.extend(resp.get("Items") or [])
        token = resp.get("LastEvaluatedKey")
        if not token:
            break
        kwargs["ExclusiveStartKey"] = token
    return items


def get_model(ddb, table: str, alias: str) -> dict[str, Any] | None:
    resp = ddb.get_item(TableName=table, Key={"alias": {"S": alias}})
    return resp.get("Item")


def cmd_list(ddb, table: str) -> None:
    log(f"Scan {table}")
    items = scan_models(ddb, table)
    print(f"{'ALIAS':<36} {'STATUS':<10} {'PROVIDER':<24} PROVIDER_MODEL_ID")
    print("-" * 110)
    for m in sorted(items, key=lambda x: _s(x, "alias")):
        print(
            f"{_s(m, 'alias'):<36} "
            f"{_s(m, 'status', 'ACTIVE'):<10} "
            f"{_s(m, 'provider', 'BEDROCK'):<24} "
            f"{_s(m, 'provider_model_id')}"
        )
    print(f"\n총 {len(items)}개")


def cmd_status(ddb, table: str, alias: str, active: bool) -> None:
    item = get_model(ddb, table, alias)
    if not item:
        die(f"alias 가 없습니다: {alias}")
    status = "ACTIVE" if active else "INACTIVE"
    ddb.update_item(
        TableName=table,
        Key={"alias": {"S": alias}},
        UpdateExpression="SET #s = :s, updated_at = :ts",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":s": {"S": status},
            ":ts": {"N": str(int(time.time()))},
        },
    )
    ok(f"alias={alias} status={status}")
    print(f"  provider:          {_s(item, 'provider')}")
    print(f"  provider_model_id: {_s(item, 'provider_model_id')}")


def cmd_delete(ddb, table: str, alias: str) -> None:
    item = get_model(ddb, table, alias)
    if not item:
        die(f"alias 가 없습니다: {alias}")
    ddb.delete_item(TableName=table, Key={"alias": {"S": alias}})
    ok(f"alias={alias} 삭제 완료")


def _price_attr(value: str | float | None, default: str = "0") -> dict[str, str]:
    if value is None or str(value).strip() == "":
        return {"N": default}
    try:
        # DynamoDB Number — keep as normalized decimal string
        return {"N": str(Decimal(str(value)))}
    except Exception:
        die(f"가격 형식이 올바르지 않습니다: {value!r}")


def cmd_create(ddb, table: str, args: argparse.Namespace, cfg: dict[str, str]) -> None:
    provider = (args.provider or "").strip()
    if args.preset:
        provider = apply_preset(args.preset, provider)
    provider = provider or "BEDROCK"

    provider_model_id = (args.provider_model_id or "").strip()
    if not provider_model_id:
        die("생성 시 --provider-model-id 가 필요합니다")
    if args.input_price is None or args.output_price is None:
        die("생성 시 --input-price, --output-price 가 필요합니다 (USD / 1K tokens)")

    endpoint = (args.endpoint_url or "").strip()
    if provider == "BEDROCK_RUNTIME_OPENAI" and not endpoint:
        die(
            "BEDROCK_RUNTIME_OPENAI 는 --endpoint-url 이 필요합니다 "
            "(예: https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1)"
        )

    alias = args.alias.strip()
    existing = get_model(ddb, table, alias)
    if existing and not args.upsert:
        die(
            f"alias 가 이미 있습니다: {alias}\n"
            "  덮어쓰려면 --upsert, 상태만 바꾸려면 --activate/--deactivate"
        )

    now = int(time.time())
    item: dict[str, Any] = {
        "alias": {"S": alias},
        "provider": {"S": provider},
        "provider_model_id": {"S": provider_model_id},
        "display_name": {"S": (args.display_name or "").strip() or alias},
        "description": {"S": (args.description or "").strip()},
        "status": {"S": "ACTIVE"},
        "input_price_per_1k": _price_attr(args.input_price),
        "output_price_per_1k": _price_attr(args.output_price),
        "cache_creation_5m_price_per_1k": _price_attr(args.cache_5m_price),
        "cache_creation_1h_price_per_1k": _price_attr(args.cache_1h_price),
        "cache_read_price_per_1k": _price_attr(args.cache_read_price),
        "updated_at": {"N": str(now)},
    }
    if endpoint:
        item["endpoint_url"] = {"S": endpoint}
    if (args.api_format or "").strip():
        item["api_format"] = {"S": args.api_format.strip()}
    if (args.account_name or "").strip():
        item["account_name"] = {"S": args.account_name.strip()}

    log(f"PutItem {table} alias={alias} provider={provider}")
    try:
        ddb.put_item(TableName=table, Item=item)
    except ClientError as e:
        die(f"모델 등록 실패: {e}")

    ok(f"모델 {'갱신' if existing else '등록'} 완료")
    print(f"  alias:             {alias}")
    print(f"  status:            ACTIVE")
    print(f"  provider:          {provider}")
    print(f"  provider_model_id: {provider_model_id}")
    print(f"  input/1k:          {args.input_price}")
    print(f"  output/1k:         {args.output_price}")
    if endpoint:
        print(f"  endpoint_url:      {endpoint}")

    print()
    print("  # 확인")
    print("  python3 add_model.py --list")
    base = cfg.get("inference_base_url") or "$INFERENCE_BASE_URL"
    print(
        f'  curl -sS "{base}/v1/models" '
        f'-H "Authorization: Bearer $ACCESS_TOKEN" | head'
    )
    print()
    print("  # REQUEST interceptor 는 ≤60s 캐시 후 Models 테이블을 반영합니다.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="DynamoDB Models 테이블 alias 등록·조회·활성/비활성",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("alias", nargs="?", help="모델 alias (생성/활성/비활성/삭제 시)")
    parser.add_argument("--list", action="store_true", help="등록된 모델 목록")
    parser.add_argument("--activate", action="store_true", help="alias 활성화")
    parser.add_argument("--deactivate", action="store_true", help="alias 비활성화")
    parser.add_argument("--delete", action="store_true", help="alias 삭제")
    parser.add_argument("--upsert", action="store_true", help="기존 alias 덮어쓰기")
    parser.add_argument("--preset", default="", help="provider 프리셋")
    parser.add_argument("--provider", default="", help="예: BEDROCK")
    parser.add_argument(
        "--provider-model-id", "--model-id", dest="provider_model_id", default=""
    )
    parser.add_argument("--api-format", default="", help="메타데이터(선택)")
    parser.add_argument("--endpoint-url", "--endpoint", dest="endpoint_url", default="")
    parser.add_argument("--display-name", default="")
    parser.add_argument("--description", "--desc", dest="description", default="")
    parser.add_argument("--input-price", type=str, default=None)
    parser.add_argument("--output-price", type=str, default=None)
    parser.add_argument("--cache-5m-price", default="0")
    parser.add_argument("--cache-1h-price", default="0")
    parser.add_argument("--cache-read-price", default="0")
    parser.add_argument("--account-name", default="")
    args = parser.parse_args()

    modes = sum(
        bool(x) for x in (args.list, args.activate, args.deactivate, args.delete)
    )
    if modes > 1:
        die("--list / --activate / --deactivate / --delete 는 하나만 지정하세요")

    cfg = load_config()
    os.environ.setdefault("AWS_REGION", cfg["region"])
    os.environ.setdefault("AWS_DEFAULT_REGION", cfg["region"])

    log(f"config={cfg['config_path']}")
    log(f"models_table={cfg['models_table']} region={cfg['region']}")

    ddb = ddb_client(cfg["region"])

    if args.list:
        cmd_list(ddb, cfg["models_table"])
        return

    if not args.alias:
        die("alias 가 필요합니다 (또는 --list)")

    alias = args.alias.strip()
    if args.activate or args.deactivate:
        cmd_status(ddb, cfg["models_table"], alias, active=bool(args.activate))
        return
    if args.delete:
        cmd_delete(ddb, cfg["models_table"], alias)
        return

    cmd_create(ddb, cfg["models_table"], args, cfg)


if __name__ == "__main__":
    main()
