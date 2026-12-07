# AgentCore LLM Gateway (Dashboard on ECS)

여기서 클라이언트는 **Amazon Bedrock AgentCore Gateway** `/inference`를 이용하여 LLM 모델을 사용할 수 있습니다.  
**Request/Response Interceptor + DynamoDB**로 사용자별 토큰·비용·API limiting을 집행하며,  
**ECS Fargate**로 **Admin Dashboard**를 구성하고 LLM Gateway의 현황을 모니터링합니다.

저장소명: `awsome-agentcore-gateway`  
GitHub: https://github.com/kyopark2014/awsome-agentcore-gateway  
(이전 로컬/원격명 `awsome-with-agentcore-gateway` 는 폐기 · 사용하지 않음)

참고:

- 사전 검토: [`prestudy.md`](./prestudy.md)
- Interceptor / DDB 예제: [aws-samples/sample-agentcore-gateway-usage-interceptor](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor)
- Dashboard UI: `admin-ui` (Overview / Users / Models / Limits / **Monitoring**)
- **SoT** = Source of Truth (진실의 원천 · 권위 있는 데이터/설정 원본)

---

## 1. 아키텍처

```text
Client (Claude Code / Codex / OpenAI SDK …)
   │  Authorization: Bearer <OIDC JWT>   ← 기존 발급 flow 유지, Identity 캐시
   ▼
AgentCore Gateway   https://{id}.gateway.bedrock-agentcore.{region}.amazonaws.com/inference/{path}
   ├─ CUSTOM_JWT inbound
   ├─ REQUEST interceptor  → DDB spend/cap 조회 → over-limit 시 403/429
   ├─ Inference Target     → bedrock-runtime / bedrock-mantle / openai / anthropic
   └─ RESPONSE interceptor → usage 파싱 → DDB 원장 ADD + CloudWatch EMF
                              차원: user × api_path × model

Admin (Browser)
   │  OIDC
   ▼
ALB → ECS Fargate (admin-ui Next.js :3000)
   │  IAM task role
   ▼
DynamoDB (SpendTable / RequestContext / Usage events)
```

| 구분 | 담당 |
|------|------|
| LLM 진입점 | AgentCore Gateway `/inference` (방안 **B**) |
| 사용자 토큰 관리 | JWT claim(`sub` 등) + Interceptor |
| API limiting | **DynamoDB** (필수; 이후 Valkey hot path 옵션) |
| 사용량 SoT (Source of Truth) | DDB ledger (Dashboard) |
| Admin UI | ECS Fargate + ALB (`admin-ui/`) |
| 설치 | `installer.py` → `application/config.json` |

### API path 구분 (서비스명 구분 없음)

| Path | 방언 |
|------|------|
| `/inference/v1/messages` | Anthropic Messages |
| `/inference/v1/responses` | OpenAI Responses |
| `/inference/v1/chat/completions` | OpenAI Chat Completions |
| `/inference/model/{model}/invoke` | Bedrock InvokeModel |

대시보드·원장 집계 축: `user` **×** `api_path` **×** `model`.  
Overview **Provider share** 는 `api_path` 방언으로 제공사를 묶습니다  
(`/v1/messages`→Anthropic, `/v1/responses`·`/v1/chat/completions`→OpenAI, `/model/…/invoke`→Bedrock).  
claude-code / codex / cowork 같은 client 태그는 사용하지 않습니다.

### 범위 밖

- 팀별 거버넌스 / 팀 예산 배분
- 별도 API 키 발급·교환 레이어 (Gateway가 JWT를 직접 검증)
- BI 챗 / Apps 정책 UI

---

## 2. 저장소 구조

