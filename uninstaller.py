#!/usr/bin/env python3
"""Tear down resources created by installer.py (best-effort)."""

from __future__ import annotations

import json
import logging
import os
import sys

import boto3
from botocore.exceptions import ClientError

WORKING_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(WORKING_DIR, "application", "config.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def load_config() -> dict:
    if not os.path.isfile(CONFIG_PATH):
        logger.error("No config at %s — nothing to uninstall", CONFIG_PATH)
        return {}
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    cfg = load_config()
    if not cfg:
        return 1

    region = cfg.get("region") or os.environ.get("AWS_REGION") or "us-west-2"
    project = cfg.get("project_name", "agentcore-llm-gateway")
    logger.info("Uninstall %s in %s (best-effort)", project, region)

    ecs = boto3.client("ecs", region_name=region)
    elbv2 = boto3.client("elbv2", region_name=region)
    lambda_client = boto3.client("lambda", region_name=region)
    ddb = boto3.client("dynamodb", region_name=region)

    # ECS service
    cluster = cfg.get("ecs_cluster")
    service = cfg.get("ecs_service")
    if cluster and service:
        try:
            ecs.update_service(
                cluster=cluster, service=service, desiredCount=0
            )
            ecs.delete_service(cluster=cluster, service=service, force=True)
            logger.info("✓ Deleted ECS service %s", service)
        except ClientError as exc:
            logger.warning("ECS service: %s", exc)

    # Lambdas
    for key in ("request_interceptor_arn", "response_interceptor_arn"):
        arn = cfg.get(key) or ""
        if not arn:
            continue
        name = arn.split(":function:")[-1]
        try:
            lambda_client.delete_function(FunctionName=name)
            logger.info("✓ Deleted Lambda %s", name)
        except ClientError as exc:
            logger.warning("Lambda %s: %s", name, exc)

    # DDB — retain by default (usage history). Set DELETE_TABLES=1 to drop.
    if os.environ.get("DELETE_TABLES", "").lower() in ("1", "true", "yes"):
        for key in ("spend_table", "context_table", "usage_table"):
            name = cfg.get(key)
            if not name:
                continue
            try:
                ddb.delete_table(TableName=name)
                logger.info("✓ Deleted table %s", name)
            except ClientError as exc:
                logger.warning("Table %s: %s", name, exc)
    else:
        logger.info(
            "Kept DynamoDB tables (set DELETE_TABLES=1 to drop). "
            "Gateway/ALB/ECR/IAM left for manual review."
        )

    logger.info(
        "Gateway, ALB, ECR, IAM roles are not auto-deleted "
        "(avoid accidental production loss). Delete via console/CLI if needed."
    )
    # Keep config for reference; rename
    bak = CONFIG_PATH + ".uninstalled"
    os.replace(CONFIG_PATH, bak)
    logger.info("Moved config → %s", bak)
    return 0


if __name__ == "__main__":
    sys.exit(main())
