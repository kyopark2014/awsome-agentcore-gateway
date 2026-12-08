# AgentCore LLM Gateway (Dashboard on ECS)

여기서 클라이언트는 **Amazon Bedrock AgentCore Gateway** `/inference`를 이용하여 LLM 모델을 사용할 수 있습니다. **Request/Response Interceptor + DynamoDB**로 사용자별 토큰·비용·API limiting을 집행하며, **ECS Fargate**로 **Admin Dashboard**를 구성하고 LLM Gateway의 현황을 모니터링합니다.

저장소명: `awsome-agentcore-gateway`  
GitHub: https://github.com/kyopark2014/awsome-agentcore-gateway  

참고:

- 사전 검토: [`prestudy.md`](./prestudy.md)
- Interceptor / DDB 예제: [aws-samples/sample-agentcore-gateway-usage-interceptor](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor)

---

## 1. 아키텍처

클라이언트 SDK는 Cognito(OIDC) JWT로 **AgentCore Gateway** `/inference`에 접속합니다. Gateway는 **CUSTOM_JWT**로 인바운드를 검증하고, **REQUEST/RESPONSE Interceptor(Lambda)** 가 DynamoDB 예산·원장을 집행한 뒤 **Inference Target**(현재 `bedrock-runtime` connector)으로 모델을 호출합니다. 관리자는 ALB → ECS Fargate(`admin-ui`)에서 동일 DDB SoT를 조회합니다.

```mermaid
flowchart TB
  subgraph Clients["Clients"]
    SDK["Claude Code / Codex / OpenAI SDK / Anthropic SDK"]
  end

  subgraph Auth["Identity"]
    COG["Cognito User Pool OIDC JWT"]
  end

  subgraph GW["AgentCore Gateway /inference"]
    JWT["CUSTOM_JWT inbound"]
    REQ["REQUEST interceptor Lambda"]
    INF["Inference Target connector bedrock-runtime"]
    RES["RESPONSE interceptor Lambda"]
  end

  subgraph LLM["Model providers"]
    BR["Amazon Bedrock Runtime InvokeModel"]
    EXT["Optional Provider targets openai / anthropic / Gemini …"]
  end

  subgraph Data["DynamoDB SoT"]
    SPEND["SpendTable caps and spend"]
    CTX["RequestContext stash"]
    USAGE["Usage events Monitoring"]
  end

  subgraph Ops["Observability"]
    CW["CloudWatch EMF user x api_path x model"]
  end

  subgraph Admin["Admin Dashboard"]
    BRW["Browser OIDC"]
    ALB["ALB"]
    ECS["ECS Fargate admin-ui Next.js"]
  end

  SDK -->|"Bearer JWT"| JWT
  COG -.->|"issue / JWKS"| JWT
  JWT --> REQ
  REQ -->|"spend / cap lookup"| SPEND
  REQ -->|"stash"| CTX
  REQ -->|"over-limit 403/429"| SDK
  REQ --> INF
  INF --> BR
  INF -.-> EXT
  INF --> RES
  RES --> CTX
  RES -->|"ADD ledger"| SPEND
  RES --> USAGE
  RES --> CW
  RES --> SDK

  BRW --> ALB --> ECS
  ECS -->|"IAM read"| SPEND
  ECS --> USAGE
```

| 구분 | 담당 |
|------|------|
| LLM 진입점 | AgentCore Gateway `/inference` (방안 **B**) |
| 사용자 토큰 관리 | JWT claim(`sub` 등) + Interceptor |
| API limiting | **DynamoDB** (필수; 이후 Valkey hot path 옵션) |
| 사용량 SoT (Source of Truth) | DDB ledger (Dashboard) |
| Admin UI | ECS Fargate + ALB (`admin-ui/`) |
| 설치 | `installer.py` → `application/config.json` |

### LLM 요청 flow (Gateway `/inference`)

SDK가 `base_url`을 Gateway `/inference`로 두고 `Authorization: Bearer <JWT>`와 함께 호출하면, Gateway가 JWT를 검증한 뒤 REQUEST → Inference Target → RESPONSE 순으로 처리합니다. 예산 초과·alias 거부·stash 실패는 **모델 호출 전**에 차단됩니다.

