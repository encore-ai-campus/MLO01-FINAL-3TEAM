# 감성·임베딩 AWS 경로

- 신규 감성 요청은 분류 워커 → KLUE 서비스 → Tailscale HTTPS → 전용 T4 순으로 전달된다. `VIP_FIXED_KLUE=1`일 때 감성 안정 버전은 `klue-v1`이며 기존 A.X 및 Intel 실험 비율은 0이다. 이전에 큐에 들어간 Traefik 작업은 기존 경로로 마칠 수 있다. 카테고리는 기존 Gemma 경로와 KLUE 대체 처리를 유지한다.
- 임베딩 API는 같은 T4에서 Qwen3-Embedding-0.6B를 실행한다. 기존 1,024차원 정규화와 작업별 프롬프트를 유지한다. SQL 변경과 재색인 작업은 없다.
- 매일 09시 이상 18시 미만(KST)에만 AWS를 시도한다. TLS 연결 제한은 650ms, 전체 시도 한도는 일반 1.7초와 정책 검색 450ms다. 시간 초과, 인증 오류, 버전 불일치, 과부하, 출력 검증 실패 시 각 서비스의 Intel CPU가 처리한다. GPU에서는 감성과 임베딩을 각각 한 건씩 동시에 허용한다. 요청 본문과 벡터를 로그에 남기지 않는다.

T4 번들을 갱신하면 인증된 요청의 503 응답에 `X-VIP-GPU-Reason` 헤더가 포함된다. 규정 검색에서 추론 API의 `stage=policy_gpu_fallback` 로그에 동시 연산 슬롯 부족은 `http_503_slot_busy`, 모델 실행·직렬화 오류는 `http_503_model_error`로 기록된다. 이전 번들이나 미등록 사유는 `http_503`으로 남는다. 이는 실제 CPU 연산의 성공 여부와 구분하며, 동일한 추적 ID의 `stage=policy_engine`에서 최종 결과를 확인한다.

## 설치

1. [전용 Terraform 스택](../../../infra/aws/ticket-gpu/README.md)과 런타임을 준비한다. 저장소 루트에서 `bash src/infra/aws-inference/pack.sh "$STAGE"`로 비공개 절대 경로에 코드만 묶는다. 운영 KLUE 체크포인트와 Qwen3 체크포인트를 각각 `models/sentiment`, `models/embedding`에 복사한다. 모델·키·실제 주소·상태 파일은 Git에 두지 않는다.
2. 암호화된 경로로 옮긴 번들에서 `sha256sum --check weights.sha256`로 확인한다. 서버에서 `sudo bash activate.sh "$PWD" "$(tailscale ip -4)"`를 실행한다. 서비스는 시작 전 모델 전체를 검증하고 두 모델을 워밍업한 뒤 사설 IP에만 바인딩한다. `systemctl is-active`만으로 준비 완료를 판단하지 않는다.
3. 인증서는 IP SAN을 사용하며 발급일부터 90일간 유효하다. 만료 14일 전에 `openssl x509 -in /etc/vip-ticket/tls.crt -checkend 1209600 -noout`로 확인하고 새 인증서와 양쪽 클라이언트 신뢰 설정을 함께 갱신한다. 개인 키는 서버에만 둔다. 각 클라이언트 네임스페이스에 Secret `vip-ticket-gpu`를 구성한다. 키 이름은 `ca.crt`(서버 인증서), `VIP_CLIENT_TOKEN`(token 파일의 개행 제외 값), `VIP_TICKET_GPU_IP`(Tailscale IPv4)다. 비밀값은 표준 입력 또는 승인된 비밀 저장소로 전달한다.
4. `render.render(role, deployment)`에 현재 Deployment JSON을 입력한다. 반환된 불변 ConfigMap과 Pod 템플릿을 검토한다. `klue`, `embedding` 클라이언트부터 적용한다. 기존 리소스 버전을 대조한 뒤 템플릿만 교체한다. Recreate 타입 임베딩은 새 템플릿의 임시 Pod를 먼저 검증하고 서비스 엔드포인트에 포함한다. 정식 Pod의 준비와 응답을 확인한 뒤 임시 Pod를 정리한다.
5. 잘못된 토큰의 403 응답, GPU·CPU 감성 라벨과 벡터 일치, 동시 요청, 재부팅 후 인증 응답을 확인한다. `worker`는 마지막에 적용한다. 외부 호출 없이 합성 문장으로 분류 워커와 임베딩 API를 점검한다. `voc_embedding_engine_requests_total`의 backend는 `aws_gpu`와 `intel`로 구분한다.
6. 장애 시 두 모델 서비스의 `VIP_GPU_ENABLED`를 0으로 바꾸면 동일 버전 CPU로 처리한다. 이전 감성 정책 복원은 워커부터 진행하고 대기 작업을 확인한다. 이전 전용 게이트웨이와 CronJob은 중지 상태로 유지한다. 이전 RunPod 엔드포인트는 최소·최대 워커가 0인 채 보존한다.

