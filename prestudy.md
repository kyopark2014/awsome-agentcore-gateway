# Prestudy: AgentCore Gateway를 LLM Inference Proxy로 활용

> 목적: Amazon Bedrock **AgentCore Gateway Inference Target**으로 통합 LLM 프록시를 구성하고, 사용자별 토큰 관리·API limiting·admin dashboard를 설계한다.  
> 기준 시점: 2026-05 (AgentCore Gateway Inference / Interceptor / Observability 문서 기준)  
> **방향 전환:** 고객 요구 재확인 후 **방안 B(클라이언트 → AgentCore 직결)** 를 채택. 팀 거버넌스·3-client 분리는 범위 밖으로 둔다.  
> **확정:** Dashboard = **D1** (Interceptor → DDB → Admin UI). Admin UI는 **ECS Fargate**에 배포하고, 인프라는 **`installer.py`** (`claude-managed-agent` 스타일)로 설치한다. 구현 설명은 [`README.md`](./README.md).

---

## 0. 갱신된 고객 요구사항

| 항목 | 결정 |
|---|---|
| 팀별 거버넌스 | **불필요** |
| 사용자별 토큰 관리 | **필수** |
| Admin dashboard (사용량) | **필수** |
| API limiting | **필수** — Valkey 또는 DynamoDB 활용 |
| JWT 발급 | **기존 flow 유지** (Entra/OIDC → 토큰) |
| 서비스별(claude-code / codex / cowork) 구분 | **불필요** |
| API path 구분 | **필요** (`/v1/messages`, `/v1/responses`, `/v1/chat/completions` 등) |
| 아키텍처 | **방안 B** — 클라이언트가 AgentCore Gateway `/inference`에 직결 |
| Token caching | **AgentCore Identity** 제공분 활용 |
| 다음 검토 우선순위 | **Dashboard 구현 방안 → limiting → 컷오버** |

### 목표 아키텍처 (B)

```
Client (Claude Code / Codex / …)
   │  Bearer JWT  (기존 OIDC 발급 flow, AgentCore Identity 캐시)
   ▼
AgentCore Gateway  /inference/{path}
   ├─ CUSTOM_JWT inbound
   ├─ REQUEST interceptor  → Valkey/DDB API limit + (opt) budget check
   ├─ Inference Target     → Bedrock / Mantle / OpenAI / Anthropic
   └─ RESPONSE interceptor → usage 추출 → 원장(DDB/Valkey) + 메트릭
   ▼
Admin Dashboard  ← 원장·집계 조회
```

---

## 1. AgentCore Gateway로 LLM을 쓰는 방식의 특징

AgentCore Gateway에 **Inference Target**을 붙이면 단일 엔드포인트로 여러 모델 프로바이더에 라우팅하는 **관리형 LLM 프록시**로 동작한다.

### 1.1 핵심 개념

| 항목 | 내용 |
|---|---|
| 통합 URL | `https://{gatewayId}.gateway.bedrock-agentcore.{region}.amazonaws.com/inference/{path}` |
| 자격증명 분리 | 클라이언트→Gateway 인증, Gateway→프로바이더 아웃바운드 주입 |
| Token / Identity | AgentCore Identity(Token Vault, 캐시) + CUSTOM_JWT inbound |
| 거버넌스 확장점 | Rate Limit(RPM/TPM), Cedar Policy, **Request/Response Interceptor** |

### 1.2 API path (방언) — 본 프로젝트의 구분 축

| Path | 방언 | 대표 클라이언트 |
|---|---|---|
| `/inference/v1/messages` | Anthropic Messages | Claude Code 등 |
| `/inference/v1/responses` | OpenAI Responses | Codex 등 |
| `/inference/v1/chat/completions` | OpenAI Chat Completions | 일반 OpenAI SDK |
| `/inference/model/{model}/invoke` | Bedrock InvokeModel | Bedrock SDK |
| `/inference/v1/models` | 모델 목록 | — |

서비스명(client)으로 나누지 않고, **interceptor·원장·대시보드 차원은 `api_path`(+ model)** 로 집계한다.

### 1.3 Connector

| connectorId | 용도 |
|---|---|
| `bedrock-runtime` | InvokeModel / Bedrock Runtime |
| `bedrock-mantle` | Mantle OpenAI·Anthropic 호환 |
| `openai` / `anthropic` | 직접 프로바이더 (API Key) |

### 1.4 네이티브 관측의 한계 (대시보드 설계의 출발점)