```mermaid
sequenceDiagram
  participant SDK as Client SDK
  participant GW as AgentCore Gateway
  participant REQ as REQUEST interceptor
  participant DDB as DynamoDB
  participant INF as Inference Target
  participant BR as Bedrock Runtime
  participant RES as RESPONSE interceptor
  participant CW as CloudWatch EMF

  SDK->>GW: POST /inference/{path}<br/>Bearer JWT · body.model=alias
  Note over GW: CUSTOM_JWT · JWKS 검증
  GW->>REQ: gatewayRequest envelope

  REQ->>REQ: JWT claim → user / team
  REQ->>DDB: ModelsTable ACTIVE alias 조회
  alt alias 없음 / inactive
    REQ-->>SDK: 4xx model not allowed
  else alias OK
    REQ->>REQ: body.model → provider_model_id rewrite
    REQ->>DDB: RequestContext stash (request_id, user, path, model)
    REQ->>DDB: SpendTable daily/monthly spend vs cap
    alt over budget
      REQ-->>SDK: 403 BUDGET_EXCEEDED
    else under cap
      REQ-->>GW: passthrough / rewrite
      GW->>INF: route by model (connector bedrock-runtime)
      INF->>BR: InvokeModel / chat / messages
      BR-->>INF: completion + usage
      INF-->>GW: provider response
      GW->>RES: gatewayResponse envelope
      RES->>DDB: RequestContext get (user, path, model)
      RES->>RES: usage 파싱 · $/1k 비용 계산
      RES->>DDB: SpendTable ADD cost
      RES->>DDB: UsageTable put event
      RES->>CW: EMF user × api_path × model
      RES-->>GW: passthrough
      GW-->>SDK: 200 stream / JSON
    end
  end
```

집계 축은 `user` × `api_path` × `model`입니다. Admin Dashboard는 같은 SpendTable / UsageTable을 읽어 Overview·Limits·Monitoring에 표시합니다.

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

## AgentCore Gateway (inference target)

AgentCore Gateway 타깃은 **MCP** · **HTTP** · **Inference** 세 범주입니다.  
본 프로젝트의 LLM 진입점은 **Inference target**이며, Gateway가 단일 `/inference` 엔드포인트로 LLM 트래픽을 받아 `model` 필드 기준으로 제공자에 라우팅합니다.

공식 문서:

- [Inference targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-targets-inference.html)
- [Inference connector targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-inference-connector.html)
- [Inference provider targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-inference-provider.html)
- [Core concepts](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-core-concepts.html)

### Gateway 타깃 범주

| 범주 | 역할 | 외부 경로 |
|------|------|-----------|
| **MCP** | Lambda / OpenAPI / MCP 서버 등을 하나의 virtual MCP로 집약 | `/mcp` |
| **HTTP** | Agent·A2A·임의 HTTP로 직접 프록시 (집약·프로토콜 변환 없음) | `/{targetName}` |
| **Inference** | LLM 호출을 통합 프록시 · model 기반 라우팅 | `/inference` |

Inference는 도구(MCP)가 아니라 **모델 호출 경로**입니다. OpenAI / Anthropic SDK는 `base_url`만 Gateway로 바꾸면 되고, 제공자별 자격 증명·가드레일·정책은 Gateway가 중앙에서 처리합니다.

### 본 프로젝트에서의 위치

```text
Client SDK  ──JWT──►  Gateway /inference/{path}
                         │
                         ├─ REQUEST interceptor  (예산·한도 · DDB)
                         ├─ Inference Target     (bedrock-runtime / mantle / openai / anthropic …)
                         └─ RESPONSE interceptor (usage · 원장 ADD · EMF)
```

- 진입점: `https://{gatewayId}.gateway.bedrock-agentcore.{region}.amazonaws.com/inference/{path}`
- 타깃 설정 키: `targetConfiguration.inference` (`connector` **또는** `provider` — union)
- 인바운드: `CUSTOM_JWT` (본 README §5)
- 아웃바운드: Bedrock계는 `GATEWAY_IAM_ROLE`, OpenAI/Anthropic는 `API_KEY` (Token Vault)

### 설정 방식: Connector vs Provider

| 방식 | 언제 쓰나 | 요지 |
|------|-----------|------|
| **Connector** | 빌트인 제공자 (`bedrock-`* / `openai` / `anthropic`) | `connectorId`만 지정. 경로·모델 discovery·ID 변환은 빌트인 |
| **Provider** | Gemini 등 **connector 없는** OpenAI/Anthropic 호환 HTTPS | `endpoint` + `operations` (+ optional `providerPath` / `modelMapping`) |