```text
awsome-agentcore-gateway/
├── README.md                 ← 구현 설명 (본 문서, 민감값 마스킹)
├── cheat-sheet.md             ← 로컬 전용 실서버 치트시트 (.gitignore)
├── prestudy.md               ← 방안 A/B/C · Dashboard 옵션 검토
├── installer.py              ← boto3 인프라 설치 (Gateway·DDB·Lambda·ECS)
├── uninstaller.py            ← 리소스 정리
├── add_user.py               ← Cognito 사용자 생성 + JWT 발급
├── add_model.py              ← DynamoDB Models alias 등록/조회/활성
├── requirements.txt
├── application/
│   └── config.json           ← installer가 기록 (gitignore · 실값 SoT)
├── interceptors/             ← AgentCore Gateway REQUEST/RESPONSE Lambda 소스
│   ├── request_interceptor.py
│   ├── response_interceptor.py
│   ├── default_models.json   ← Models 테이블 시드
│   ├── rollover.py
│   └── gateway_wiring.py
├── auth-helper/              ← OIDC 토큰 helper (샘플 기반)
├── admin-ui/                 ← Next.js Dashboard (ECS 이미지)
│   ├── Dockerfile
│   └── src/ …
└── scripts/
    └── e2e_smoke_test.py     ← JWT → inference → DDB 스모크 테스트
```

---

## 3. Dashboard (ECS)

### 3.1 UI 구성

| 메뉴 | 경로 | 역할 |
|------|------|------|
| Overview | `/` | KPI, 비용 추이, model/provider share, top spenders |
| Users | `/users` | 사용자별 사용량·cap 현황 (SpendTable, 읽기 전용) |
| Models | `/models` | alias · provider_model_id · 가격 |
| Limits | `/rate-limits` | 사용자별 일/월 cap 편집 |
| Monitoring | `/monitoring` | 최근 1h 집계·Event Log (UsageTable, ~15s 폴링) |

### 3.2 데이터 경로

본 프로젝트는 **Interceptor가 쓰는 DynamoDB가 SoT(Source of Truth)**입니다.

```text
RESPONSE interceptor
  → SpendTable (USER#{id}: daily/monthly spend & caps)
  → Usage 이벤트 (요청 단위: path, model, tokens, cost)  [확장]
  → CloudWatch EMF (운영 알람)

admin-ui (ECS task role)
  → DynamoDB Query/Scan/GetItem
  → Overview / Users / Limits 화면
```

Next.js server actions·API route가 ECS task role로 DynamoDB를 읽습니다.

### 3.3 ECS 배포 형태

| 항목 | 값 |
|------|-----|
| 컴퓨트 | ECS Fargate (arm64 권장) |
| 이미지 | `admin-ui/Dockerfile` → ECR |
| 진입 | ALB → target group → 컨테이너 `:3000` |
| 설정 | `APP_CONFIG_JSON` 또는 환경변수 (`SPEND_TABLE`, OIDC, region) |
| 권한 | Task role: `dynamodb:GetItem/Query/UpdateItem/Scan` on spend tables |
| 헬스 | `GET /api/health` |

`installer.py`가 VPC(또는 기존 VPC 재사용) · SG · ALB · ECR · Task Definition · Service를 생성하고  
CloudFront는 초기 MVP에서 생략할 수 있습니다(ALB HTTPS 또는 HTTP 개발용).

---

## 모니터링

Dashboard 메뉴 **모니터링** (`/monitoring`)은 Overview(비용·예산 KPI)와 달리,  
**실시간 요청 건강도**를 보는 화면입니다. SSE/스트림이 아니라 **UsageTable을 ~15초 간격으로 폴링**합니다.

### 데이터 흐름

```text
RESPONSE interceptor
  → UsageTable 이벤트 기록
      (user, api_path, model, tokens, cost,
       status_code, ok, latency_ms, …)
  → admin-ui `/monitoring`
      server action이 UsageTable Query/Scan 집계
```

| 구분 | Overview (`/`) | 모니터링 (`/monitoring`) |
|------|----------------|--------------------------|
| SoT | SpendTable (+ Usage 보조) | **UsageTable** |
| 초점 | 월간 비용·예산·share | 최근 요청 성공/실패·지연 |
| 갱신 | 페이지 로드 시 | **~15s 자동 새로고침** |

### 화면 구성