| 소스 | 제공하는 것 | 사용자별 사용량 대시보드에 충분한가 |
|---|---|---|
| CloudWatch `AWS/Bedrock-AgentCore` | Invocations, Latency, Errors, Throttles | ❌ 토큰·user 차원 없음 |
| CloudWatch `AWS/BedrockMantle` | Input/OutputTokens (Model/Project) | ❌ user 없음 |
| Gateway vended logs/spans | 요청 처리 로그, OTEL span | △ user 보강 없으면 약함 |
| CloudTrail `InvokeGateway` data events | JWT `sub` 등 claim | △ 본문/usage redacted, 비용 산출 불가 |
| AgentCore Rate Limit | `jwt.sub`별 TPM/RPM | △ 한도 집행만, 원장·대시보드 아님 |

**결론:** B안에서 사용자별 토큰·비용 대시보드를 하려면 **RESPONSE interceptor로 usage를 뽑아 자체 원장에 쓰는 것**이 사실상 필수다.  
공식 참고 구현: [aws-samples/sample-agentcore-gateway-usage-interceptor](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor)

---

## 2. 방안 A / B / C (요약) — 현 요구 기준 재평가

| | A. 하이브리드 (얇은 proxy + AgentCore) | **B. AgentCore 직결** | C. AgentCore + 사후 미터링만 |
|---|---|---|---|
| 클라이언트 진입 | awsome gateway-proxy | **AgentCore `/inference`** | AgentCore |
| JWT | VK 교환 유지 가능 | **기존 OIDC JWT → Gateway** | 동일 |
| 사용자별 limiting | proxy + Valkey | **Interceptor + Valkey/DDB** | 약함(사후) |
| 대시보드 원장 | 기존 usage_logs | **Interceptor가 적재** | 사후 적재 |
| 팀/3-client | awsome에 강함 | 불필요 → 단순화 | — |
| 현 요구 적합도 | 과잉 | **채택** | 대시보드·limiting 약함 |

상세 설명은 부록 §A에 보관한다. 이하 본문은 **B + Dashboard 우선**이다.

---

## 3. Dashboard 구현 방안 (우선 검토)

B안에서 “누가 · 어떤 path · 어떤 모델로 · 토큰/비용 얼마”를 보려면 **수집 → 저장 → 조회 UI** 세 층을 나눠야 한다.

### 3.1 수집 계층 (공통 전제 — 모든 대시보드 안의 기반)

```
RESPONSE interceptor
  1) JWT claim → user_id (sub / email / username — 기존 IdP claim 유지)
  2) request path → api_path 차원
  3) response.usage → input/output(/cache) tokens
  4) (opt) 단가표로 cost_usd 계산
  5) 원장 write + 메트릭 emit
REQUEST interceptor
  - Valkey/DDB로 RPM·TPM·일/월 한도 사전 차단 (필수 limiting)
```

스트리밍은 usage가 마지막 청크/프레임에만 있을 수 있으므로, interceptor가 stream usage를 읽는지(샘플·문서) 검증이 선행 과제다.

### 3.2 대시보드 옵션 비교

#### D1. DynamoDB(또는 Valkey) 실시간 원장 + 커스텀 Admin UI  ← **1순위 후보**

```
Interceptor → DDB Spend/Usage 테이블
                 │
                 ▼
           Admin API (얇은 FastAPI/Lambda)
                 │
                 ▼
           Admin UI (Next.js 또는 단순 HTML)
```

**데이터 모델 스케치**

| 키 | 내용 |
|---|---|
| `USER#{user_id}` | 일/월 누적 tokens·cost, cap, 마지막 호출 |
| `USAGE#{user_id}#{yyyy-mm-dd}#{request_id}` 또는 TTL 이벤트 | 요청 단위 fact (path, model, tokens, cost) |
| `DAILY#{date}` / GSI `user_id-date` | 일별 집계 조회 |

**화면**

- 전체/기간별 총 토큰·비용 KPI
- 사용자 Top N
- 사용자 상세: path별·model별 breakdown
- (opt) 한도 대비 사용률, 429/한도 초과 횟수

**장점**

- 사용자별·path별 실시간 조회에 맞음
- API limiting과 **같은 DDB/Valkey**를 공유 가능
- awsome admin-ui 패턴을 **대폭 축소**해 재사용 가능 (팀/3-client/VK CRUD 제거)
- AWS 샘플이 동일 패턴(DDB ledger + 로컬/옵션 admin UI)

**단점**

- 장기 추이·임의 쿼리는 DDB만으로 불편 → 아래 D2와 병행 권장
- Admin API/UI를 직접 유지