**본 프로젝트(현재 배포)는 Connector를 사용합니다.**  
`installer.py`가 target `bedrock`을 만들고, 라이브 Gateway도 `targetType=CONNECTOR` · `connectorId=bedrock-runtime` · outbound `GATEWAY_IAM_ROLE`입니다.

**Connector** `connectorId` **(빌트인만)**

| ID | 용도 |
|----|------|
| `bedrock-mantle` | Bedrock Mantle (OpenAI/Anthropic 호환 API) |
| `bedrock-runtime` | 네이티브 Bedrock `InvokeModel` / `InvokeModelWithResponseStream` |
| `openai` | OpenAI API |
| `anthropic` | Anthropic API |

현재 배포와 동일한 Connector 예:

```json
{
  "inference": {
    "connector": {
      "source": { "connectorId": "bedrock-runtime" }
    }
  }
}
```

```bash
# installer.py (발췌) — create_gateway_target
targetConfiguration={
    "inference": {
        "connector": {"source": {"connectorId": "bedrock-runtime"}}
    }
}
credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}]
```

#### Gemini처럼 connector가 없을 때 → Provider

`connectorId` 목록에 Gemini/Google는 **없습니다**. Google Gemini OpenAI 호환 API  
(`https://generativelanguage.googleapis.com/v1beta/openai/…`)를 붙이려면 **Provider** target을 추가합니다.  
Gateway 쪽 path는 `/v1/chat/completions`로 두고, 업스트림 실제 path는 `providerPath`로 맞춥니다. 자격 증명은 Token Vault의 `API_KEY` (`Authorization: Bearer`).

```json
{
  "inference": {
    "provider": {
      "endpoint": "https://generativelanguage.googleapis.com",
      "operations": [
        {
          "path": "/v1/chat/completions",
          "providerPath": "/v1beta/openai/chat/completions",
          "models": [
            { "model": "gemini-2.5-flash" },
            { "model": "gemini-2.5-pro" }
          ]
        }
      ]
    }
  }
}
```

- 호출 시 `model`은 `gemini/gemini-2.5-flash`처럼 **target-qualified**로 고정하거나, Models 테이블 alias → Interceptor rewrite로 연결
- Provider의 `operations.models`로 허용 모델을 타깃 단에서 제한할 수 있음 (Connector는 카탈로그 전체)
- `modelMapping.providerPrefix.strip` 를 켜면 short model ID도 받을 수 있음 (Bedrock형 `anthropic.…` prefix용)

정리: **Bedrock 네이티브 경로는 지금처럼 Connector(**`bedrock-runtime`**)**, **Gemini 등 미지원 제공자는 Provider**를 추가 타깃으로 붙입니다.

### Model 기반 라우팅

요청 body의 `model` 값으로 타깃을 고릅니다.

1. **Qualified** — `openai/gpt-5.5` → target 이름 `openai`로 고정
2. **Unqualified** — `gpt-5.5` → 일치하는 target이 하나면 그곳으로 (exact > glob)
3. **충돌** — 동일 특이도로 여러 target이 맞으면 Bedrock target 우선, 아니면 분산. 고정하려면 `bedrock/…`처럼 qualify

추가 고정·override는 Gateway **rule**의 `matchModels` → `routeToTarget`으로 가능하며, fallback 체인·circuit breaker도 rule에 붙입니다  
([Model routing and fallback](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-rules-fallback.html)).

모델 목록 집계:

```text
GET /inference/v1/models
→ OpenAI /v1/models 형식, id는 {targetName}/{modelId}
```

### Dialect · InvokeModel

| Path | Dialect |
|------|---------|
| `/inference/v1/chat/completions` | OpenAI Chat Completions |
| `/inference/v1/responses` | OpenAI Responses |
| `/inference/v1/messages` | Anthropic Messages |
| `/inference/model/{model}/invoke` | Bedrock InvokeModel |
| `/inference/model/{model}/invoke-with-response-stream` | Bedrock InvokeModel stream |

Gateway는 클라이언트 dialect와 target dialect가 다르면 번역하고, 같으면 passthrough합니다  
([InvokeModel with inference targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-inference-invokemodel.html)).  
본 프로젝트 대시보드 Provider share는 위 `api_path` 방언으로 제공사를 묶습니다.