| 영역 | 집계 창 | 내용 |
|------|---------|------|
| Overview KPI | 최근 **1시간** | 요청 수, 성공률, 평균/P95 latency, 활성 모델 수 |
| Model health | 최근 1시간 | 모델별 요청·평균 latency·에러 |
| Top users | 최근 1시간 | 사용량 상위 사용자 |
| Event Log | 최근 **24시간** | 요청 단위 타임라인 (status / latency / path / model) |

요청·응답 Interceptor가 usage 이벤트에 `status_code` · `ok` · `latency_ms`를 남기고,  
admin-ui는 이를 읽어 집계합니다. Body 로깅은 MVP에서 기본 비활성입니다.

---

## 4. Interceptor + DynamoDB (usage-interceptor 샘플)

소스: `interceptors/` (샘플 CFN ZipFile에서 추출·유지보수).

| Lambda | 역할 |
|--------|------|
| REQUEST | JWT claim → user, DDB cap 조회, over-budget면 차단, REQUEST_ID→user 컨텍스트 저장, (옵션) model allowlist |
| RESPONSE | usage 추출, cost 계산, spend ADD, EMF emit, **api_path** 기록 |
| Rollover | 일/월 카운터 아카이브(S3) 후 리셋 |

### DDB 스키마 (핵심)

| 테이블 | 키 | 용도 |
|--------|-----|------|
| SpendTable | `pk = USER#{user}` | daily/monthly spend·cap |
| RequestContextTable | `REQUEST_ID` (+ TTL) | REQUEST→RESPONSE 신원 연결 |
| UsageTable (본 프로젝트 확장) | `pk = USER#{user}`, `sk = TS#{iso}#{id}` | path/model/tokens drill-down |

Admin Limits UI는 SpendTable의 `daily_cap_usd` / `monthly_cap_usd` (및 RPM 필드를 확장)를 편집합니다.  
REQUEST interceptor는 ≤60s 캐시 후 반영(샘플과 동일).

---

## 5. 인증

```text
사용자 → Cognito (Hosted UI / USER_PASSWORD_AUTH)
      → access/id token
      → auth-helper 캐시 (또는 AgentCore Identity)
      → Gateway CUSTOM_JWT
```

