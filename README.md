# AgentCore LLM Gateway (B + D1 Dashboard on ECS)

클라이언트가 **Amazon Bedrock AgentCore Gateway** `/inference`에 직결하고,  
**Request/Response Interceptor + DynamoDB**로 사용자별 토큰·비용·API limiting을 집행하며,  
**Admin Dashboard(D1)** 를 **ECS Fargate**에 올리는 프로젝트입니다.

인프라는 `claude-managed-agent/installer.py`와 같은 방식의 **boto3 `installer.py`** 로 설치하고,  
결과는 `application/config.json`에 기록합니다.

참고:

- 사전 검토: [`prestudy.md`](./prestudy.md)
- Interceptor / DDB 원장: [aws-samples/sample-agentcore-gateway-usage-interceptor](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor)
- Dashboard UI: `awsome-gw-federated-with-entra-id/admin-ui` (D1으로 슬림화)
- 설치 스크립트 스타일: `claude-managed-agent/installer.py` (+ ECS는 `strands-work` 패턴)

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
| 사용량 SoT | DDB ledger (Dashboard **D1**) |
| Admin UI | ECS Fargate + ALB (`admin-ui/`) |
| 설치 | `installer.py` → `application/config.json` |

### API path 구분 (서비스명 구분 없음)

| Path | 방언 |
|------|------|
| `/inference/v1/messages` | Anthropic Messages |
| `/inference/v1/responses` | OpenAI Responses |
| `/inference/v1/chat/completions` | OpenAI Chat Completions |
| `/inference/model/{model}/invoke` | Bedrock InvokeModel |

대시보드·원장 집계 축: **`user` × `api_path` × `model`**.  
claude-code / codex / cowork 같은 client 태그는 사용하지 않습니다.

### 범위 밖

- 팀별 거버넌스 / 팀 예산 배분
- Virtual Key(`vk-…`) 교환 (Gateway가 JWT를 직접 검증)
- awsome gateway-proxy LLM 프록시 유지
- BI 챗 / 모델 CRUD / Apps 정책 UI

---

## 2. 저장소 구조

```text
awsome-with-agentcore-gateway/
├── README.md                 ← 구현 설명 (본 문서)
├── prestudy.md               ← 방안 A/B/C · Dashboard 옵션 검토
├── installer.py              ← boto3 인프라 설치 (Gateway·DDB·Lambda·ECS)
├── uninstaller.py            ← 리소스 정리
├── requirements.txt
├── application/
│   └── config.json           ← installer가 기록 (gateway URL, 테이블, ECS URL …)
├── interceptors/             ← AgentCore Gateway REQUEST/RESPONSE Lambda 소스
│   ├── request_interceptor.py
│   ├── response_interceptor.py
│   ├── rollover.py
│   └── gateway_wiring.py
├── auth-helper/              ← OIDC 토큰 helper (샘플 기반)
├── admin-ui/                 ← Next.js D1 Dashboard (ECS 이미지)
│   ├── Dockerfile
│   └── src/ …
└── scripts/
    └── e2e_smoke_test.py     ← JWT → inference → DDB 스모크 테스트
```

---

## 3. Dashboard D1 (ECS)

### 3.1 UI 출처·슬림화

`awsome-gw-federated-with-entra-id/admin-ui`를 가져왔고, D1에 맞게 네비를 줄였습니다.

| 메뉴 | 경로 | 역할 |
|------|------|------|
| Overview | `/` | KPI, 비용 추이, model share, top spenders |
| Users | `/users` | 사용자별 사용량·cap (org 트리 아님 → spend 뷰로 개편) |
| Limits | `/rate-limits` | 사용자별 RPM/TPM·일/월 cap |
| Monitoring | `/monitoring` | 최근 호출·오류 (옵션) |

제거: Keys, Budgets(팀), Models CRUD, Apps, Chat, My.

### 3.2 데이터 경로 (D1)

기존 awsome은 `admin-api` → Aurora `usage_logs`였습니다.  
본 프로젝트는 **Interceptor가 쓰는 DynamoDB가 SoT**입니다.