## 로컬 검증

이 디렉터리에서 `python3 -B -m unittest test_ticket_gpu`를 실행한다. Terraform은 저장소 루트의 `bash infra/aws/ops/check.sh`로 검증한다. 실제 자격 증명, 운영 DB 또는 GPU를 요구하지 않는다.

## 티켓별 추론 경로 확인

분류·임베딩 워커가 `voc.ticket_analysis_outbox.event_id`의 소문자 표준 UUID를 `X-VIP-Trace-ID` 헤더로 보낸다. 분류 요청의 기존 `request_id`는 그대로 유지한다. 감성·임베딩은 T4의 `/try`로, 카테고리는 Gemma의 `/v1/chat/completions`로 전달한다. Gemma 요청은 같은 값을 `X-Request-Id`에도 넣는다. vLLM 자체의 로그 출력 여부는 수신 측 설정에 달려 있다.

- 분류는 ID 1개, 임베딩은 티켓 4건과 각 티켓의 원천 이벤트 최대 4건을 고려해 쉼표로 구분한 ID 최대 16개를 받는다. 누락되거나 잘못된 헤더는 무시하고 기존 추론을 계속한다. ID는 프롬프트, 벡터, 응답 본문, Prometheus 레이블에 넣지 않는다.
- 채택한 결과는 분류·임베딩 **API 성공 로그**의 `trace_id=<UUID> kind=<sentiment|category|embedding> backend=<aws_gpu|intel>` 한 줄로 확인한다. 배치 요청도 ID마다 한 줄을 남긴다. T4의 `stage=t4`는 연산 완료만 의미한다. 시간 초과 뒤 도착한 결과가 버려지고 CPU가 처리할 수 있다. 집계 시 재시도와 중복 ID를 확인한다.
- 워커의 `stage=classification_worker`에는 HTTP 소요 시간, `stage=embedding_worker`에는 배치 인코딩 시간이 남는다. `reuse=cache`와 `reuse=pending`은 기존 결과 또는 진행 중인 연산 공유를 뜻한다. API 로그가 없는 항목이나 구버전 경로를 CPU 처리로 간주하지 않는다. 원본 ID는 내부 로그 대조에만 사용하고 보고서에는 집계값만 남긴다.

### 배포와 검증 순서

1. 기존 설치 절차로 T4 번들을 갱신한다. `render.py`의 `klue`와 `embedding`으로 API를 먼저 교체한다. KLUE는 `server.py`, `gpu_route.py`, `category_gemma.py`를 같은 불변 ConfigMap에서 마운트한다. 이전 `category-code` 마운트가 중복되지 않는지 확인한다.
2. 두 API의 준비 상태를 확인한 후 `render.py`의 `worker`와 `src/infra/registry/embedding_gateway.py`로 빌드한 `ticket-embeddings` 이미지를 배포한다. 혼합 버전에서는 추론은 유지되지만 일부 추적 로그가 없을 수 있다. 롤백은 워커부터 역순으로 한다. DB 변경이나 재색인은 없다.
3. 테스트 티켓 한 건의 같은 ID가 세 종류의 API 로그에 남는지 확인한다. 근무시간 외 또는 격리 테스트의 GPU 실패 시에는 `backend=intel`이 기록되는지 대조한다. 고객 본문, 토큰, 벡터가 추적 로그에 없어야 한다.
