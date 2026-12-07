"""CFN custom resource: attach interceptors + create inference target.

Event ResourceProperties:
  GatewayId, RequestArn, ResponseArn, TargetName, ConnectorId

Create/Update:
  1. Ensure the inference target exists (create if missing, idempotent).
  2. UpdateGateway with the two interceptor configs.
Delete:
  1. UpdateGateway with interceptorConfigurations=[].
  2. DeleteGatewayTarget.
Delete never fails the stack — a stuck gateway must not block teardown.

The `inference` variant of targetConfiguration is not in the older
boto3 shipped with the python3.12 Lambda runtime (1.42.x — only knows
`mcp`). So CreateGatewayTarget is called via raw SigV4-signed HTTP.
Every other control-plane op still uses boto3.
"""
import json
import os
import urllib.request

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

REGION = os.environ["AWS_REGION"]
CONTROL_ENDPOINT = f"https://bedrock-agentcore-control.{REGION}.amazonaws.com"

control = boto3.client("bedrock-agentcore-control", region_name=REGION)
_creds = boto3.Session().get_credentials()

def _sigv4_request(method, path, body_obj=None):
    """SigV4-signed HTTPS call to bedrock-agentcore-control. Returns parsed JSON body.
    Bypasses boto3's client model so we can send targetConfiguration variants
    (like `inference`) that the Lambda runtime's older botocore doesn't know."""
    url = CONTROL_ENDPOINT + path
    body_str = json.dumps(body_obj) if body_obj is not None else ""
    aws_req = AWSRequest(method=method, url=url, data=body_str,
                          headers={"Content-Type": "application/json"} if body_obj else {})
    SigV4Auth(_creds, "bedrock-agentcore", REGION).add_auth(aws_req)
    req = urllib.request.Request(url, data=body_str.encode() if body_str else None,
                                  method=method, headers=dict(aws_req.headers))
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}

def _send(event, context, status, data=None, reason=""):
    body = json.dumps({
        "Status": status,
        "Reason": reason or f"See CloudWatch logs: {context.log_stream_name}",
        "PhysicalResourceId": event.get("PhysicalResourceId") or context.log_stream_name,
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data or {},
    }).encode()
    req = urllib.request.Request(
        event["ResponseURL"], data=body, method="PUT",
        headers={"Content-Type": "", "Content-Length": str(len(body))},
    )
    urllib.request.urlopen(req, timeout=15)

def _find_target(gw_id, name):
    paginator = control.get_paginator("list_gateway_targets")
    for page in paginator.paginate(gatewayIdentifier=gw_id):
        for t in page.get("items", []):
            if t.get("name") == name:
                return t
    return None

def _ensure_target(gw_id, name, connector_id):
    t = _find_target(gw_id, name)
    if t:
        return t["targetId"]
    resp = _sigv4_request(
        "POST", f"/gateways/{gw_id}/targets/",
        body_obj={
            "name": name,
            "targetConfiguration": {
                "inference": {"connector": {"source": {"connectorId": connector_id}}}
            },
            "credentialProviderConfigurations": [
                {"credentialProviderType": "GATEWAY_IAM_ROLE"}
            ],
        },
    )
    return resp["targetId"]

def _current_gw_body(gw_id):
    # UpdateGateway is a PUT — must re-send the whole gateway spec.
    # Use SigV4 for both get + put so we don't rely on boto3 knowing
    # the interceptorConfigurations field (older 1.42 runtime doesn't).
    gw = _sigv4_request("GET", f"/gateways/{gw_id}/")
    body = {
        "name": gw["name"],
        "roleArn": gw["roleArn"],
        "protocolType": gw["protocolType"],
        "authorizerType": gw["authorizerType"],
        "authorizerConfiguration": gw["authorizerConfiguration"],
    }
    if gw.get("protocolConfiguration"):
        body["protocolConfiguration"] = gw["protocolConfiguration"]
    if gw.get("exceptionLevel"):
        body["exceptionLevel"] = gw["exceptionLevel"]
    return body