### 거버넌스 · 한도 (플랫폼 vs 본 프로젝트)

| 계층 | 내용 |
|------|------|
| **Gateway 네이티브** | AgentCore Policy, Bedrock Guardrails, request rate (RPS/RPM), **token rate (TPM — inference·알려진 path만)**, 동시 연결. **달러/일·월 예산은 플랫폼에 없음** |
| **본 프로젝트** | REQUEST/RESPONSE Interceptor + DynamoDB로 **사용자별 USD cap·원장·Monitoring**을 집행 (README §4) |

스트림 응답에는 서비스 수준 최대 길이 한도가 없으므로, 네이티브 token policy와 Interceptor cap을 함께 두는 것이 안전합니다  
([Rate limit metrics](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-rate-limits-metrics.html)).

### Bedrock Gateway와의 구분 (참고)

이름은 비슷하지만 **별개 제품**입니다.

| | **Bedrock Gateway** | **AgentCore Gateway (inference)** |
|--|---------------------|-----------------------------------|
| 초점 | 모델 권한·호출자별 **달러 예산** 등 비용 거버넌스 | MCP·HTTP·Inference를 묶는 **통합 AI 진입점** |
| 모델 라우팅 | 정책·별칭 중심 | `/inference` + `model` / rule (`matchModels`) |
| 달러 예산 | 사용자·그룹·역할별 일·주·월 상한 | 플랫폼 미지원 → 본 프로젝트는 **DDB Interceptor**로 보완 |
| 상태 | Gated Preview (문서·가격 유동) | GA (inference target 포함) |

Inference target의 `provider.endpoint`는 임의 HTTPS도 가리킬 수 있어, 이론상 Bedrock Gateway OpenAI 호환 endpoint를 뒤에 두는 **조합**도 가능합니다. 다만 운영 검증·PM 확인 전제이며, 본 저장소 기본 구성은 **AgentCore Gateway** `/inference` **+ Interceptor + Dashboard**입니다.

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

## 4. Interceptor + DynamoDB (core)

소스: `interceptors/` (AgentCore Gateway에 attach되는 REQUEST / RESPONSE Lambda).

| Lambda | 파일 | 역할 |
|--------|------|------|
| REQUEST | `request_interceptor.py` | JWT → user, model allowlist, SpendTable cap 검사, RequestContext stash |
| RESPONSE | `response_interceptor.py` | usage/cost 파싱, Spend ADD, UsageTable 이벤트, CloudWatch EMF |
| Rollover | `rollover.py` | 일/월 spend 카운터 S3 아카이브 후 원자적 리셋 |

### DDB 스키마 (핵심)

| 테이블 | 키 | 용도 |
|--------|-----|------|
| SpendTable | `pk = USER#{user}` | daily/monthly spend·cap |
| RequestContextTable | `request_id` (+ TTL) | REQUEST→RESPONSE 신원·path·model 연결 |
| UsageTable | `pk = USER#{user}`, `sk = TS#{iso}#{id}` | 요청 단위 drill-down · 모니터링 |
| ModelsTable | `alias` | ACTIVE alias · provider_model_id · $/1k |

Admin Limits UI는 SpendTable의 `daily_cap_usd` / `monthly_cap_usd`를 편집합니다.  
REQUEST는 사용자 상태 ≤60s 캐시 후 반영합니다.

### 4.1 REQUEST — 신원 · 컨텍스트 stash · 예산 차단

Gateway envelope의 `gatewayRequest`에서 Bearer JWT를 읽고 `USER_CLAIM`(기본 `sub`)으로 user를 결정합니다.  
RESPONSE 쪽에는 request header가 안 넘어오므로, `REQUEST_ID`로 RequestContextTable에 user / api_path / model을 먼저 넣습니다.

