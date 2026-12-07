# AgentCore Gateway Interceptors

REQUEST / RESPONSE / Rollover Lambda 소스입니다.  
원본: [sample-agentcore-gateway-usage-interceptor](https://github.com/aws-samples/sample-agentcore-gateway-usage-interceptor) CloudFormation `ZipFile` 추출본.

| 파일 | CFN Logical ID | 역할 |
|------|----------------|------|
| `request_interceptor.py` | RequestInterceptorFunction | 사전 예산/한도 검사, REQUEST_ID 컨텍스트 |
| `response_interceptor.py` | ResponseInterceptorFunction | usage → spend ADD, EMF |
| `rollover.py` | RolloverFunction | 일/월 아카이브·리셋 |
| `gateway_wiring.py` | GatewayWiringFunction | Target·interceptor attach 헬퍼 |

`installer.py`가 이 파일들을 zip으로 패키징해 Lambda에 배포합니다.  
본 프로젝트 확장 시 RESPONSE에 `api_path` 차원과 UsageTable 기록을 추가합니다.