def _attach(gw_id, req_arn, resp_arn):
    body = _current_gw_body(gw_id)
    body["interceptorConfigurations"] = [
        {"interceptor": {"lambda": {"arn": req_arn}},
         "interceptionPoints": ["REQUEST"],
         "inputConfiguration": {"passRequestHeaders": True}},
        {"interceptor": {"lambda": {"arn": resp_arn}},
         "interceptionPoints": ["RESPONSE"],
         "inputConfiguration": {"passRequestHeaders": True}},
    ]
    _sigv4_request("PUT", f"/gateways/{gw_id}/", body)

def _detach(gw_id):
    body = _current_gw_body(gw_id)
    # Omit interceptorConfigurations entirely (empty array is rejected
    # by the API — "value: 0, valid min length: 1"). Missing field
    # clears the list server-side.
    _sigv4_request("PUT", f"/gateways/{gw_id}/", body)

def handler(event, context):
    try:
        props = event["ResourceProperties"]
        gw_id = props["GatewayId"]
        req_arn = props["RequestArn"]
        resp_arn = props["ResponseArn"]
        target_name = props.get("TargetName", "bedrock-mantle")
        connector_id = props.get("ConnectorId", "bedrock-mantle")
        rtype = event["RequestType"]

        if rtype in ("Create", "Update"):
            target_id = _ensure_target(gw_id, target_name, connector_id)
            _attach(gw_id, req_arn, resp_arn)
            _send(event, context, "SUCCESS",
                  data={"TargetId": target_id, "GatewayId": gw_id})
            return

        if rtype == "Delete":
            # Detach first so in-flight requests don't hit a Lambda
            # that's about to be torn down.
            try:
                _detach(gw_id)
                print("detached interceptors")
            except Exception as e:
                print(f"detach ignored: {e}")

            # UpdateGateway briefly puts the gateway in UPDATING —
            # DeleteGatewayTarget rejects that state. Wait for READY.
            import time
            for _ in range(30):  # up to 60s
                try:
                    g = _sigv4_request("GET", f"/gateways/{gw_id}/")
                    if g.get("status") == "READY":
                        break
                except Exception:
                    pass
                time.sleep(2)

            # Delete target(s). Then poll until list-targets is empty —
            # CFN's Gateway resource-handler fails Delete if any target
            # exists (including in DELETING state).
            try:
                t = _find_target(gw_id, target_name)
                if t:
                    _sigv4_request("DELETE", f"/gateways/{gw_id}/targets/{t['targetId']}/")
                    print(f"delete_target submitted: {t['targetId']}")
            except Exception as e:
                print(f"delete_target ignored: {e}")

            # Poll until target list is empty. CFN's Gateway resource
            # will fail its own Delete if any target still exists
            # (including in DELETING state), so we have to fully drain
            # here. Loop bounded only by Lambda timeout — the send-
            # SUCCESS below runs unconditionally so we don't wedge
            # the stack in DELETE_FAILED (per AWS custom-resource
            # guidance, Delete should be best-effort).
            deadline = time.time() + 240  # ~4 min; Lambda timeout is 600s
            targets_remaining = []
            while time.time() < deadline:
                try:
                    lst = _sigv4_request("GET", f"/gateways/{gw_id}/targets/")
                    targets_remaining = lst.get("items", [])
                    if not targets_remaining:
                        print("all targets gone — Delete complete")
                        break
                except Exception as e:
                    print(f"list-targets during drain: {e}")
                time.sleep(3)

            if targets_remaining:
                # Log loudly so an operator watching CloudWatch sees
                # this. Still send SUCCESS to unblock stack delete —
                # the next Gateway-delete may fail, but at that point
                # the operator can delete targets manually and retry,
                # instead of also having to salvage a stuck custom-
                # resource in DELETE_FAILED.
                ids = ",".join(t.get("targetId", "?") for t in targets_remaining)
                print(f"WARN: targets still present after drain: {ids}. "
                      f"Gateway-delete will fail; run 'aws bedrock-agentcore-control "
                      f"delete-gateway-target' manually then retry stack delete.")
            _send(event, context, "SUCCESS")
            return

        _send(event, context, "FAILED", reason=f"Unknown RequestType {rtype}")
    except Exception as e:
        print(f"handler error: {e}")
        # Fail Create/Update loudly, but never block Delete.
        status = "SUCCESS" if event.get("RequestType") == "Delete" else "FAILED"
        _send(event, context, status, reason=str(e))