```python
# interceptors/request_interceptor.py (발췌)

def _user_id(headers):
    auth = (headers or {}).get("authorization") or ""
    if not auth.lower().startswith("bearer "):
        return "unknown", "default"
    claims = _decode_jwt(auth.split(" ", 1)[1])
    return (
        claims.get(CLAIM) or claims.get("email") or claims.get("sub") or "unknown",
        claims.get("custom:team") or claims.get("team") or "default",
    )

def _stash_context(req_id, user, team, api_path="", model_alias="", provider_model=""):
    """RESPONSE가 읽을 (user, path, model) — TTL 5분."""
    ddb.put_item(TableName=CONTEXT_TABLE, Item={
        "request_id": {"S": req_id},
        "user": {"S": user},
        "team": {"S": team},
        "api_path": {"S": api_path},
        "model_alias": {"S": model_alias},
        "ttl": {"N": str(int(time.time()) + 300)},
        ...
    })

def lambda_handler(event, context):
    req = (event.get("http") or {}).get("gatewayRequest", {})
    headers = {k.lower(): v for k, v in (req.get("headers") or {}).items()}
    user, team = _user_id(headers)
    api_path = (req.get("path") or "").removeprefix("/inference") or "/"

    # ACTIVE ModelsTable alias만 통과 · body.model → provider_model_id rewrite
    _stash_context(req_id, user, team, api_path, model_alias, provider_model)

    daily_spend, daily_cap, monthly_spend, monthly_cap = _lookup_state(user)
    if daily_spend >= daily_cap:
        return _deny(user, "daily", daily_spend, daily_cap)      # HTTP 403
    if monthly_spend >= monthly_cap:
        return _deny(user, "monthly", monthly_spend, monthly_cap)
    return rewrite or _passthrough()
```

예산 초과는 **403**(Codex가 429를 재시도로 삼키는 것 방지)과 OpenAI-shaped `BUDGET_EXCEEDED` 본문으로 돌려줍니다.  
stash 실패 시 enforce 모드에서는 **503**으로 막아 spend가 `unknown`에 쌓이지 않게 합니다.

### 4.2 RESPONSE — usage · cost · Spend ADD · Usage 이벤트

성공 응답 body에서 Anthropic/OpenAI usage를 분해하고, MODELS_TABLE 단가로 비용을 계산한 뒤 SpendTable을 ADD합니다.  
같은 요청을 UsageTable에 남겨 Overview·모니터링이 읽습니다.

```python
# interceptors/response_interceptor.py (발췌)

def _extract_usage(body):
    """→ (uncached_in, out, cache_read, cache_write_5m, cache_write_1h)"""
    u = (body or {}).get("usage") or {}
    if "input_tokens" in u:          # Anthropic Messages
        ...
    if "prompt_tokens" in u:         # OpenAI (cached는 prompt 부분집합)
        ...

def _bump_spend(user, cost):
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"USER#{user}"}},
        UpdateExpression=(
            "ADD daily_spend_usd :c, monthly_spend_usd :c "
            "SET updated_at = :ts"
        ),
        ExpressionAttributeValues={":c": {"N": f"{cost:.8f}"}, ...},
    )

def _write_usage_event(..., status_code=200, latency_ms=0.0, detail=""):
    """모니터링 SoT — user × api_path × model + status/latency."""
    ddb.put_item(TableName=USAGE_TABLE, Item={
        "pk": {"S": f"USER#{user}"},
        "sk": {"S": f"TS#{iso}#{req_id}"},
        "api_path": {"S": api_path},
        "model": {"S": model},
        "cost_usd": {"N": f"{cost:.8f}"},
        "status_code": {"N": str(status_code)},
        "ok": {"N": "1" if status_code < 400 else "0"},
        "latency_ms": {"N": f"{latency_ms:.2f}"},
        ...
    })

def lambda_handler(event, context):
    resp = (event.get("http") or {}).get("gatewayResponse") or {}
    status = resp.get("statusCode", 200)
    user, team, api_path, model_alias, provider_model = _fetch_context(req_id)

    if status >= 400:
        _write_usage_event(..., status_code=status, detail=err_head)
        return PASS

    in_tok, out_tok, ... = _extract_usage(_decode_body(resp.get("body"), ...))
    cost = _cost(model, in_tok, out_tok, ...)
    if cost > 0 and user != "unknown":
        _bump_spend(user, cost)          # 원장 먼저
    _write_usage_event(...)              # 대시보드/모니터링
    _emf(...)                            # CloudWatch Embedded Metric Format
    return PASS                          # 응답 body는 그대로 통과
```

### 4.3 Rollover — 일/월 카운터 리셋

EventBridge Scheduler가 `{"period":"daily"|"monthly"}`로 호출합니다.  
각 사용자 spend를 S3에 아카이브한 뒤, 동시 RESPONSE ADD를 보존하려고 **subtract**로 카운터를 내립니다.