```text
RESPONSE interceptor
  → SpendTable (USER#{id}: daily/monthly spend & caps)
  → Usage 이벤트 (요청 단위: path, model, tokens, cost)  [확장]
  → CloudWatch EMF (운영 알람)

admin-ui (ECS task role)
  → DynamoDB Query/Scan/GetItem
  → Overview / Users / Limits 화면
```

Next.js server actions·API route가 task role로 DDB를 읽도록 전환합니다  
(기존 `lib/actions/dashboard.ts`의 Aurora admin-api 호출을 DDB 클라이언트로 교체).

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
사용자 → 기존 IdP (Entra / Cognito federation 등)
      → access/id token
      → auth-helper 캐시 (또는 AgentCore Identity)
      → Gateway CUSTOM_JWT
```

- Inference: Gateway가 JWKS로 검증 (`discoveryUrl`, `allowedClients`).
- Admin UI: 동일 IdP(관리자 그룹/화이트리스트). ECS 앱의 OIDC 콜백 URL을 installer가 Cognito/IdP 설정과 `config.json`에 맞춤.
- **VK 발급 불필요.**

---

## 6. 설치 (`installer.py`)

`claude-managed-agent`와 같이 **한 스크립트 + config.json** 모델입니다.

```bash
cd awsome-with-agentcore-gateway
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
  "gateway_id": "...",
  "gateway_url": "https://....gateway.bedrock-agentcore....amazonaws.com",
  "inference_base_url": "https://.../inference",
  "spend_table": "agentcore-llm-gateway-user-spend",
  "context_table": "agentcore-llm-gateway-request-context",
  "usage_table": "agentcore-llm-gateway-usage",
  "ecs_cluster": "...",
  "ecs_service": "...",
  "admin_url": "https://alb-or-dns/...",
  "ecr_repository": "..."
}
```

제거:

```bash
python3 uninstaller.py
```

---

## 7. 클라이언트 연결

Gateway URL과 JWT helper만 맞추면 됩니다.

**Anthropic / Claude Code**

```bash
export ANTHROPIC_BASE_URL="<inference_base_url>"   # …/inference  (v1 없이)
export ANTHROPIC_AUTH_TOKEN="$(python3 auth-helper/oidc-token.py)"
```

`auth-helper/oidc-token.py` 는 아래 OIDC 환경변수가 필요합니다(캐시가 있으면 브라우저 수동 작업이 생략됩니다).

```bash
export AGENTCORE_OIDC_DISCOVERY_URL="<https://.../.well-known/openid-configuration>"
export AGENTCORE_OIDC_CLIENT_ID="<public_client_id>"
# export AGENTCORE_OIDC_SCOPES="openid profile email"   # optional
```

**OpenAI / Codex**

```toml
# ~/.codex/config.toml 예시
[model_providers.agentcore]
base_url = "<inference_base_url>/v1"   # 또는 responses 경로에 맞게
wire_api = "responses"
```

`application/config.json`의 `inference_base_url`을 사용하세요.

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

## 8. 구현 로드맵

| 단계 | 내용 | 상태 |
|------|------|------|
| 0 | prestudy · D1 채택 · B 직결 | 완료 |
| 1 | admin-ui 이식 · D1 네비 슬림화 | 완료 |
| 2 | interceptors 소스 적재 (샘플 기반) | 완료 |
| 3 | `installer.py` — DDB · Lambda · Gateway · ECS | 완료 |
| 4 | admin-ui → DDB 데이터 계층 (`lib/ddb`, `lib/ledger`, actions) | 완료 |
| 5 | Users 페이지를 spend/cap 뷰로 개편 | 완료 |
| 6 | api_path 차원 — REQUEST stash · RESPONSE UsageTable · Overview path share | 완료 |
| 7 | E2E: JWT → inference → DDB (스모크 테스트로 검증) | 완료 |
| 8 | rate-limits UI를 DDB cap/RPM에 연결 · 미사용 awsome 페이지 정리 | 예정 |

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

**AgentCore Gateway가 LLM 프록시**, **Interceptor+DDB가 사용자별 limiting·원장**, **ECS의 슬림 admin-ui가 D1 대시보드**이며, 전부 **`installer.py` → `application/config.json`** 으로 설치합니다.