- Inference: Gateway가 JWKS로 검증 (`discoveryUrl`, `allowedClients`).
- Admin UI (브라우저 SSO): Cognito **Hosted UI** Authorization Code.  
상세 값은 [Dashboard 설정](#dashboard-설정) 참고.
- 별도 API 키 발급은 없습니다. JWT만 사용합니다.

---

## Dashboard 설정

현재 배포된 Admin Dashboard(ECS + Cognito SSO) 설정입니다.  
**계정 ID · Cognito client · ACM ARN · ALB/CloudFront ID 등 실값은 gitignore된** `cheat-sheet.md` **/** `application/config.json` **을 보세요.**

### URL

| 용도 | 값 |
|------|-----|
| Dashboard | https://agentcore-admin.my-agentic-ai.click |
| 로그인 | https://agentcore-admin.my-agentic-ai.click/api/auth/login |
| Health | https://agentcore-admin.my-agentic-ai.click/api/health |
| ALB (원본) | `alb-agentcore-llm-gateway-*********.us-west-2.elb.amazonaws.com` |

HTTP(`:80`)는 HTTPS(`:443`)로 301 리다이렉트됩니다.

### HTTPS / DNS

| 항목 | 값 |
|------|-----|
| Admin 도메인 | `agentcore-admin.my-agentic-ai.click` |
| Inference 도메인 | `agentcore-llm.my-agentic-ai.click` |
| ACM Admin (us-west-2) | `arn:aws:acm:us-west-2:************:certificate/********-****-****-****-************` |
| ACM Inference (us-east-1 / CloudFront) | `arn:aws:acm:us-east-1:************:certificate/********-****-****-****-************` |
| DNS | Route53 `my-agentic-ai.click` (`Z***************`) |
| Admin | A/AAAA alias → ALB |
| Inference | A/AAAA alias → CloudFront `E***********` (`******.cloudfront.net`) |
| ALB listener | HTTPS:443 (forward) · HTTP:80 → HTTPS redirect |

### Cognito SSO

| 항목 | 값 |
|------|-----|
| User Pool | `ap-northeast-2_********` (`llm-gateway-prod-userpool`) |
| App Client | `**************************` (Cognito Hosted UI / 이메일·비밀번호) |
| Hosted UI domain | `llm-gateway-prod-vanilla-auth-************.auth.ap-northeast-2.amazoncognito.com` |
| Authorize | `…/oauth2/authorize` |
| Token | `…/oauth2/token` |
| Logout | `…/logout` |
| Callback | `https://agentcore-admin.my-agentic-ai.click/api/auth/callback` |
| Logout redirect | `https://agentcore-admin.my-agentic-ai.click/` |

Cognito는 localhost를 제외한 `http://` 콜백을 거부합니다. 반드시 HTTPS 공개 URL을 사용합니다.

### ECS / 데이터

| 항목 | 값 |
|------|-----|
| Cluster | `cluster-for-agentcore-llm-gateway` |
| Service | `service-for-agentcore-llm-gateway` |
| Region | `us-west-2` |
| SpendTable | `agentcore-llm-gateway-user-spend` |
| UsageTable | `agentcore-llm-gateway-usage` |
| ContextTable | `agentcore-llm-gateway-request-context` |

`ADMIN_API_URL=disabled` 이고, 역할은 JWT 로컬 판정입니다  
(`D1_ALLOW_SSO_ADMIN=true` 기본, 또는 `ADMIN_GROUPS` / `ADMIN_EMAILS`).

### installer 재배포 env

실값은 `cheat-sheet.md` 또는 `application/config.json` 에서 복사하세요.

```bash
export AWS_REGION=us-west-2
export OIDC_CLIENT_ID="<admin_ui_app_client_id>"
export OIDC_IDENTITY_PROVIDER="COGNITO"
export OIDC_AUTHORIZE_URL="https://<cognito_hosted_ui_domain>/oauth2/authorize"
export OIDC_TOKEN_URL="https://<cognito_hosted_ui_domain>/oauth2/token"
export OIDC_LOGOUT_URL="https://<cognito_hosted_ui_domain>/logout"
export COGNITO_USER_POOL_ID="<region>_<pool_id>"
export COGNITO_REGION="ap-northeast-2"
export ADMIN_UI_PUBLIC_URL="https://agentcore-admin.my-agentic-ai.click"
export ACM_CERTIFICATE_ARN="arn:aws:acm:us-west-2:<account_id>:certificate/<uuid>"
export ADMIN_API_URL=disabled
export DEV_LOGIN_ENABLED=false

# 이미지 재사용 시
SKIP_DOCKER=1 python3 installer.py
```

결과는 `application/config.json`의 `admin_url` / `oidc_*` / `acm_certificate_arn` 에 기록됩니다.

### 구현된 Dashboard

아래와 같이 대시보드, 사용자, 모델 관리, Rate Limits, 모니터링으로 구성됩니다.

<img width="256" height="273" alt="image" src="https://github.com/user-attachments/assets/b18a9235-f2a3-4fa7-8524-dc2c4fc2df59" />

대시보드에서는 이번달 사용량, 예산 사용률, 평균비용, 요청수, 토큰수, 활성 사용자에 대한 정보를 확인할 수 있습니다. 또 모델별 점유율도 확인이 가능합니다.

<img width="911" height="728" alt="image" src="https://github.com/user-attachments/assets/4a18ecc9-0657-418d-8375-dd604c072741" />

Top user와 모델 제공자에 대한 정보도 확인이 가능합니다.

<img width="903" height="556" alt="image" src="https://github.com/user-attachments/assets/a5a27019-8d3c-48bd-b152-1eb9a2d2cf6c" />

**Users**에서는 사용자별 현황을 확인합니다.

<img width="927" height="252" alt="image" src="https://github.com/user-attachments/assets/35262186-43ee-4f68-8fb2-9062c4d1f4c4" />

모델 관리에서는 모델 현황을 확인하고 추가할 수 있습니다.

<img width="916" height="494" alt="image" src="https://github.com/user-attachments/assets/16e9c2e3-10b3-4e36-a776-7cecb96a8f01" />

**Limits**에서 전체 예산과 사용량을 확인할 수 있고 사용자별로 daily, monthly를 설정할 수 있습니다.

<img width="926" height="608" alt="image" src="https://github.com/user-attachments/assets/4d709c27-c7bb-4776-8cc2-c2344f92101e" />

모니터링에서는 최근 1시간 또는 24시간에 대한 모델 현황을 확인합니다.

<img width="918" height="710" alt="image" src="https://github.com/user-attachments/assets/21c52998-1e10-431a-81b4-02a771fcbc22" />


---

## 6. 설치 (`installer.py`)

`claude-managed-agent`와 같이 **한 스크립트 + config.json** 모델입니다.

```bash
cd awsome-agentcore-gateway
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export AWS_REGION=us-west-2   # 또는 ap-northeast-2
python3 installer.py
```

### 설치 단계 (요약)

1. IAM — Gateway 실행 롤, Interceptor 롤, ECS task/execution 롤
2. DynamoDB — Spend / RequestContext / Usage
3. Lambda — `interceptors/*.py` 패키징·배포, (옵션) provisioned concurrency
4. AgentCore Gateway — CUSTOM_JWT, Inference Target(`bedrock-runtime` 등), interceptor attach
5. ECR + Docker build/push — `admin-ui/`
6. ECS — Cluster, Task Definition, Fargate Service, ALB Target Group
7. `application/config.json` 기록

```json
{
  "project_name": "agentcore-llm-gateway",
  "region": "us-west-2",
  "gateway_id": "<gateway_id>",
  "gateway_url": "https://<gateway_id>.gateway.bedrock-agentcore.<region>.amazonaws.com",
  "inference_base_url": "https://…/inference",
  "spend_table": "agentcore-llm-gateway-user-spend",
  "context_table": "agentcore-llm-gateway-request-context",
  "usage_table": "agentcore-llm-gateway-usage",
  "ecs_cluster": "…",
  "ecs_service": "…",
  "admin_url": "https://agentcore-admin.my-agentic-ai.click",
  "acm_certificate_arn": "arn:aws:acm:us-west-2:<account_id>:certificate/<uuid>",
  "ecr_repository": "…"
}
```

제거:

```bash
python3 uninstaller.py
```

---

## 접속 방법

AgentCore LLM 은 **Cognito JWT Bearer** 로 접속합니다.

### 엔드포인트

| 용도 | 값 |
|------|-----|
| Inference base (권장) | `https://agentcore-llm.my-agentic-ai.click` |
| 모델 목록 | `GET …/v1/models` |
| Anthropic Messages | `POST …/v1/messages` |
| Admin Dashboard | https://agentcore-admin.my-agentic-ai.click |
| Admin 로그인 | https://agentcore-admin.my-agentic-ai.click/api/auth/login |
| 모델 관리 | https://agentcore-admin.my-agentic-ai.click/models |
| Gateway 원본 (직접) | `https://<gateway_id>.gateway.bedrock-agentcore.us-west-2.amazonaws.com/inference` |

커스텀 도메인은 CloudFront → Gateway `/inference` 프록시입니다.  
앱/Claude에는 **짧은 URL** (`agentcore-llm.my-agentic-ai.click`) 을 쓰세요.

`/v1/models` 는 Dashboard **모델 관리**에 등록된 ACTIVE alias만 반환합니다  
(`claude-sonnet-5`, `kimi-k2` 등).  
요청의 `model` alias는 Interceptor가 Bedrock `provider_model_id`로 재작성합니다.

### 1) Cognito 사용자 생성 + JWT 발급

```bash
python3 add_user.py user@example.com
# 또는 비밀번호 지정
python3 add_user.py user@example.com --password 'YourPass_1234!'
```

- 기본 그룹: `Claude_AWS_Users` (없으면 생성)
- 출력: `password`, `access_token`, Cognito `sub`
- SpendTable에 `USER#{sub}.email` 매핑을 기록 → Users 페이지에 이메일이 바로 표시됩니다
- Admin UI 권한까지 필요하면 `--admin` (`ClaudeAdmin`)

### 1-b) 모델 alias 등록 (`add_model.py`)

Models SoT는 DynamoDB `models_table`(`agentcore-llm-gateway-models`)입니다.  
installer가 `interceptors/default_models.json`을 시드하고, 추가 모델은 CLI로 등록합니다.

```bash
python3 add_model.py --list

python3 add_model.py claude-sonnet-4-6 \
  --preset bedrock \
  --provider-model-id global.anthropic.claude-sonnet-4-6 \
  --input-price 0.003 --output-price 0.015

python3 add_model.py claude-sonnet-4-6 --deactivate
python3 add_model.py claude-sonnet-4-6 --activate
```

REQUEST interceptor는 ACTIVE alias → `provider_model_id`로 재작성하며, 가격 캐시는 ≤60s입니다.

### 2) 앱 / LLM Gateway 설정 UI

| 항목 | 값 |
|------|-----|
| URL | `https://agentcore-llm.my-agentic-ai.click` |
| KEY | Cognito `access_token` (JWT) |

확인:

```bash
curl -sS -H "Authorization: Bearer <access_token>" \
  "https://agentcore-llm.my-agentic-ai.click/v1/models" | head
```

### 3) Claude Code

**중요:** 셸에서 `export ANTHROPIC_BASE_URL=...` 만 하면 **안 됩니다.**  
Claude Code 는 `~/.claude/settings.json` 의 `env` / `apiKeyHelper` 가 우선합니다.

세션을 **재시작**한 뒤 이 폴더에서 Claude Code 를 실행하세요.

또는 글로벌 `~/.claude/settings.json` 을 아래처럼 바꿉니다.

```json
{
  "apiKeyHelper": "<repo>/auth-helper/oidc-token.py",
  "env": {
    "ANTHROPIC_BASE_URL": "https://agentcore-llm.my-agentic-ai.click",
    "AGENTCORE_OIDC_DISCOVERY_URL": "https://cognito-idp.ap-northeast-2.amazonaws.com/<user_pool_id>/.well-known/openid-configuration",
    "AGENTCORE_OIDC_CLIENT_ID": "<cli_public_client_id>"
  }
}
```

셸에서도 맞춰 두려면:

```bash
unset ANTHROPIC_AUTH_TOKEN
export AGENTCORE_OIDC_DISCOVERY_URL="https://cognito-idp.ap-northeast-2.amazonaws.com/<user_pool_id>/.well-known/openid-configuration"
export AGENTCORE_OIDC_CLIENT_ID="<cli_public_client_id>"
export ANTHROPIC_BASE_URL="https://agentcore-llm.my-agentic-ai.click"
```

`apiKeyHelper` 는 **oidc-token.py** 여야 합니다.  
`ANTHROPIC_AUTH_TOKEN` 과 `apiKeyHelper` 를 동시에 쓰지 마세요.

### 4) Admin UI (브라우저)

1. https://agentcore-admin.my-agentic-ai.click/api/auth/login
2. Cognito **이메일/비밀번호** 로그인
3. `add_user.py` 로 만든 계정 사용

### 5) OpenAI / Codex

```toml
# ~/.codex/config.toml 예시
[model_providers.agentcore]
base_url = "https://agentcore-llm.my-agentic-ai.click/v1"
wire_api = "responses"
```

### 7.1 E2E 스모크 테스트 (JWT → inference → DDB)

설치(`installer.py`) 완료 후 `application/config.json`이 채워져 있어야 합니다. 아래 스모크 테스트는
Interceptor가 `SpendTable / UsageTable`에 실제로 쓰기 했는지만 확인합니다(대시보드는 읽기 전용).

```bash
export AWS_REGION="<...>"
export AGENTCORE_OIDC_DISCOVERY_URL="<https://.../.well-known/openid-configuration>"
export AGENTCORE_OIDC_CLIENT_ID="<public_client_id>"
export PRICE_TABLE_JSON='{"anthropic.claude-sonnet-5-5":{"in":3,"out":15,"cache_read":0,"cache_write_5m":0,"cache_write_1h":0}}'

# optional (기본값: PRICE_TABLE_JSON의 첫 키로 자동 선택)
export TEST_MODEL="claude-sonnet-5-5"
# export TEST_PATH="/v1/messages"   # 또는 "/v1/responses"

python3 scripts/e2e_smoke_test.py
```

---

## API Key의 유효시간

클라이언트가 쓰는 “키”는 Cognito **JWT**(Bearer access token)이며,  
Cognito App Client의 토큰 수명이 유효시간입니다.

### Cognito 토큰 수명 (현재 배포)

| 토큰 | Inference (CLI app client) | Admin Dashboard app client |
|------|----------------------------|----------------------------|
| Access token | **1시간** | **1시간** |
| ID token | **1시간** | **1시간** |
| Refresh token | **7일** | **1일** |

### 다시 로그인하지 않고 유지되는 시간

| 사용 방식 | 재로그인(브라우저) 없이 유지 | 비고 |
|-----------|------------------------------|------|
| Claude / Codex + `auth-helper/oidc-token.py` (`apiKeyHelper`) | 최대 **약 7일** | Access 만료 시 Refresh로 조용히 갱신. Refresh 만료 시 브라우저 로그인 |
| Admin Dashboard (Hosted UI SSO) | 최대 **약 1일** | Admin Refresh = 1일 |
| 고정 JWT만 사용 (`ANTHROPIC_AUTH_TOKEN=…`, `add_user.py`로 받은 access_token을 그대로 export) | **1시간** | 자동 갱신 없음. 만료 후 401 |

권장: Inference는 `oidc-token.py`로 Access를 갱신하세요.  
정적 Bearer를 붙이면 1시간마다 토큰을 다시 발급해야 합니다.  
실측·client id 등 상세 값은 로컬 `cheat-sheet.md`를 참고하세요.

---

## 8. 구현 로드맵

| 단계 | 내용 | 상태 |
|------|------|------|
| 0 | prestudy · Dashboard 채택 · B 직결 | 완료 |
| 1 | admin-ui 이식 · Dashboard 네비 슬림화 | 완료 |
| 2 | interceptors 소스 적재 (샘플 기반) | 완료 |
| 3 | `installer.py` — DDB · Lambda · Gateway · ECS | 완료 |
| 4 | admin-ui → DDB 데이터 계층 (`lib/ddb`, `lib/ledger`, actions) | 완료 |
| 5 | Users 페이지를 spend/cap 뷰로 개편 | 완료 |
| 6 | api_path 차원 — REQUEST stash · RESPONSE UsageTable · Overview provider share | 완료 |
| 7 | E2E: JWT → inference → DDB (스모크 테스트로 검증) | 완료 |
| 8 | rate-limits UI를 DDB cap/RPM에 연결 · 미사용 페이지 정리 | 예정 |
| 9 | Monitoring MVP — UsageTable status/latency + /monitoring 폴링 | 완료 |

---

## 9. 로컬 개발 (Dashboard만)

```bash
cd admin-ui
npm ci
# .env.local: OIDC + SPEND_TABLE (또는 mock)
npm run dev
```

ECS와 동일하게 `output: 'standalone'` Docker 빌드를 사용합니다.

---

## 10. 한 줄 요약

**AgentCore Gateway가 LLM 프록시**, **Interceptor+DDB가 사용자별 limiting·원장**, **ECS의 슬림 admin-ui가 Dashboard**이며, 전부 `installer.py` **→** `application/config.json` 으로 설치합니다.