```python
# interceptors/rollover.py (요지)
# 1) SpendTable scan → 현재 *_spend_usd 읽기
# 2) s3://ARCHIVE_BUCKET/{period}/{date}/{user}.json.gz 기록
# 3) UpdateExpression: ADD daily_spend_usd :neg  (동시 증가분 보존)
# 4) last_daily_rollover_ts / last_monthly_rollover_ts 로 멱등
```

### 4.4 Dashboard 읽기 계층

admin-ui는 Aurora/admin-api 없이 ECS task role로 DDB를 직접 읽습니다.

| 모듈 | 역할 |
|------|------|
| `admin-ui/src/lib/ddb.ts` | low-level GetItem / Query / Scan |
| `admin-ui/src/lib/ledger.ts` | SpendRow · UsageEvent 파싱, Overview 집계 |
| `admin-ui/src/lib/monitoring-ledger.ts` | 최근 1h/24h 성공률·latency·Event Log |
| `admin-ui/src/lib/actions/*.ts` | Next.js server actions (Users / Models / Limits / Monitoring) |

```ts
// admin-ui/src/lib/ledger.ts (발췌)
export interface SpendRow {
  user_id: string;
  email: string | null;          // add_user 시드 / Cognito backfill
  daily_spend_usd: number;
  monthly_spend_usd: number;
  daily_cap_usd: number | null;
  monthly_cap_usd: number | null;
}

export function parseSpendItem(item: DdbItem): SpendRow | null {
  const pk = String(item.pk ?? "");
  if (!pk.startsWith("USER#")) return null;
  return {
    user_id: pk.slice("USER#".length),
    email: item.email ? String(item.email) : null,
    daily_spend_usd: Number(item.daily_spend_usd ?? 0),
    ...
  };
}
```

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
- 사내 IdP(Entra ID / Okta / ADFS 등)와 붙이려면 아래 [SSO 활용](#sso-활용)을 보세요.

---

## SSO 활용

본 프로젝트의 앱(Admin UI · Inference CLI)은 **항상 Cognito User Pool JWT**만 검증합니다.  
사내 SSO를 쓰려면 Cognito를 **브리지(SP)** 로 두고, 외부 IdP를 User Pool에 **Federation(Identity Provider)** 으로 연결합니다.  
사용자가 Entra/Okta 등으로 로그인해도, 최종적으로 앱이 받는 것은 Cognito가 발급한 access/id/refresh 토큰입니다.

```text
사용자
  → Cognito Hosted UI / Managed Login
      → (선택) 외부 IdP: SAML 2.0 또는 OIDC
  → Cognito가 IdP assertion/token 수신 · attribute mapping
  → Cognito JWT 발급
  → Admin UI callback 또는 auth-helper / Gateway CUSTOM_JWT
```

참고 문서 (AWS):

| 주제 | 링크 |
|------|------|
| User Pool third-party IdP 개요 | [User pool sign-in with third party identity providers](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-identity-federation.html) |
| OIDC IdP 연결 | [Using OIDC identity providers with a user pool](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-oidc-idp.html) |
| SAML 2.0 IdP 연결 | [Using SAML identity providers with a user pool](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-saml-idp.html) |
| Federation 엔드포인트 (ACS / idpresponse) | [Identity provider and relying party endpoints](https://docs.aws.amazon.com/cognito/latest/developerguide/federation-endpoints.html) |
| IdP API (`CreateIdentityProvider`) | [CreateIdentityProvider](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_CreateIdentityProvider.html) |
| Hosted UI / Managed Login | [User pool managed login](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-managed-login.html) |

> User Pool Federation ≠ Cognito **Identity Pools**(구 Federated Identities).  
> 본 Gateway/Dashboard는 User Pool JWT만 사용하므로 Identity Pool은 필요 없습니다.

### OIDC로 연동 (예: Microsoft Entra ID, Okta)

1. IdP에 앱을 등록하고 **Client ID / Client Secret**, issuer(`https://…/v2.0`), 필요 시 discovery URL을 확보합니다.
2. Cognito User Pool → **Social and custom providers** → **OpenID Connect** IdP 추가

   (`provider_type = OIDC`, `oidc_issuer`, `client_id`, `client_secret`, `authorize_scopes`에 `openid` 포함).
3. **Attribute mapping**: IdP `email` → Cognito `email`(필수), `sub`/`oid` → username 규칙, 그룹 claim은 필요 시 custom attribute.
4. IdP의 redirect / callback에 Cognito 응답 URL을 등록합니다.

   `https://{cognito-domain}/oauth2/idpresponse`
5. App client의 **Supported identity providers**에 `COGNITO` + 해당 IdP 이름을 포함합니다.
6. Hosted UI authorize 시 `identity_provider=<IdPName>` 으로 IdP를 고정하거나, 로그인 화면에서 IdP 버튼을 노출합니다.

Entra ID(OIDC) + 그룹→팀 매핑까지 포함한 운영 예시는 형제 저장소를 참고하세요:  
[`awsome-gw-federated-with-entra-id` / entra-id-federation.md](https://github.com/kyopark2014/awsome-gw-federated-with-entra-id/blob/main/entra-id-federation.md)

### SAML 2.0으로 연동 (예: ADFS, Shibboleth, Entra SAML)

1. IdP에서 SAML 메타데이터 XML(또는 Metadata URL)을 받습니다.
2. Cognito에 **SAML** IdP를 추가하고 메타데이터를 업로드/URL로 지정합니다.
3. IdP(SP) 쪽에 Cognito를 Relying Party로 등록합니다.

| IdP에 넣을 값 | 형식 |
|---------------|------|
| SP Entity ID | `urn:amazon:cognito:sp:{userPoolId}` |
| ACS (Assertion Consumer Service) URL | `https://{cognito-domain}/saml2/idpresponse` |
| (선택) SLO URL | `https://{cognito-domain}/saml2/logout` (POST) |

4. Attribute mapping으로 `email` 등 필수 속성을 맞춥니다.
5. App client Supported IdPs에 SAML IdP를 추가하고, Admin callback / logout URL은 기존과 동일하게 HTTPS로 둡니다.

### 이 프로젝트에 붙일 때 체크리스트

| 항목 | 설명 |
|------|------|
| Gateway `CUSTOM_JWT` | 계속 같은 User Pool `discoveryUrl` / JWKS — federation 사용자도 동일 issuer JWT |
| `USER_CLAIM` | Interceptor는 기본 `sub`(Cognito UUID). 이메일로 집계하려면 claim·매핑을 맞출 것 |
| Admin UI | Hosted UI Authorization Code 유지. IdP만 App client에 추가하면 SSO 버튼/리다이렉트 가능 |
| CLI (`auth-helper`) | 동일 User Pool 토큰. IdP 로그인은 브라우저 경로가 필요하면 Hosted UI authorize를 사용 |
| Pre Token Generation (옵션) | IdP 그룹 → Cognito 그룹/커스텀 claim 주입 시 Lambda trigger 사용 (Entra 예시 저장소 참고) |

기본 배포는 로컬 Cognito 사용자(이메일/비밀번호)입니다. Federation은 **User Pool에 IdP만 추가**하면 되며, Gateway·Interceptor 코드 변경은 보통 필요 없습니다.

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

![image](https://github.com/user-attachments/assets/b18a9235-f2a3-4fa7-8524-dc2c4fc2df59)

대시보드에서는 이번달 사용량, 예산 사용률, 평균비용, 요청수, 토큰수, 활성 사용자에 대한 정보를 확인할 수 있습니다. 또 모델별 점유율도 확인이 가능합니다.

![image](https://github.com/user-attachments/assets/4a18ecc9-0657-418d-8375-dd604c072741)

Top user와 모델 제공자에 대한 정보도 확인이 가능합니다.

![image](https://github.com/user-attachments/assets/a5a27019-8d3c-48bd-b152-1eb9a2d2cf6c)

**Users**에서는 사용자별 현황을 확인합니다.

![image](https://github.com/user-attachments/assets/35262186-43ee-4f68-8fb2-9062c4d1f4c4)

모델 관리에서는 모델 현황을 확인하고 추가할 수 있습니다.

![image](https://github.com/user-attachments/assets/16e9c2e3-10b3-4e36-a776-7cecb96a8f01)

**Limits**에서 전체 예산과 사용량을 확인할 수 있고 사용자별로 daily, monthly를 설정할 수 있습니다.

![image](https://github.com/user-attachments/assets/4d709c27-c7bb-4776-8cc2-c2344f92101e)

모니터링에서는 최근 1시간 또는 24시간에 대한 모델 현황을 확인합니다.

![image](https://github.com/user-attachments/assets/21c52998-1e10-431a-81b4-02a771fcbc22)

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

## Reference

[AWS Samples - AgentCore Gateway](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor)
