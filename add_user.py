#!/usr/bin/env python3
"""Cognito 기반 사용자를 등록하고 AgentCore JWT를 발급합니다 (POC).

사용:
  python3 add_user.py user@example.com
  python3 add_user.py user@example.com --password 'MyPass_1234!'
  python3 add_user.py user@example.com --out ./user.jwt
  python3 add_user.py --list-groups

동작:
  - Cognito 사용자 생성 → 영구 비밀번호 설정 → 기본 그룹 배정
  - 기본 그룹: Claude_AWS_Users (없으면 생성). --group 으로 변경 가능
  - USER_PASSWORD_AUTH 로 access_token 발급 후 출력
  - AgentCore Gateway 는 VIRTUAL_KEY 가 아니라 Cognito JWT Bearer 를 사용

설정: application/config.json (또는 GATEWAY_CONFIG)
  cognito_user_pool_id
  oidc_cli_client_id (또는 oidc_client_id) — USER_PASSWORD_AUTH 허용 클라이언트
  inference_base_url — AgentCore /inference base
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import string
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TAG = "add_user"
DEFAULT_GROUP = "Claude_AWS_Users"


def log(msg: str) -> None:
    print(f"\033[1;36m[{TAG}]\033[0m {msg}")


def ok(msg: str) -> None:
    print(f"\033[1;32m[{TAG}]\033[0m {msg}")


def err(msg: str) -> None:
    print(f"\033[1;31m[{TAG}:err]\033[0m {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    err(msg)
    raise SystemExit(code)


def region_from_pool(pool: str) -> str:
    # ap-northeast-2_hFimiyp7i → ap-northeast-2
    if "_" in pool:
        return pool.split("_", 1)[0]
    return ""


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

    pool = (
        os.environ.get("COGNITO_USER_POOL_ID")
        or os.environ.get("USER_POOL_ID")
        or get("cognito_user_pool_id", "user_pool_id")
    )
    # Admin UI 클라이언트(PKCE)와 CLI 클라이언트(USER_PASSWORD_AUTH)를 구분한다.
    cli_client = (
        os.environ.get("OIDC_CLI_CLIENT_ID")
        or get("oidc_cli_client_id", "gateway_cli_client_id")
        or os.environ.get("OIDC_CLIENT_ID")
        or get("oidc_client_id", "client_id", "cognito_client_id")
    )
    ui_client = get("oidc_client_id", "admin_ui_client_id", "cognito_client_id")
    region = (
        os.environ.get("COGNITO_REGION")
        or get("cognito_region")
        or region_from_pool(pool)
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or get("region", "aws_region", default="ap-northeast-2")
    )
    prefix = os.environ.get("OIDC_GROUP_PREFIX") or get(
        "oidc_group_prefix", default="Claude_"
    )
    admin_group = os.environ.get("ADMIN_GROUP") or get(
        "admin_group", default="ClaudeAdmin"
    )
    default_group = os.environ.get("OIDC_DEFAULT_TEAM_GROUP") or get(
        "oidc_default_team_group", "default_team_group", default=DEFAULT_GROUP
    )
    admin_api = os.environ.get("ADMIN_API_URL") or get("admin_api_url")
    inference = get("inference_base_url", "anthropic_base_url", "gateway_url")
    discovery = get("oidc_discovery_url")
    spend_table = (
        os.environ.get("SPEND_TABLE")
        or get("spend_table", default="agentcore-llm-gateway-user-spend")
    )
    ddb_region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or get("region", "aws_region", default="us-west-2")
    )

    missing = [
        n
        for n, v in (
            ("cognito_user_pool_id", pool),
            ("oidc_cli_client_id / oidc_client_id", cli_client),
        )
        if not v
    ]
    if missing:
        die(f"{', '.join(missing)} 가 비어 있습니다. config.json 을 확인하세요: {path}")

    return {
        "config_path": str(path),
        "region": region,
        "user_pool_id": pool,
        "oidc_client_id": cli_client,
        "oidc_ui_client_id": ui_client,
        "oidc_group_prefix": prefix,
        "admin_group": admin_group,
        "default_group": default_group,
        "admin_api_url": admin_api.rstrip("/") if admin_api else "",
        "inference_base_url": inference.rstrip("/") if inference else "",
        "oidc_discovery_url": discovery,
        "spend_table": spend_table,
        "ddb_region": ddb_region,
    }


def normalize_email(value: str) -> str:
    email = value.strip()
    if not email:
        die("이메일이 비어 있습니다")
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        die(f"이메일 형식이 아닙니다: {email}")
    return email


def normalize_group(value: str, prefix: str, admin_group: str) -> str:
    name = value.strip()
    if not name:
        die("그룹명이 비어 있습니다")
    if name == admin_group:
        die(f"{admin_group} 은 팀 그룹이 아닙니다. --admin 을 쓰세요.")
    if not name.startswith(prefix):
        name = f"{prefix}{name}"
    return name


def gen_password() -> str:
    """Cognito 정책 충족: 대/소문자·숫자 필수 (최소 12자)."""
    lower = secrets.choice(string.ascii_lowercase)
    upper = secrets.choice(string.ascii_uppercase)
    digit = secrets.choice(string.digits)
    alphabet = string.ascii_letters + string.digits
    rest = "".join(secrets.choice(alphabet) for _ in range(13))
    chars = list(lower + upper + digit + rest)
    secrets.SystemRandom().shuffle(chars)
    return f"Us_{''.join(chars)}!"


def aws_json(args: list[str], region: str) -> dict:
    cmd = ["aws", "cognito-idp", *args, "--region", region, "--output", "json"]
    try:
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        die("aws CLI 가 필요합니다")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.output.strip() or str(e)) from e
    return json.loads(out) if out.strip() else {}


def aws_ok(args: list[str], region: str) -> bool:
    cmd = ["aws", "cognito-idp", *args, "--region", region, "--output", "json"]
    try:
        subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        return True
    except FileNotFoundError:
        die("aws CLI 가 필요합니다")
    except subprocess.CalledProcessError:
        return False


def list_pool_groups(pool: str, region: str) -> list[str]:
    data = aws_json(["list-groups", "--user-pool-id", pool], region)
    return [g["GroupName"] for g in data.get("Groups") or [] if g.get("GroupName")]


def ensure_group(pool: str, group: str, region: str) -> None:
    if aws_ok(["get-group", "--user-pool-id", pool, "--group-name", group], region):
        log(f"그룹 존재: {group}")
        return
    log(f"그룹 생성: {group}")
    aws_json(
        [
            "create-group",
            "--user-pool-id",
            pool,
            "--group-name",
            group,
            "--description",
            "POC default team (AWS)",
        ],
        region,
    )
    ok(f"그룹 생성 완료: {group}")


def user_groups(pool: str, email: str, region: str) -> list[str]:
    data = aws_json(
        ["admin-list-groups-for-user", "--user-pool-id", pool, "--username", email],
        region,
    )
    return [g["GroupName"] for g in data.get("Groups") or [] if g.get("GroupName")]


def create_user(pool: str, email: str, password: str, region: str) -> None:
    local = email.split("@", 1)[0]
    log("Cognito 사용자 생성 중...")
    aws_json(
        [
            "admin-create-user",
            "--user-pool-id",
            pool,
            "--username",
            email,
            "--user-attributes",
            f"Name=email,Value={email}",
            "Name=email_verified,Value=true",
            f"Name=name,Value={local}",
            "--temporary-password",
            password,
            "--message-action",
            "SUPPRESS",
        ],
        region,
    )
    log("영구 비밀번호 설정...")
    set_permanent_password(pool, email, password, region)


def set_permanent_password(pool: str, email: str, password: str, region: str) -> None:
    aws_json(
        [
            "admin-set-user-password",
            "--user-pool-id",
            pool,
            "--username",
            email,
            "--password",
            password,
            "--permanent",
        ],
        region,
    )


def add_to_group(pool: str, email: str, group: str, region: str) -> None:
    aws_json(
        [
            "admin-add-user-to-group",
            "--user-pool-id",
            pool,
            "--username",
            email,
            "--group-name",
            group,
        ],
        region,
    )


def get_user(pool: str, email: str, region: str) -> dict:
    return aws_json(
        ["admin-get-user", "--user-pool-id", pool, "--username", email],
        region,
    )


def user_attr(user: dict, name: str) -> str:
    for a in user.get("UserAttributes") or user.get("Attributes") or []:
        if a.get("Name") == name and a.get("Value"):
            return str(a["Value"])
    return ""


def sub_from_access_token(token: str) -> str:
    try:
        import base64

        parts = token.split(".")
        if len(parts) != 3:
            return ""
        pad = "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
        return str(payload.get("sub") or "")
    except Exception:
        return ""


def upsert_spend_email(
    *,
    spend_table: str,
    ddb_region: str,
    sub: str,
    email: str,
    daily_cap: float = 500.0,
    monthly_cap: float = 5000.0,
) -> None:
    """Map Cognito sub → email on SpendTable so Users page does not rely on ListUsers alone."""
    if not spend_table or not sub or not email:
        return
    import time

    pk = f"USER#{sub}"
    # Preserve existing spend counters; set email and default caps if missing.
    cmd = [
        "aws",
        "dynamodb",
        "update-item",
        "--region",
        ddb_region,
        "--table-name",
        spend_table,
        "--key",
        json.dumps({"pk": {"S": pk}}),
        "--update-expression",
        "SET email = :e, updated_at = :ts, "
        "daily_cap_usd = if_not_exists(daily_cap_usd, :d), "
        "monthly_cap_usd = if_not_exists(monthly_cap_usd, :m), "
        "daily_spend_usd = if_not_exists(daily_spend_usd, :z), "
        "monthly_spend_usd = if_not_exists(monthly_spend_usd, :z)",
        "--expression-attribute-values",
        json.dumps(
            {
                ":e": {"S": email},
                ":ts": {"N": str(int(time.time()))},
                ":z": {"N": "0"},
                ":d": {"N": str(daily_cap)},
                ":m": {"N": str(monthly_cap)},
            }
        ),
        "--output",
        "json",
    ]
    try:
        subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        die("aws CLI 가 필요합니다")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.output.strip() or str(e)) from e


def get_user_status(pool: str, email: str, region: str) -> str:
    return str(get_user(pool, email, region).get("UserStatus") or "")


def ensure_user_enabled(pool: str, email: str, region: str) -> None:
    """비활성 사용자는 initiate-auth 가 NotAuthorizedException(User is disabled) 난다."""
    data = get_user(pool, email, region)
    if data.get("Enabled", True):
        return
    log("사용자가 비활성 상태 — 활성화합니다")
    aws_json(
        ["admin-enable-user", "--user-pool-id", pool, "--username", email],
        region,
    )
    ok("사용자 활성화 완료")


def obtain_tokens(
    client_id: str, email: str, password: str, region: str
) -> tuple[str, str]:
    """USER_PASSWORD_AUTH → (access_token, id_token)."""
    data = aws_json(
        [
            "initiate-auth",
            "--auth-flow",
            "USER_PASSWORD_AUTH",
            "--client-id",
            client_id,
            "--auth-parameters",
            f"USERNAME={email},PASSWORD={password}",
        ],
        region,
    )
    if data.get("ChallengeName"):
        die(f"추가 챌린지가 필요합니다: ChallengeName={data.get('ChallengeName')}")
    result = data.get("AuthenticationResult") or {}
    access = result.get("AccessToken") or ""
    id_token = result.get("IdToken") or ""
    if not access and not id_token:
        die("AuthenticationResult 에 AccessToken/IdToken 이 없습니다")
    return access, id_token


def exchange_vk(admin_api: str, id_token: str) -> str:
    url = f"{admin_api}/v1/auth/exchange"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {id_token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        die(f"exchange 실패 HTTP {e.code}\n{detail}")
    except urllib.error.URLError as e:
        die(f"exchange 요청 실패: {e}")

    vk = body.get("virtual_key") or ""
    if not vk:
        die(f"응답에 virtual_key 가 없습니다: {body}")
    return vk


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Cognito 사용자를 등록하고 인증 키를 발급합니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "email",
        nargs="?",
        default="",
        help="사용자 이메일 (예: alice@example.com)",
    )
    p.add_argument(
        "--group",
        default="",
        help=f"Cognito 팀 그룹 (기본: {DEFAULT_GROUP}). "
        "Claude_ 접두사 없으면 자동 부착",
    )
    p.add_argument(
        "--password",
        default="",
        help="영구 비밀번호 (미지정 시 자동 생성/재설정)",
    )
    p.add_argument(
        "--admin",
        action="store_true",
        help="ClaudeAdmin 그룹에도 추가",
    )
    p.add_argument(
        "--out",
        default="",
        help="발급된 키(VK 우선, 없으면 access_token)를 저장할 파일 (mode 0600)",
    )
    p.add_argument(
        "--skip-key",
        action="store_true",
        help="토큰/VK 발급 생략 (사용자·그룹만)",
    )
    p.add_argument(
        "--list-groups",
        action="store_true",
        help="User Pool의 Cognito 그룹 목록 출력",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_config()
    os.environ.setdefault("AWS_REGION", cfg["region"])
    os.environ.setdefault("AWS_DEFAULT_REGION", cfg["region"])

    pool = cfg["user_pool_id"]
    region = cfg["region"]
    prefix = cfg["oidc_group_prefix"]
    admin_group = cfg["admin_group"]

    if args.list_groups:
        log(f"User Pool: {pool} ({region})")
        try:
            groups = list_pool_groups(pool, region)
        except RuntimeError as e:
            die(str(e))
        print("GroupName")
        print("---------")
        for g in groups:
            print(g)
        return

    if not args.email:
        die("이메일이 필요합니다\n  예: python3 add_user.py alice@example.com")

    email = normalize_email(args.email)
    team_group = normalize_group(
        args.group or cfg["default_group"], prefix, admin_group
    )

    log(f"config={cfg['config_path']}")
    log(f"region={region} pool={pool}")
    log(f"email={email} group={team_group} admin={args.admin}")

    try:
        ensure_group(pool, team_group, region)
    except RuntimeError as e:
        die(str(e))

    user_exists = aws_ok(
        ["admin-get-user", "--user-pool-id", pool, "--username", email],
        region,
    )

    password = args.password
    try:
        if not user_exists:
            if not password:
                password = gen_password()
            create_user(pool, email, password, region)
            ok("사용자 생성 완료")
        else:
            log("기존 사용자 — 그룹/키를 맞춥니다")
            if not password and not args.skip_key:
                password = gen_password()
                log("키 발급용 영구 비밀번호를 재설정합니다")
                set_permanent_password(pool, email, password, region)
            elif password:
                log("비밀번호 재설정...")
                set_permanent_password(pool, email, password, region)

        current = user_groups(pool, email, region)
        if team_group not in current:
            log(f"그룹 배정: {team_group}")
            add_to_group(pool, email, team_group, region)
        else:
            log(f"이미 그룹 소속: {team_group}")

        if args.admin:
            if admin_group not in current:
                ensure_group(pool, admin_group, region)
                log(f"Admin 그룹 배정: {admin_group}")
                add_to_group(pool, email, admin_group, region)
            else:
                log(f"이미 Admin 소속: {admin_group}")

        ensure_user_enabled(pool, email, region)
        status = get_user_status(pool, email, region)
        groups = user_groups(pool, email, region)
    except RuntimeError as e:
        die(str(e))

    groups_s = " ".join(groups) if groups else "(none)"
    ok(f"UserStatus={status} groups={groups_s}")

    access_token = ""
    id_token = ""
    virtual_key = ""

    if not args.skip_key:
        if not password:
            die("키 발급에는 비밀번호가 필요합니다 (--password 또는 신규 생성)")

        log(
            f"USER_PASSWORD_AUTH 로 토큰 요청 (client={cfg['oidc_client_id']})..."
        )
        try:
            access_token, id_token = obtain_tokens(
                cfg["oidc_client_id"], email, password, region
            )
        except RuntimeError as e:
            detail = str(e).strip() or "(no detail)"
            die(
                "initiate-auth 실패\n"
                f"  detail: {detail}\n"
                "  확인: 사용자 Enabled / 비밀번호 / "
                "oidc_cli_client_id 의 ALLOW_USER_PASSWORD_AUTH"
            )
        ok("토큰 발급 완료")

    # Map Cognito sub → email into SpendTable (Users dashboard display).
    sub = sub_from_access_token(access_token) if access_token else ""
    if not sub:
        try:
            sub = user_attr(get_user(pool, email, region), "sub")
        except RuntimeError as e:
            log(f"sub 조회 실패(건너뜀): {e}")
    if sub and cfg.get("spend_table"):
        try:
            upsert_spend_email(
                spend_table=cfg["spend_table"],
                ddb_region=cfg["ddb_region"],
                sub=sub,
                email=email,
            )
            ok(f"SpendTable 매핑: USER#{sub} → {email}")
        except RuntimeError as e:
            err(f"SpendTable email 매핑 실패: {e}")

    key_for_file = access_token

    print()
    print(f"  email:         {email}")
    if sub:
        print(f"  sub:           {sub}")
    print(f"  group:         {team_group}")
    if args.admin:
        print(f"  admin:         {admin_group}")
    if password:
        print(f"  password:      {password}")
    if access_token:
        print(f"  access_token:  {access_token}")
    print()
    if cfg["inference_base_url"]:
        print("  # AgentCore LLM (JWT Bearer)")
        print(f'  URL:  {cfg["inference_base_url"]}')
        print("  KEY:  <access_token 위 값 / auth-helper oidc-token.py>")
        print(f'  export ANTHROPIC_BASE_URL="{cfg["inference_base_url"]}"')
        if access_token:
            print(f"  export ANTHROPIC_AUTH_TOKEN='{access_token}'")
        print(f"  # 예: GET {cfg['inference_base_url']}/v1/models")
        print()
    print("  # 재발급")
    print(f"  python3 add_user.py {email} --group {team_group}")
    print()

    if args.out:
        if not key_for_file:
            die("--out 이 지정됐지만 저장할 키가 없습니다")
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(key_for_file + "\n")
        out.chmod(0o600)
        ok(f"키를 저장했습니다: {out}")


if __name__ == "__main__":
    main()