#### D2. S3 JSONL 아카이브 + Athena + QuickSight  ← **분석/경영 리포트 보완**

```
Interceptor → DDB (실시간)
Rollover/Export Lambda → S3 (Hive partition: date/user/…)
                         → Glue/Athena → QuickSight
```

AWS 샘플의 optional `admin-dashboard.yaml`과 동일.

**장점:** 월/분기 추이, CSV/BI, 운영 부담 낮음(QuickSight)  
**단점:** 실시간성·커스텀 UX 약함, QuickSight 비용·권한  
**역할:** D1의 **장기 분석 레이어**로 두는 것이 이상적

#### D3. CloudWatch EMF + CloudWatch Dashboard

Interceptor가 `AgentCore/InferenceUsage` 네임스페이스로 `user`, `api_path`, `model` 차원 메트릭 emit.

**장점:** 구현 最快, 알람 연동 쉬움  
**단점:** “admin product” UX 부족, 고카디널리티(user) 비용·제한, 요청 단위 drill-down 약함  
**역할:** **운영 경보·헬스**용. 단독 admin dashboard 대체는 비권장

#### D4. CloudWatch Logs Insights / GenAI Observability만

Vended log·span 또는 interceptor JSON 로그를 Insights로 조회.

**장점:** 초기 탐색·디버깅  
**단점:** 제품형 admin UX·권한 모델·저장 비용 통제 어려움  
**역할:** 개발 단계 보조

#### D5. 기존 awsome Aurora `usage_logs` + admin-ui 이식

Interceptor → (SQS) → writer → Aurora, 기존 dashboard 쿼리 재사용.

**장점:** 풍부한 쿼리·기존 UI  
**단점:** B안에서 Aurora/EKS control plane을 다시 끌어와 **범위 비대**; 팀/client 스키마는 불필요한 짐  
**역할:** “awsome 전체를 유지”할 때만. 현 요구(팀 불필요·B 직결)와는 과함

### 3.3 권장 조합 (Dashboard)

| 층 | 선택 | 이유 |
|---|---|---|
| 집행·실시간 원장 | **DDB** (필수 limiting과 공유) + Valkey는 hot counter 옵션 | 요구사항 “Valkey or DDB”와 정합 |
| Admin product UI | **D1** 얇은 Admin API + UI | 사용자별·path별 사용량 필수 화면 |
| 장기 분석 | **D2** S3→Athena→(QuickSight 또는 UI 내 Athena) | 월별 추이·감사 |
| 운영 알람 | **D3** EMF | 오류·throttle·급증 |

즉, **“D1을 SoT로 먼저 만들고, D2/D3를 붙인다”** 가 B안 dashboard의 기본선이다.

### 3.4 Admin Dashboard MVP 범위

1. **로그인:** 기존 OIDC(관리자 그룹/화이트리스트) — Entra flow 재사용  
2. **Overview:** 오늘/이번 달 총 tokens·cost, 호출 수, path별 비율  
3. **Users:** 사용자 목록 + 사용량 정렬, 한도(cap) 표시·수정  
4. **User detail:** path × model 매트릭스, 최근 N건 요청  
5. **Limits:** 사용자별 RPM/TPM/일·월 cap (DDB 항목 편집 → REQUEST interceptor가 ≤60s 내 반영)

비범위(현 요구): 팀 예산, client(claude/codex/cowork) 필터, VK 발급 UI, ROI/생산성.

### 3.5 Valkey vs DynamoDB (limiting + dashboard 원장)

| | DynamoDB | Valkey |
|---|---|---|
| API limiting | 조건부 `ADD`/트랜잭션으로 일·월 cap에 적합 | RPM/TPM 슬라이딩 윈도우에 유리 (기존 awsome Lua 패턴) |
| 대시보드 조회 | GetItem/Query·GSI로 admin API 단순 | 집계 키 설계 필요, 장기 보관 약함 |
| 운영 | 서버리스, TTL | 클러스터 운영 |
| 권장 | **원장·cap·admin 조회 = DDB** | **초당 RPM/TPM hot path = Valkey(옵션)** 또는 초기엔 DDB만으로도 TPM 근사 가능 |

최소 구성: **DDB만**으로 limiting(일/월 tokens 또는 USD) + usage ledger + dashboard.  
트래픽이 커지면 REQUEST 경로에 **Valkey RPM/TPM**을 추가.

### 3.6 Dashboard 결정 전 검증 체크리스트

