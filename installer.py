#!/usr/bin/env python3
"""Provision AgentCore LLM Gateway + DDB interceptors + ECS admin dashboard.

Style: claude-managed-agent/installer.py (boto3 steps → application/config.json).
ECS patterns aligned with strands-work/installer.py (ECR, Fargate, ALB).
Interceptor/DDB model: aws-samples/sample-agentcore-gateway-usage-interceptor.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import zipfile
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

import boto3
from botocore.exceptions import ClientError
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

project_name = os.environ.get("PROJECT_NAME", "agentcore-llm-gateway")
region = (
    os.environ.get("AWS_REGION")
    or os.environ.get("AWS_DEFAULT_REGION")
    or "us-west-2"
)
GATEWAY_NAME = os.environ.get("GATEWAY_NAME", "llm-inference")
DAILY_BUDGET_USD = float(os.environ.get("DAILY_BUDGET_USD", "500"))
MONTHLY_BUDGET_USD = float(os.environ.get("MONTHLY_BUDGET_USD", "5000"))
USER_CLAIM = os.environ.get("USER_CLAIM", "sub")
ENFORCE_BUDGET = os.environ.get("ENFORCE_BUDGET", "true")
OIDC_DISCOVERY_URL = os.environ.get("OIDC_DISCOVERY_URL", "").strip()
OIDC_ALLOWED_CLIENTS = [
    c.strip()
    for c in os.environ.get("OIDC_ALLOWED_CLIENTS", "").split(",")
    if c.strip()
]
# Admin UI console SSO (browser Authorization Code). Separate from Gateway JWT.
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "").strip()
OIDC_AUTHORIZE_URL = os.environ.get("OIDC_AUTHORIZE_URL", "").strip()
OIDC_TOKEN_URL = os.environ.get("OIDC_TOKEN_URL", "").strip()
OIDC_LOGOUT_URL = os.environ.get("OIDC_LOGOUT_URL", "").strip()
OIDC_SCOPES = os.environ.get("OIDC_SCOPES", "openid profile email").strip()
OIDC_GROUPS_CLAIM = os.environ.get("OIDC_GROUPS_CLAIM", "cognito:groups").strip()
# Cognito Hosted UI identity_provider. Default COGNITO so Entra federation
# on a shared pool does not hijack Admin UI login. Set "" to show IdP chooser.
OIDC_IDENTITY_PROVIDER = os.environ.get("OIDC_IDENTITY_PROVIDER", "COGNITO").strip()
ADMIN_GROUPS = os.environ.get("ADMIN_GROUPS", "").strip()
ADMIN_EMAILS = os.environ.get("ADMIN_EMAILS", "").strip()
# Public HTTPS URL for the console (required for Cognito non-localhost callbacks).
ADMIN_UI_PUBLIC_URL = os.environ.get(
    "ADMIN_UI_PUBLIC_URL", "https://agentcore-admin.my-agentic-ai.click"
).strip().rstrip("/")
ACM_CERTIFICATE_ARN = os.environ.get("ACM_CERTIFICATE_ARN", "").strip()
# Cognito app-client callback sync (optional; used when CLIENT_ID is a Cognito app)
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "").strip()
COGNITO_REGION = os.environ.get("COGNITO_REGION", "").strip() or (
    "ap-northeast-2"
    if "ap-northeast-2" in (OIDC_AUTHORIZE_URL or OIDC_DISCOVERY_URL)
    else region
)

WORKING_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(WORKING_DIR, "application", "config.json")
INTERCEPTORS_DIR = os.path.join(WORKING_DIR, "interceptors")
ADMIN_UI_DIR = os.path.join(WORKING_DIR, "admin-ui")

sts_client = boto3.client("sts", region_name=region)
account_id = str(sts_client.get_caller_identity()["Account"])
iam_client = boto3.client("iam", region_name=region)
ddb_client = boto3.client("dynamodb", region_name=region)
lambda_client = boto3.client("lambda", region_name=region)
logs_client = boto3.client("logs", region_name=region)
ecr_client = boto3.client("ecr", region_name=region)
ecs_client = boto3.client("ecs", region_name=region)
ec2_client = boto3.client("ec2", region_name=region)
elbv2_client = boto3.client("elbv2", region_name=region)
agentcore_control = boto3.client("bedrock-agentcore-control", region_name=region)


def setup_logging() -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger(__name__)


logger = setup_logging()


# ---------------------------------------------------------------------------
# config.json
# ---------------------------------------------------------------------------


def load_config() -> dict[str, Any]:
    if not os.path.isfile(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def save_config(config: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    config = dict(config)
    config["updated_at"] = datetime.now(timezone.utc).isoformat()
    config["project_name"] = project_name
    config["region"] = region
    config["account_id"] = account_id
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
    logger.info("Wrote config: %s", CONFIG_PATH)


def _tags() -> list[dict[str, str]]:
    """EC2 / ELBv2 / ECR / DynamoDB style tags (Key/Value)."""
    return [
        {"Key": "Project", "Value": project_name},
        {"Key": "ManagedBy", "Value": f"{project_name}/installer.py"},
    ]


def _ecs_tags() -> list[dict[str, str]]:
    """ECS CreateCluster / CreateService / RegisterTaskDefinition use key/value."""
    return [
        {"key": "Project", "value": project_name},
        {"key": "ManagedBy", "value": f"{project_name}/installer.py"},
    ]


# ---------------------------------------------------------------------------
# IAM helpers
# ---------------------------------------------------------------------------


def _put_role_policy(role_name: str, policy_name: str, document: dict[str, Any]) -> None:
    iam_client.put_role_policy(
        RoleName=role_name,
        PolicyName=policy_name,
        PolicyDocument=json.dumps(document),
    )


def create_or_update_role(
    role_name: str,
    trust: dict[str, Any],
    *,
    description: str,
    path: str = "/",
) -> str:
    try:
        resp = iam_client.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description=description,
            Path=path,
            Tags=_tags(),
        )
        arn = resp["Role"]["Arn"]
        logger.info("✓ Created role: %s", arn)
        time.sleep(8)  # IAM propagation
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "EntityAlreadyExists":
            raise
        arn = iam_client.get_role(RoleName=role_name)["Role"]["Arn"]
        iam_client.update_assume_role_policy(
            RoleName=role_name,
            PolicyDocument=json.dumps(trust),
        )
        logger.info("✓ Reused role: %s", arn)
    return arn


def create_gateway_execution_role() -> str:
    logger.info("[1/8] Gateway execution role")
    name = f"role-agentcore-gateway-for-{project_name}"
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account_id},
                },
            }
        ],
    }
    arn = create_or_update_role(
        name,
        trust,
        description=f"AgentCore Gateway execution role for {project_name}",
    )
    _put_role_policy(
        name,
        f"{project_name}-gateway-exec",
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "BedrockInvoke",
                    "Effect": "Allow",
                    "Action": [
                        "bedrock:InvokeModel",
                        "bedrock:InvokeModelWithResponseStream",
                        "bedrock:ListFoundationModels",
                        "bedrock:ListInferenceProfiles",
                        "bedrock:List*",
                    ],
                    "Resource": "*",
                },
                {
                    "Sid": "InvokeInterceptors",
                    "Effect": "Allow",
                    "Action": "lambda:InvokeFunction",
                    "Resource": [
                        f"arn:aws:lambda:{region}:{account_id}:function:{project_name}-budget-check",
                        f"arn:aws:lambda:{region}:{account_id}:function:{project_name}-usage-record",
                    ],
                },
                {
                    "Sid": "Logs",
                    "Effect": "Allow",
                    "Action": [
                        "logs:CreateLogGroup",
                        "logs:CreateLogStream",
                        "logs:PutLogEvents",
                    ],
                    "Resource": f"arn:aws:logs:{region}:{account_id}:*",
                },
            ],
        },
    )
    return arn


def create_interceptor_role(table_arns: list[str]) -> str:
    logger.info("[2/8] Interceptor Lambda role")
    name = f"role-interceptor-for-{project_name}"
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    arn = create_or_update_role(
        name, trust, description=f"Interceptor Lambdas for {project_name}"
    )
    _put_role_policy(
        name,
        f"{project_name}-interceptor",
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "dynamodb:GetItem",
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:Query",
                        "dynamodb:Scan",
                    ],
                    "Resource": table_arns,
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "logs:CreateLogGroup",
                        "logs:CreateLogStream",
                        "logs:PutLogEvents",
                    ],
                    "Resource": f"arn:aws:logs:{region}:{account_id}:*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["cloudwatch:PutMetricData"],
                    "Resource": "*",
                    "Condition": {
                        "StringEquals": {
                            "cloudwatch:namespace": "AgentCore/InferenceUsage"
                        }
                    },
                },
            ],
        },
    )
    return arn


def create_ecs_roles(table_arns: list[str]) -> dict[str, str]:
    logger.info("[3/8] ECS task / execution roles")
    task_name = f"role-ecs-task-for-{project_name}-{region}"
    exec_name = f"role-ecs-execution-for-{project_name}-{region}"
    ecs_trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ecs-tasks.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    task_arn = create_or_update_role(
        task_name, ecs_trust, description=f"ECS task role for {project_name} admin-ui"
    )
    exec_arn = create_or_update_role(
        exec_name,
        ecs_trust,
        description=f"ECS execution role for {project_name}",
    )
    try:
        iam_client.attach_role_policy(
            RoleName=exec_name,
            PolicyArn="arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy",
        )
    except ClientError:
        pass

    statements: list[dict] = [
        {
            "Sid": "ReadSpendLedger",
            "Effect": "Allow",
            "Action": [
                "dynamodb:GetItem",
                "dynamodb:Query",
                "dynamodb:Scan",
                "dynamodb:UpdateItem",
                "dynamodb:PutItem",
            ],
            "Resource": table_arns,
        }
    ]
    # Users page resolves SpendTable USER#<sub> → Cognito email.
    if COGNITO_USER_POOL_ID:
        cognito_region = COGNITO_REGION or "ap-northeast-2"
        statements.append(
            {
                "Sid": "ResolveCognitoEmails",
                "Effect": "Allow",
                "Action": [
                    "cognito-idp:ListUsers",
                    "cognito-idp:AdminGetUser",
                ],
                "Resource": (
                    f"arn:aws:cognito-idp:{cognito_region}:{account_id}"
                    f":userpool/{COGNITO_USER_POOL_ID}"
                ),
            }
        )
    _put_role_policy(
        task_name,
        f"{project_name}-ecs-ddb",
        {
            "Version": "2012-10-17",
            "Statement": statements,
        },
    )
    return {"task_role_arn": task_arn, "execution_role_arn": exec_arn}


# ---------------------------------------------------------------------------
# DynamoDB
# ---------------------------------------------------------------------------


def ensure_table(
    table_name: str,
    *,
    key_schema: list[dict[str, str]],
    attribute_definitions: list[dict[str, str]],
    ttl_attribute: Optional[str] = None,
) -> str:
    try:
        ddb_client.describe_table(TableName=table_name)
        logger.info("✓ Table exists: %s", table_name)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        logger.info("Creating table: %s", table_name)
        ddb_client.create_table(
            TableName=table_name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=key_schema,
            AttributeDefinitions=attribute_definitions,
            Tags=_tags(),
        )
        waiter = ddb_client.get_waiter("table_exists")
        waiter.wait(TableName=table_name)
        logger.info("✓ Created table: %s", table_name)

    if ttl_attribute:
        try:
            ddb_client.update_time_to_live(
                TableName=table_name,
                TimeToLiveSpecification={
                    "Enabled": True,
                    "AttributeName": ttl_attribute,
                },
            )
        except ClientError as exc:
            # Already enabled / in progress
            logger.debug("TTL update skipped: %s", exc)

    return f"arn:aws:dynamodb:{region}:{account_id}:table/{table_name}"


def create_ddb_tables() -> dict[str, str]:
    logger.info("[4/8] DynamoDB tables")
    spend = f"{project_name}-user-spend"
    context = f"{project_name}-request-context"
    usage = f"{project_name}-usage"
    models = f"{project_name}-models"

    spend_arn = ensure_table(
        spend,
        key_schema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        attribute_definitions=[{"AttributeName": "pk", "AttributeType": "S"}],
    )
    # Hash key must be `request_id` — matches interceptors put_item/get_item.
    context_arn = ensure_table(
        context,
        key_schema=[{"AttributeName": "request_id", "KeyType": "HASH"}],
        attribute_definitions=[
            {"AttributeName": "request_id", "AttributeType": "S"}
        ],
        ttl_attribute="ttl",
    )
    usage_arn = ensure_table(
        usage,
        key_schema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        attribute_definitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
    )
    models_arn = ensure_table(
        models,
        key_schema=[{"AttributeName": "alias", "KeyType": "HASH"}],
        attribute_definitions=[{"AttributeName": "alias", "AttributeType": "S"}],
    )
    return {
        "spend_table": spend,
        "context_table": context,
        "usage_table": usage,
        "models_table": models,
        "table_arns": [spend_arn, context_arn, usage_arn, models_arn],
    }


def seed_default_models(models_table: str) -> None:
    """Upsert federated-style aliases into Models table (skip existing)."""
    seed_path = os.path.join(INTERCEPTORS_DIR, "default_models.json")
    if not os.path.isfile(seed_path):
        logger.warning("default_models.json missing — skip seed")
        return
    with open(seed_path, encoding="utf-8") as fh:
        models = json.load(fh)
    now = int(time.time())
    written = 0
    for m in models:
        alias = str(m.get("alias") or "").strip()
        if not alias:
            continue
        try:
            existing = ddb_client.get_item(
                TableName=models_table, Key={"alias": {"S": alias}}
            )
            if existing.get("Item"):
                continue
            ddb_client.put_item(
                TableName=models_table,
                Item={
                    "alias": {"S": alias},
                    "provider": {"S": str(m.get("provider") or "BEDROCK")},
                    "provider_model_id": {"S": str(m["provider_model_id"])},
                    "display_name": {"S": str(m.get("display_name") or alias)},
                    "description": {"S": str(m.get("description") or "")},
                    "status": {"S": "ACTIVE"},
                    "input_price_per_1k": {
                        "N": str(float(m.get("input_price_per_1k") or 0))
                    },
                    "output_price_per_1k": {
                        "N": str(float(m.get("output_price_per_1k") or 0))
                    },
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
                },
            )
            written += 1
        except ClientError as exc:
            logger.warning("seed model %s failed: %s", alias, exc)
    logger.info("✓ Seeded %d model aliases into %s", written, models_table)


# ---------------------------------------------------------------------------
# Lambda packaging
# ---------------------------------------------------------------------------


def _zip_py_as_index(source_path: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # Handler is index.lambda_handler — store as index.py
        zf.write(source_path, arcname="index.py")
    return buf.getvalue()


def deploy_interceptor_lambda(
    *,
    function_name: str,
    source_file: str,
    role_arn: str,
    env: dict[str, str],
    description: str,
    timeout: int = 10,
) -> str:
    zip_bytes = _zip_py_as_index(os.path.join(INTERCEPTORS_DIR, source_file))
    try:
        lambda_client.get_function(FunctionName=function_name)
        lambda_client.update_function_code(
            FunctionName=function_name, ZipFile=zip_bytes
        )
        waiter = lambda_client.get_waiter("function_updated")
        waiter.wait(FunctionName=function_name)
        lambda_client.update_function_configuration(
            FunctionName=function_name,
            Role=role_arn,
            Runtime="python3.12",
            Handler="index.lambda_handler",
            Timeout=timeout,
            MemorySize=256,
            Environment={"Variables": env},
            Description=description,
        )
        logger.info("✓ Updated Lambda: %s", function_name)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        lambda_client.create_function(
            FunctionName=function_name,
            Runtime="python3.12",
            Role=role_arn,
            Handler="index.lambda_handler",
            Code={"ZipFile": zip_bytes},
            Timeout=timeout,
            MemorySize=256,
            Environment={"Variables": env},
            Description=description,
            Tags={t["Key"]: t["Value"] for t in _tags()},
        )
        waiter = lambda_client.get_waiter("function_active")
        waiter.wait(FunctionName=function_name)
        logger.info("✓ Created Lambda: %s", function_name)

    cfg = lambda_client.get_function(FunctionName=function_name)
    return cfg["Configuration"]["FunctionArn"]


def deploy_interceptors(tables: dict[str, str], role_arn: str) -> dict[str, str]:
    logger.info("[5/8] Interceptor Lambdas")
    common_env = {
        "SPEND_TABLE": tables["spend_table"],
        "CONTEXT_TABLE": tables["context_table"],
        "MONTHLY_BUDGET_USD": str(MONTHLY_BUDGET_USD),
        "DAILY_BUDGET_USD": str(DAILY_BUDGET_USD),
        "USER_CLAIM": USER_CLAIM,
        "ENFORCE": ENFORCE_BUDGET,
        "ROLLOVER_TIMEZONE": os.environ.get("ROLLOVER_TIMEZONE", "Asia/Seoul"),
        "PRICE_TABLE": os.environ.get("PRICE_TABLE_JSON", "{}"),
        "USAGE_TABLE": tables["usage_table"],
        "MODELS_TABLE": tables["models_table"],
    }
    req_arn = deploy_interceptor_lambda(
        function_name=f"{project_name}-budget-check",
        source_file="request_interceptor.py",
        role_arn=role_arn,
        env=common_env,
        description="REQUEST interceptor — per-user limit check",
        timeout=5,
    )
    resp_arn = deploy_interceptor_lambda(
        function_name=f"{project_name}-usage-record",
        source_file="response_interceptor.py",
        role_arn=role_arn,
        env=common_env,
        description="RESPONSE interceptor — usage ledger",
        timeout=10,
    )
    return {
        "request_interceptor_arn": req_arn,
        "response_interceptor_arn": resp_arn,
    }


# ---------------------------------------------------------------------------
# AgentCore Gateway
# ---------------------------------------------------------------------------


def _delete_gateway_cascade(gateway_id: str) -> None:
    """Delete targets then gateway. Authorizer/protocolType are immutable."""
    try:
        targets = agentcore_control.list_gateway_targets(
            gatewayIdentifier=gateway_id, maxResults=50
        )
    except ClientError as exc:
        logger.warning("list_gateway_targets failed: %s", exc)
        targets = {}
    for item in targets.get("items") or targets.get("targets") or []:
        tid = item.get("targetId")
        if not tid:
            continue
        try:
            agentcore_control.delete_gateway_target(
                gatewayIdentifier=gateway_id, targetId=tid
            )
            logger.info("✓ Deleted gateway target %s", tid)
        except ClientError as exc:
            logger.warning("delete_gateway_target %s failed: %s", tid, exc)
    # Targets delete asynchronously — wait until list is empty.
    for _ in range(40):
        try:
            page = agentcore_control.list_gateway_targets(
                gatewayIdentifier=gateway_id, maxResults=50
            )
            remaining = page.get("items") or page.get("targets") or []
        except ClientError as exc:
            if exc.response["Error"].get("Code") in (
                "ResourceNotFoundException",
                "NotFoundException",
            ):
                remaining = []
            else:
                remaining = ["?"]
        if not remaining:
            break
        time.sleep(3)
    try:
        agentcore_control.delete_gateway(gatewayIdentifier=gateway_id)
        logger.info("✓ Deleted gateway %s", gateway_id)
    except ClientError as exc:
        logger.warning("delete_gateway failed: %s", exc)
    # Wait until gone (name can be reused).
    for _ in range(40):
        try:
            agentcore_control.get_gateway(gatewayIdentifier=gateway_id)
            time.sleep(3)
        except ClientError as exc:
            if exc.response["Error"].get("Code") in (
                "ResourceNotFoundException",
                "NotFoundException",
            ):
                return
            time.sleep(3)
    logger.warning("Gateway %s may still be deleting", gateway_id)


def create_or_get_gateway(role_arn: str) -> dict[str, str]:
    """Create AgentCore Gateway for HTTP /inference (not MCP-only).

    Important:
      - Do NOT set protocolType=MCP. MCP-only gateways reject HTTP
        /inference/{v1/messages,v1/responses,...}.
      - Authorizer type cannot be changed after create — set CUSTOM_JWT up front.
      - boto3 key is customJWTAuthorizer (JWT capitalized).
    """
    logger.info("[6/8] AgentCore Gateway + Inference Target")
    cfg = load_config()
    force = os.environ.get("FORCE_GATEWAY_RECREATE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    existing_id = (cfg.get("gateway_id") or "").strip()
    if existing_id and not force:
        try:
            detail = agentcore_control.get_gateway(gatewayIdentifier=existing_id)
            gw = detail.get("gateway") or detail
            proto = gw.get("protocolType")
            auth = gw.get("authorizerType")
            # MCP-only or missing JWT cannot serve Anthropic/OpenAI HTTP clients.
            if proto == "MCP" or auth != "CUSTOM_JWT":
                logger.warning(
                    "Gateway %s is protocolType=%s authorizerType=%s — "
                    "recreating for HTTP inference + CUSTOM_JWT "
                    "(set FORCE_GATEWAY_RECREATE=1 to force anytime)",
                    existing_id,
                    proto,
                    auth,
                )
                force = True
            else:
                gateway_url = (
                    gw.get("gatewayUrl")
                    or cfg.get("gateway_url")
                    or f"https://{existing_id}.gateway.bedrock-agentcore.{region}.amazonaws.com"
                )
                # Normalize: drop trailing /mcp from older installs.
                gateway_url = gateway_url.rstrip("/").removesuffix("/mcp")
                logger.info("✓ Reusing gateway from config: %s", existing_id)
                return {
                    "gateway_id": existing_id,
                    "gateway_url": gateway_url,
                    "gateway_arn": gw.get("gatewayArn") or cfg.get("gateway_arn", ""),
                }
        except ClientError as exc:
            logger.warning("get_gateway %s failed (%s) — will create", existing_id, exc)

    if force and existing_id:
        _delete_gateway_cascade(existing_id)
        # Also delete any same-name leftover found by list.
        found = _find_gateway_by_name(GATEWAY_NAME)
        if found:
            fid = found.get("gatewayId")
            if fid and fid != existing_id:
                _delete_gateway_cascade(fid)

    if not OIDC_DISCOVERY_URL or not OIDC_ALLOWED_CLIENTS:
        logger.warning(
            "OIDC_DISCOVERY_URL / OIDC_ALLOWED_CLIENTS not set — "
            "creating gateway with authorizerType NONE for bootstrap. "
            "Re-run with JWT settings for production."
        )
        authorizer_type = "NONE"
        authorizer_configuration = None
    else:
        authorizer_type = "CUSTOM_JWT"
        authorizer_configuration = {
            "customJWTAuthorizer": {
                "discoveryUrl": OIDC_DISCOVERY_URL,
                "allowedClients": OIDC_ALLOWED_CLIENTS,
            }
        }

    # Omit protocolType so the gateway accepts HTTP inference targets.
    # (protocolType=MCP → "Http operation is not supported for gateway protocol type MCP")
    kwargs: dict[str, Any] = {
        "name": GATEWAY_NAME,
        "roleArn": role_arn,
        "authorizerType": authorizer_type,
        "description": f"LLM inference gateway for {project_name}",
    }
    if authorizer_configuration:
        kwargs["authorizerConfiguration"] = authorizer_configuration

    try:
        resp = agentcore_control.create_gateway(**kwargs)
    except ClientError as exc:
        code = exc.response["Error"].get("Code", "")
        # Already exists — list and reuse (or recreate if wrong shape)
        if code in ("ConflictException", "ValidationException"):
            logger.warning("create_gateway conflict: %s — listing gateways", exc)
            found = _find_gateway_by_name(GATEWAY_NAME)
            if not found:
                raise
            fid = found.get("gatewayId") or ""
            if found.get("protocolType") == "MCP" or found.get("authorizerType") != authorizer_type:
                logger.warning("Found incompatible gateway %s — recreating", fid)
                _delete_gateway_cascade(fid)
                resp = agentcore_control.create_gateway(**kwargs)
            else:
                resp = found
        else:
            raise

    gateway_id = resp.get("gatewayId") or resp.get("gateway", {}).get("gatewayId")
    gateway_arn = resp.get("gatewayArn") or resp.get("gateway", {}).get("gatewayArn", "")
    gateway_url = (
        resp.get("gatewayUrl")
        or resp.get("gateway", {}).get("gatewayUrl")
        or f"https://{gateway_id}.gateway.bedrock-agentcore.{region}.amazonaws.com"
    )
    gateway_url = gateway_url.rstrip("/").removesuffix("/mcp")
    logger.info("✓ Gateway id=%s url=%s", gateway_id, gateway_url)

    # Wait READY before creating targets (CreateGatewayTarget rejects CREATING).
    for _ in range(40):
        try:
            detail = agentcore_control.get_gateway(gatewayIdentifier=gateway_id)
            status = (detail.get("gateway") or detail).get("status")
        except ClientError:
            status = None
        if status == "READY":
            break
        time.sleep(3)

    # Inference target (bedrock-runtime connector)
    try:
        agentcore_control.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name="bedrock",
            description="Bedrock Runtime inference",
            credentialProviderConfigurations=[
                {"credentialProviderType": "GATEWAY_IAM_ROLE"}
            ],
            targetConfiguration={
                "inference": {
                    "connector": {"source": {"connectorId": "bedrock-runtime"}}
                }
            },
        )
        logger.info("✓ Created inference target: bedrock")
    except ClientError as exc:
        logger.warning("Inference target create skipped/failed: %s", exc)

    return {
        "gateway_id": gateway_id,
        "gateway_url": gateway_url,
        "gateway_arn": gateway_arn,
    }


def _find_gateway_by_name(name: str) -> Optional[dict[str, Any]]:
    token = None
    while True:
        kwargs: dict[str, Any] = {"maxResults": 50}
        if token:
            kwargs["nextToken"] = token
        page = agentcore_control.list_gateways(**kwargs)
        for item in page.get("items") or page.get("gateways") or []:
            if item.get("name") == name:
                gid = item.get("gatewayId")
                detail = agentcore_control.get_gateway(gatewayIdentifier=gid)
                return detail.get("gateway") or detail
        token = page.get("nextToken")
        if not token:
            return None


def attach_interceptors(
    gateway_id: str, request_arn: str, response_arn: str
) -> None:
    """Attach REQUEST/RESPONSE interceptors to the AgentCore Gateway.

    We mirror `interceptors/gateway_wiring.py` from the official sample:
    - grant lambda invoke permissions to AgentCore service principal
    - use SigV4-signed HTTP to `PUT /gateways/{gw_id}/` including
      `interceptorConfigurations` (boto3 models lag behind the evolving
      interceptorConfiguration schema).
    """

    logger.info("Attaching interceptors to gateway %s", gateway_id)

    # 1) Allow AgentCore to invoke Lambdas
    for fn_arn, stmt in (
        (request_arn, f"{project_name}-gw-req"),
        (response_arn, f"{project_name}-gw-resp"),
    ):
        fn_name = fn_arn.split(":function:")[-1]
        try:
            lambda_client.add_permission(
                FunctionName=fn_name,
                StatementId=stmt,
                Action="lambda:InvokeFunction",
                Principal="bedrock-agentcore.amazonaws.com",
                SourceAccount=account_id,
            )
            logger.info("✓ Granted lambda invoke: %s", fn_name)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceConflictException":
                logger.warning("add_permission failed: %s", exc)

    # 2) SigV4 attach interceptors via AgentCore Control
    region_local = region
    control_endpoint = (
        f"https://bedrock-agentcore-control.{region_local}.amazonaws.com"
    )
    creds = boto3.Session().get_credentials()

    def _sigv4_request(method: str, path: str, body_obj: Optional[dict] = None):
        url = control_endpoint + path
        body_str = json.dumps(body_obj) if body_obj is not None else ""
        headers = {"Content-Type": "application/json"} if body_obj is not None else {}
        aws_req = AWSRequest(
            method=method,
            url=url,
            data=body_str,
            headers=headers,
        )
        SigV4Auth(creds, "bedrock-agentcore", region_local).add_auth(aws_req)
        req = urllib.request.Request(
            url,
            data=body_str.encode() if body_obj is not None else None,
            method=method,
            headers=dict(aws_req.headers),
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}

    def _current_gateway_body(gw_id: str) -> dict[str, Any]:
        gw = _sigv4_request("GET", f"/gateways/{gw_id}/")
        body: dict[str, Any] = {
            "name": gw["name"],
            "roleArn": gw["roleArn"],
            "authorizerType": gw["authorizerType"],
        }
        # Inference gateways omit protocolType (HTTP + MCP capable).
        # MCP-only gateways include protocolType=MCP — preserve if present.
        if gw.get("protocolType"):
            body["protocolType"] = gw["protocolType"]
        if gw.get("authorizerConfiguration"):
            body["authorizerConfiguration"] = gw["authorizerConfiguration"]
        if gw.get("protocolConfiguration"):
            body["protocolConfiguration"] = gw["protocolConfiguration"]
        if gw.get("exceptionLevel"):
            body["exceptionLevel"] = gw["exceptionLevel"]
        return body

    body = _current_gateway_body(gateway_id)
    body["interceptorConfigurations"] = [
        {
            "interceptor": {"lambda": {"arn": request_arn}},
            "interceptionPoints": ["REQUEST"],
            "inputConfiguration": {"passRequestHeaders": True},
        },
        {
            "interceptor": {"lambda": {"arn": response_arn}},
            "interceptionPoints": ["RESPONSE"],
            "inputConfiguration": {"passRequestHeaders": True},
        },
    ]

    # AgentCore API uses UpdateGateway as PUT /gateways/{id}/ and requires the
    # full gateway spec (including name/roleArn). We re-send the minimal spec
    # extracted from GET, like the sample.
    _sigv4_request("PUT", f"/gateways/{gateway_id}/", body)
    logger.info("✓ Interceptors attached (REQUEST + RESPONSE)")


# ---------------------------------------------------------------------------
# ECS / ECR / ALB (admin-ui)
# ---------------------------------------------------------------------------


def create_ecr_repository() -> str:
    name = f"{project_name}-admin-ui"
    try:
        resp = ecr_client.create_repository(
            repositoryName=name,
            tags=_tags(),
            imageScanningConfiguration={"scanOnPush": True},
        )
        uri = resp["repository"]["repositoryUri"]
        logger.info("✓ Created ECR: %s", uri)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "RepositoryAlreadyExistsException":
            raise
        uri = ecr_client.describe_repositories(repositoryNames=[name])[
            "repositories"
        ][0]["repositoryUri"]
        logger.info("✓ Reused ECR: %s", uri)
    return uri


def build_and_push_admin_ui(repository_uri: str) -> str:
    logger.info("[7/8] Build & push admin-ui image")
    if shutil.which("docker") is None:
        raise RuntimeError("Docker is required to build admin-ui")

    tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    image_uri = f"{repository_uri}:{tag}"
    registry = repository_uri.split("/")[0]

    login = subprocess.run(
        ["aws", "ecr", "get-login-password", "--region", region],
        capture_output=True,
        text=True,
        check=False,
    )
    if login.returncode != 0:
        raise RuntimeError(login.stderr)
    subprocess.run(
        ["docker", "login", "--username", "AWS", "--password-stdin", registry],
        input=login.stdout,
        text=True,
        check=True,
        capture_output=True,
    )

    platform = os.environ.get("DOCKER_PLATFORM", "linux/arm64")
    logger.info("Building %s (%s) …", image_uri, platform)
    subprocess.run(
        [
            "docker",
            "build",
            "--platform",
            platform,
            "-t",
            image_uri,
            ADMIN_UI_DIR,
        ],
        check=True,
    )
    subprocess.run(["docker", "push", image_uri], check=True)
    # also tag latest
    latest = f"{repository_uri}:latest"
    subprocess.run(["docker", "tag", image_uri, latest], check=True)
    subprocess.run(["docker", "push", latest], check=True)
    logger.info("✓ Pushed %s", image_uri)
    return image_uri


def _default_vpc() -> dict[str, str]:
    vpcs = ec2_client.describe_vpcs(
        Filters=[{"Name": "isDefault", "Values": ["true"]}]
    )["Vpcs"]
    if not vpcs:
        raise RuntimeError(
            "No default VPC. Set VPC_ID / SUBNET_IDS env or create networking."
        )
    vpc_id = vpcs[0]["VpcId"]
    subnets = ec2_client.describe_subnets(
        Filters=[{"Name": "vpc-id", "Values": [vpc_id]}]
    )["Subnets"]
    subnet_ids = [s["SubnetId"] for s in subnets[:2]]
    if len(subnet_ids) < 2:
        raise RuntimeError("Need at least 2 subnets in the default VPC")
    return {"vpc_id": vpc_id, "subnet_ids": subnet_ids}


def ensure_ecs_security_groups(vpc_id: str) -> dict[str, str]:
    def find_or_create(name: str, desc: str) -> str:
        existing = ec2_client.describe_security_groups(
            Filters=[
                {"Name": "group-name", "Values": [name]},
                {"Name": "vpc-id", "Values": [vpc_id]},
            ]
        )["SecurityGroups"]
        if existing:
            return existing[0]["GroupId"]
        sg = ec2_client.create_security_group(
            GroupName=name,
            Description=desc,
            VpcId=vpc_id,
            TagSpecifications=[
                {"ResourceType": "security-group", "Tags": _tags()}
            ],
        )
        return sg["GroupId"]

    alb_sg = find_or_create(f"{project_name}-alb-sg", "ALB for admin-ui")
    ecs_sg = find_or_create(f"{project_name}-ecs-sg", "ECS tasks for admin-ui")

    def allow(sg: str, proto: str, port: int, cidr: Optional[str] = None, source_sg: Optional[str] = None):
        ip_perm: dict[str, Any] = {
            "IpProtocol": proto,
            "FromPort": port,
            "ToPort": port,
        }
        if cidr:
            ip_perm["IpRanges"] = [{"CidrIp": cidr}]
        if source_sg:
            ip_perm["UserIdGroupPairs"] = [{"GroupId": source_sg}]
        try:
            ec2_client.authorize_security_group_ingress(
                GroupId=sg, IpPermissions=[ip_perm]
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                raise

    allow(alb_sg, "tcp", 80, cidr="0.0.0.0/0")
    allow(alb_sg, "tcp", 443, cidr="0.0.0.0/0")
    allow(ecs_sg, "tcp", 3000, source_sg=alb_sg)
    return {"alb_sg_id": alb_sg, "ecs_sg_id": ecs_sg}


def sync_cognito_admin_ui_callbacks(
    *,
    user_pool_id: str,
    client_id: str,
    callback_url: str,
    logout_url: str,
) -> None:
    """Add ALB callback/logout URLs to an existing Cognito app client (idempotent)."""
    cognito = boto3.client("cognito-idp", region_name=COGNITO_REGION)
    detail = cognito.describe_user_pool_client(
        UserPoolId=user_pool_id, ClientId=client_id
    )["UserPoolClient"]

    callbacks = list(detail.get("CallbackURLs") or [])
    logouts = list(detail.get("LogoutURLs") or [])
    changed = False
    if callback_url not in callbacks:
        callbacks.append(callback_url)
        changed = True
    if logout_url not in logouts:
        logouts.append(logout_url)
        changed = True
    if callback_url.startswith("http://") and "localhost" not in callback_url:
        raise RuntimeError(
            "Cognito rejects non-localhost http:// callbacks. "
            "Put HTTPS in front of the ALB (ACM listener or custom domain) before syncing."
        )

    if not changed:
        logger.info("✓ Cognito callbacks already include ALB URLs")
        return

    # update_user_pool_client requires re-sending the mutable OAuth fields we care about.
    kwargs: dict[str, Any] = {
        "UserPoolId": user_pool_id,
        "ClientId": client_id,
        "CallbackURLs": callbacks,
        "LogoutURLs": logouts,
        "AllowedOAuthFlowsUserPoolClient": True,
        "AllowedOAuthFlows": detail.get("AllowedOAuthFlows") or ["code"],
        "AllowedOAuthScopes": detail.get("AllowedOAuthScopes")
        or ["openid", "email", "profile"],
        "SupportedIdentityProviders": detail.get("SupportedIdentityProviders")
        or ["COGNITO"],
    }
    if detail.get("ClientName"):
        kwargs["ClientName"] = detail["ClientName"]
    cognito.update_user_pool_client(**kwargs)
    logger.info("✓ Updated Cognito callbacks: +%s", callback_url)


def deploy_ecs_admin_ui(
    *,
    image_uri: str,
    ecs_roles: dict[str, str],
    tables: dict[str, str],
    gateway: dict[str, str],
) -> dict[str, str]:
    logger.info("[8/8] ECS Fargate admin-ui")
    vpc = _default_vpc()
    sgs = ensure_ecs_security_groups(vpc["vpc_id"])

    cluster_name = f"cluster-for-{project_name}"
    try:
        ecs_client.create_cluster(clusterName=cluster_name, tags=_ecs_tags())
        logger.info("✓ Created cluster: %s", cluster_name)
    except ClientError as exc:
        # ClusterAlreadyExists / InvalidParameter when re-running installer.
        logger.info("Cluster create skipped/reused: %s (%s)", cluster_name, exc)

    log_group = f"/ecs/{project_name}-admin-ui"
    try:
        logs_client.create_log_group(logGroupName=log_group, tags={t["Key"]: t["Value"] for t in _tags()})
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceAlreadyExistsException":
            raise

    # ALB
    alb_name = f"alb-{project_name}"[:32]
    albs = elbv2_client.describe_load_balancers().get("LoadBalancers", [])
    alb = next((a for a in albs if a["LoadBalancerName"] == alb_name), None)
    if not alb:
        alb = elbv2_client.create_load_balancer(
            Name=alb_name,
            Subnets=vpc["subnet_ids"],
            SecurityGroups=[sgs["alb_sg_id"]],
            Scheme="internet-facing",
            Type="application",
            IpAddressType="ipv4",
            Tags=_tags(),
        )["LoadBalancers"][0]
        logger.info("✓ Created ALB: %s", alb["DNSName"])
    else:
        logger.info("✓ Reused ALB: %s", alb["DNSName"])

    tg_name = f"tg-{project_name}"[:32]
    tgs = elbv2_client.describe_target_groups().get("TargetGroups", [])
    tg = next((t for t in tgs if t["TargetGroupName"] == tg_name), None)
    if not tg:
        tg = elbv2_client.create_target_group(
            Name=tg_name,
            Protocol="HTTP",
            Port=3000,
            VpcId=vpc["vpc_id"],
            TargetType="ip",
            HealthCheckPath="/api/health",
            HealthCheckIntervalSeconds=30,
            HealthCheckTimeoutSeconds=10,
            HealthyThresholdCount=2,
            UnhealthyThresholdCount=3,
            Tags=_tags(),
        )["TargetGroups"][0]
        logger.info("✓ Created target group")

    listeners = elbv2_client.describe_listeners(
        LoadBalancerArn=alb["LoadBalancerArn"]
    ).get("Listeners", [])
    http_listener = next((l for l in listeners if l.get("Port") == 80), None)
    https_listener = next((l for l in listeners if l.get("Port") == 443), None)

    if not http_listener:
        elbv2_client.create_listener(
            LoadBalancerArn=alb["LoadBalancerArn"],
            Protocol="HTTP",
            Port=80,
            DefaultActions=[
                {"Type": "forward", "TargetGroupArn": tg["TargetGroupArn"]}
            ],
        )
        logger.info("✓ Created HTTP:80 listener")
        listeners = elbv2_client.describe_listeners(
            LoadBalancerArn=alb["LoadBalancerArn"]
        ).get("Listeners", [])
        http_listener = next((l for l in listeners if l.get("Port") == 80), None)

    # HTTPS listener (Cognito requires https:// callbacks except localhost).
    cert_arn = ACM_CERTIFICATE_ARN or (load_config().get("acm_certificate_arn") or "")
    if cert_arn and not https_listener:
        try:
            # Ensure SG allows 443
            for sg_id in alb.get("SecurityGroups") or []:
                try:
                    ec2_client.authorize_security_group_ingress(
                        GroupId=sg_id,
                        IpPermissions=[
                            {
                                "IpProtocol": "tcp",
                                "FromPort": 443,
                                "ToPort": 443,
                                "IpRanges": [{"CidrIp": "0.0.0.0/0"}],
                            }
                        ],
                    )
                except ClientError as exc:
                    if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                        raise
            elbv2_client.create_listener(
                LoadBalancerArn=alb["LoadBalancerArn"],
                Protocol="HTTPS",
                Port=443,
                Certificates=[{"CertificateArn": cert_arn}],
                SslPolicy="ELBSecurityPolicy-TLS13-1-2-2021-06",
                DefaultActions=[
                    {"Type": "forward", "TargetGroupArn": tg["TargetGroupArn"]}
                ],
            )
            logger.info("✓ Created HTTPS:443 listener")
            https_listener = True
        except ClientError as exc:
            logger.warning("HTTPS listener create failed: %s", exc)

    if https_listener and http_listener and ADMIN_UI_PUBLIC_URL.startswith("https://"):
        try:
            elbv2_client.modify_listener(
                ListenerArn=http_listener["ListenerArn"],
                DefaultActions=[
                    {
                        "Type": "redirect",
                        "RedirectConfig": {
                            "Protocol": "HTTPS",
                            "Port": "443",
                            "StatusCode": "HTTP_301",
                        },
                    }
                ],
            )
            logger.info("✓ HTTP:80 → HTTPS:443 redirect")
        except ClientError as exc:
            logger.warning("HTTP redirect modify failed: %s", exc)

    app_config = {
        "spend_table": tables["spend_table"],
        "context_table": tables["context_table"],
        "usage_table": tables["usage_table"],
        "models_table": tables["models_table"],
        "gateway_url": gateway.get("gateway_url", ""),
        "inference_base_url": (
            os.environ.get("PUBLIC_INFERENCE_BASE_URL")
            or load_config().get("public_inference_base_url")
            or f"{gateway.get('gateway_url', '').rstrip('/')}/inference"
        ),
        "region": region,
        "project_name": project_name,
        "cognito_user_pool_id": COGNITO_USER_POOL_ID,
        "cognito_region": COGNITO_REGION or "ap-northeast-2",
    }

    # Prefer the public HTTPS hostname for Cognito SSO; fall back to ALB HTTP DNS.
    admin_url = ADMIN_UI_PUBLIC_URL or f"http://{alb['DNSName']}"
    if not admin_url.startswith("http"):
        admin_url = f"https://{admin_url}"
    callback_url = f"{admin_url}/api/auth/callback"
    logout_redirect = f"{admin_url}/"

    # Ensure Cognito Hosted UI accepts this ALB callback (if Cognito pool is known).
    if COGNITO_USER_POOL_ID and OIDC_CLIENT_ID:
        try:
            sync_cognito_admin_ui_callbacks(
                user_pool_id=COGNITO_USER_POOL_ID,
                client_id=OIDC_CLIENT_ID,
                callback_url=callback_url,
                logout_url=logout_redirect,
            )
        except Exception as exc:
            logger.warning("Cognito callback sync skipped/failed: %s", exc)

    if not (OIDC_CLIENT_ID and OIDC_AUTHORIZE_URL and OIDC_TOKEN_URL):
        logger.warning(
            "OIDC_CLIENT_ID / OIDC_AUTHORIZE_URL / OIDC_TOKEN_URL not fully set — "
            "admin-ui SSO will show 'SSO is not configured' until redeployed with them."
        )

    # Cognito rejects non-localhost http:// callbacks. Until ALB has HTTPS
    # (ACM + :443), enable DEV_LOGIN so the dashboard is usable over HTTP.
    allow_dev_login = os.environ.get("DEV_LOGIN_ENABLED", "").strip().lower()
    if not allow_dev_login:
        allow_dev_login = "true" if callback_url.startswith("http://") else "false"
    app_env = os.environ.get("APP_ENV", "development" if allow_dev_login == "true" else "production")

    env_vars = [
        {"name": "APP_CONFIG_JSON", "value": json.dumps(app_config)},
        {"name": "AWS_REGION", "value": region},
        {"name": "SPEND_TABLE", "value": tables["spend_table"]},
        {"name": "USAGE_TABLE", "value": tables["usage_table"]},
        {"name": "MODELS_TABLE", "value": tables["models_table"]},
        {"name": "PORT", "value": "3000"},
        {"name": "HOSTNAME", "value": "0.0.0.0"},
        # D1: no Aurora admin-api — identity resolved from JWT locally.
        {"name": "ADMIN_API_URL", "value": os.environ.get("ADMIN_API_URL", "disabled")},
        {"name": "D1_ALLOW_SSO_ADMIN", "value": os.environ.get("D1_ALLOW_SSO_ADMIN", "true")},
        {"name": "OIDC_GROUPS_CLAIM", "value": OIDC_GROUPS_CLAIM},
        {"name": "OIDC_SCOPES", "value": OIDC_SCOPES},
        {"name": "OIDC_REDIRECT_URI", "value": callback_url},
        {"name": "OIDC_LOGOUT_REDIRECT_URI", "value": logout_redirect},
        {"name": "APP_ENV", "value": app_env},
        {"name": "DEV_LOGIN_ENABLED", "value": allow_dev_login},
    ]
    if allow_dev_login == "true":
        logger.warning(
            "DEV_LOGIN_ENABLED=true (HTTP ALB). Cognito SSO needs an https:// callback — "
            "add ACM/:443 or a custom HTTPS domain, then set DEV_LOGIN_ENABLED=false."
        )
    optional_env = {
        "OIDC_CLIENT_ID": OIDC_CLIENT_ID,
        "OIDC_AUTHORIZE_URL": OIDC_AUTHORIZE_URL,
        "OIDC_TOKEN_URL": OIDC_TOKEN_URL,
        "OIDC_LOGOUT_URL": OIDC_LOGOUT_URL,
        "OIDC_IDENTITY_PROVIDER": OIDC_IDENTITY_PROVIDER,
        "ADMIN_GROUPS": ADMIN_GROUPS,
        "ADMIN_EMAILS": ADMIN_EMAILS,
        "COGNITO_USER_POOL_ID": COGNITO_USER_POOL_ID,
        "COGNITO_REGION": COGNITO_REGION or "ap-northeast-2",
    }
    for k, v in optional_env.items():
        if v:
            env_vars.append({"name": k, "value": v})

    task_family = f"task-for-{project_name}"
    container_name = "admin-ui"
    td = ecs_client.register_task_definition(
        family=task_family,
        networkMode="awsvpc",
        requiresCompatibilities=["FARGATE"],
        cpu="512",
        memory="1024",
        runtimePlatform={
            "cpuArchitecture": os.environ.get("ECS_CPU_ARCH", "ARM64"),
            "operatingSystemFamily": "LINUX",
        },
        executionRoleArn=ecs_roles["execution_role_arn"],
        taskRoleArn=ecs_roles["task_role_arn"],
        containerDefinitions=[
            {
                "name": container_name,
                "image": image_uri,
                "essential": True,
                "portMappings": [{"containerPort": 3000, "protocol": "tcp"}],
                "environment": env_vars,
                "logConfiguration": {
                    "logDriver": "awslogs",
                    "options": {
                        "awslogs-group": log_group,
                        "awslogs-region": region,
                        "awslogs-stream-prefix": "ecs",
                    },
                },
                "healthCheck": {
                    "command": [
                        "CMD-SHELL",
                        "wget -q --spider http://localhost:3000/api/health || exit 1",
                    ],
                    "interval": 30,
                    "timeout": 10,
                    "retries": 3,
                    "startPeriod": 60,
                },
            }
        ],
        tags=_ecs_tags(),
    )
    task_def_arn = td["taskDefinition"]["taskDefinitionArn"]
    logger.info("✓ Registered task definition: %s", task_def_arn)

    service_name = f"service-for-{project_name}"
    try:
        ecs_client.describe_services(
            cluster=cluster_name, services=[service_name]
        )
        svc_list = ecs_client.describe_services(
            cluster=cluster_name, services=[service_name]
        )["services"]
        exists = bool(svc_list and svc_list[0]["status"] != "INACTIVE")
    except ClientError:
        exists = False

    network_config = {
        "awsvpcConfiguration": {
            "subnets": vpc["subnet_ids"],
            "securityGroups": [sgs["ecs_sg_id"]],
            "assignPublicIp": "ENABLED",
        }
    }

    if exists:
        ecs_client.update_service(
            cluster=cluster_name,
            service=service_name,
            taskDefinition=task_def_arn,
            forceNewDeployment=True,
        )
        logger.info("✓ Updated ECS service: %s", service_name)
    else:
        try:
            ecs_client.create_service(
                cluster=cluster_name,
                serviceName=service_name,
                taskDefinition=task_def_arn,
                desiredCount=1,
                launchType="FARGATE",
                networkConfiguration=network_config,
                loadBalancers=[
                    {
                        "targetGroupArn": tg["TargetGroupArn"],
                        "containerName": container_name,
                        "containerPort": 3000,
                    }
                ],
                healthCheckGracePeriodSeconds=90,
                tags=_ecs_tags(),
            )
            logger.info("✓ Created ECS service: %s", service_name)
        except ClientError as exc:
            logger.error("create_service failed: %s", exc)
            raise

    return {
        "ecs_cluster": cluster_name,
        "ecs_service": service_name,
        "task_definition": task_def_arn,
        "admin_url": admin_url,
        "alb_dns": alb["DNSName"],
        "alb_http_url": f"http://{alb['DNSName']}",
        "acm_certificate_arn": cert_arn or ACM_CERTIFICATE_ARN,
        "log_group": log_group,
    }


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main() -> int:
    logger.info("=== %s installer ===", project_name)
    logger.info("Account=%s Region=%s", account_id, region)

    skip_docker = os.environ.get("SKIP_DOCKER", "").lower() in ("1", "true", "yes")

    gateway_role = create_gateway_execution_role()
    tables = create_ddb_tables()
    seed_default_models(tables["models_table"])
    interceptor_role = create_interceptor_role(tables["table_arns"])
    ecs_roles = create_ecs_roles(tables["table_arns"])
    lambdas = deploy_interceptors(tables, interceptor_role)
    gateway = create_or_get_gateway(gateway_role)
    attach_interceptors(
        gateway["gateway_id"],
        lambdas["request_interceptor_arn"],
        lambdas["response_interceptor_arn"],
    )

    ecr_uri = create_ecr_repository()
    if skip_docker:
        # Prefer the image URI recorded by a previous full install; fall back to :latest.
        prev = load_config().get("admin_image_uri") or f"{ecr_uri}:latest"
        image_uri = str(prev)
        logger.warning("SKIP_DOCKER=1 — reuse image %s and still update ECS", image_uri)
    else:
        image_uri = build_and_push_admin_ui(ecr_uri)

    ecs_info = deploy_ecs_admin_ui(
        image_uri=image_uri,
        ecs_roles=ecs_roles,
        tables=tables,
        gateway=gateway,
    )

    inference_base = f"{gateway['gateway_url'].rstrip('/')}/inference"
    config = {
        **load_config(),
        "gateway_id": gateway["gateway_id"],
        "gateway_url": gateway["gateway_url"],
        "gateway_arn": gateway.get("gateway_arn", ""),
        "inference_base_url": inference_base,
        "gateway_role_arn": gateway_role,
        "spend_table": tables["spend_table"],
        "context_table": tables["context_table"],
        "usage_table": tables["usage_table"],
        "models_table": tables["models_table"],
        "request_interceptor_arn": lambdas["request_interceptor_arn"],
        "response_interceptor_arn": lambdas["response_interceptor_arn"],
        "ecr_repository": ecr_uri,
        "admin_image_uri": image_uri,
        **ecs_info,
        "oidc_discovery_url": OIDC_DISCOVERY_URL,
        "oidc_client_id": OIDC_CLIENT_ID,
        "oidc_authorize_url": OIDC_AUTHORIZE_URL,
        "oidc_token_url": OIDC_TOKEN_URL,
        "cognito_user_pool_id": COGNITO_USER_POOL_ID,
        "admin_ui_public_url": ADMIN_UI_PUBLIC_URL,
        "user_claim": USER_CLAIM,
        "daily_budget_usd": DAILY_BUDGET_USD,
        "monthly_budget_usd": MONTHLY_BUDGET_USD,
    }
    save_config(config)

    logger.info("")
    logger.info("=== Done ===")
    logger.info("Inference base: %s", inference_base)
    logger.info("Admin URL:      %s", config.get("admin_url") or "(pending docker)")
    logger.info("Config:         %s", CONFIG_PATH)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        logger.exception("Installer failed")
        sys.exit(1)