- [ ] RESPONSE interceptor가 `/v1/messages` · `/v1/responses` · `/v1/chat/completions` 각각의 usage 필드를 파싱 가능한지  
- [ ] 스트리밍 응답에서 usage 확보 가능 여부 (불가 시 estimate→reconcile 또는 비스트림만 원장)  
- [ ] JWT claim 중 안정적인 `user_id` (PII 최소화: sub/GUID 권장)  
- [ ] `api_path`를 interceptor 컨텍스트에서 읽을 수 있는지  
- [ ] AgentCore Identity 토큰 캐시와 CUSTOM_JWT 설정이 기존 Entra/Cognito discovery와 맞는지  
- [ ] Interceptor 추가 지연(샘플: PC=1 기준 p50 ~+90ms) 수용 여부  

---

## 4. B안 전체 구성요소 (Dashboard 확정 후 적용 순서)

Dashboard(D1)를 먼저 고정한 뒤 아래로 진행한다.

1. **Gateway + Inference Target** 프로비저닝 (`bedrock-runtime` / 필요 시 mantle)  
2. **CUSTOM_JWT** — 기존 IdP discovery URL·allowed clients (발급 flow 유지)  
3. **AgentCore Identity** — 아웃바운드 API Key·토큰 캐시  
4. **DDB 스키마** — user spend / usage events / caps  
5. **REQUEST/RESPONSE interceptors** — limiting + usage 원장 (대시보드 SoT)  
6. **Admin API + UI MVP** (D1)  
7. **(후속)** S3 rollover + Athena/QuickSight (D2), EMF 알람 (D3)  
8. **클라이언트 설정** — `ANTHROPIC_BASE_URL` / Codex `base_url` → Gateway `/inference` + JWT helper  
9. **(선택)** AgentCore 네이티브 TPM을 `jwt.sub` 차원으로 이중화  

### 토큰 발급 (기존 flow 유지, B 해석)

```
사용자 → Entra/OIDC (기존) → access/id token
       → (AgentCore Identity / 로컬 helper 캐시)
       → Authorization: Bearer → AgentCore Gateway
```

awsome의 **VK(`vk-…`) 교환은 필수가 아님**. Gateway가 JWT를 직접 검증한다.  
CLI helper는 기존 OIDC 로그인 + 토큰 캐시(AgentCore Identity 또는 로컬 캐시)만 유지하면 된다.

---

## 5. 미결·확정 필요 사항

| 주제 | 상태 |
|---|---|
| 아키텍처 B | **채택** |
| Dashboard SoT = DDB + 커스텀 Admin UI (D1) | **권장 — 확정 대기** |
| D2 QuickSight 병행 시기 | MVP 이후 권장 |
| Limiting store: DDB only vs DDB+Valkey | MVP는 DDB, 부하 시 Valkey 추가 권장 |
| 과금 단위: tokens vs USD | 대시보드 KPI 정의 필요 |
| user claim 필드 | IdP와 합의 (`sub` 권장) |
| awsome admin-ui 코드 재사용 범위 | 축소 이식 vs 샘플 UI부터 |

---

## 6. 한 줄 결론

네이티브 AgentCore 메트릭만으로는 **사용자별 사용량 admin dashboard**를 만들 수 없다.  
B안에서는 **Interceptor → DDB 원장 → 얇은 Admin UI(D1)** 를 대시보드의 중심축으로 두고, API limiting도 같은 DDB(필요 시 Valkey)에서 집행하는 구성이 요구사항과 가장 잘 맞는다.  
이 축을 확정한 다음 Gateway 직결·JWT·Identity 캐시를 적용한다.

---

## 부록 A. 방안 A/B/C 상세 (초기 검토 보관)

### A — 하이브리드

Client─VK─→ gateway-proxy(거버넌스) → AgentCore `/inference`.  
팀·USD·3-client·기존 usage_logs에 강하나 현 요구에는 과잉.

### B — AgentCore 직결 (채택)

Client─JWT─→ AgentCore. Limiting·usage는 Interceptor + Valkey/DDB. Dashboard는 §3.

### C — 앞단 AgentCore + 사후 미터링

사후 적재 위주라 **필수 API limiting·실시간 사용자 통제**와 충돌하기 쉬움. B의 Interceptor 사전 차단으로 흡수.

### 참고 링크

- [Inference targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-targets-inference.html)
- [Gateway interceptors](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors.html)
- [Gateway observability](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-gateway-metrics.html)
- [sample-agentcore-gateway-usage-interceptor](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor)
