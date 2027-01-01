# Agent 로컬 검증

[Worker 3종 배포와 활성화·중지 절차](DEPLOYMENT.md)

신규 접수는 기본 비활성이다. 실제 Discord나 운영 DB를 사용하지 않는다. 추론 Worker는 발송을 예약한다. 검증 스크립트는 Discord 통신을 모의 객체로 대체한다.

### END 처리

LLM이 대화 전체를 보고 감사·확인, 자체 해결, 문의 철회, 명시적 종료 중 하나를 선택한다. 이전 답변 완료 이력은 필요하지 않다. END는 기존 commit에서 실행 버전과 임대를 확인하고 발송 예약 없이 답변완료(ANSWERED)로 저장한다. 마지막 고객 메시지 수신 시각에서 72시간 뒤 Watch가 CLOSED로 변경한다. 그 전에 후속 문의가 오면 기존처럼 PENDING으로 돌아간다.

Worker 배포 전 플랫폼 V0014가 적용되어야 한다. 기존 판단 이력에서 END 사유와 맥락을 확인할 수 있다. Watch는 같은 버전에서 처리된 메시지를 구분하기 위해 voc.agent_run의 ticket_id, revision, outcome을 읽는다.

신규 접수를 활성화하면 요일과 시각에 관계없이 문의를 처리한다. 실제 모델 장애, 상담사 요청, 72시간 만료 규칙은 유지한다.

## 공통 Policy RAG

Agent는 티켓의 회사 ID와 질문으로 `apps.chat.customer_policy.search`를 직접 호출한다. 관리자가 공통 문서함에 게시한 시행 중 문서(`document_kind='customer'`)만 대상이다. 별도 승인 단계는 없다. Worker의 DB 역할은 원본 대신 제한된 뷰를 사용한다.

웹과 같은 `VOC_EMBEDDING_POLICY_QUERY_URL`, `VOC_EMBEDDING_INDEX_URL`, `VOC_EMBEDDING_QUERY_REVISION`(기본값은 `VOC_EMBEDDING_REVISION`)과 토크나이저 파일 경로(`VOC_EMBEDDING_QUERY_TOKENIZER_FILE` 또는 `VOC_EMBEDDING_TOKENIZER_FILE`)를 Worker에도 제공한다. 인증이 필요하면 같은 embedding_api_token 시크릿을 마운트한다. 벡터 후보가 있으면 공통 검색기가 BM25 결과와 결합한다. 벡터 설정이나 후보가 없으면 기존 검색기의 키워드 검색을 사용한다. 검색 장애나 근거 부족 시 상담사에게 이관한다.

생성 후 `still_allowed`로 전체 근거를 확인하고, 발송 예약과 실제 발송·재시도 시점에도 문서 분류와 게시·시행 상태를 검사한다.

## 배포 시 GPU 연결

추론 Worker에 웹과 동일하게 `VOC_LLM_PROVIDER=aws_gpu`를 지정한다. `VOC_AWS_GPU_HOST`에는 Tailscale 호스트명만 넣고 https:// 및 /v1은 제외한다. `VOC_AWS_GPU_API_KEY`는 Secret으로 주입하거나 /run/secrets/voc_aws_gpu_api_key 파일로 마운트한다. 사설 CA 사용 시 `VOC_AWS_GPU_CA_FILE`에 마운트 경로를 지정한다. AWS 모드에서는 첫 추론 직전에 인증된 GET /v1/models로 모델을 확인한다. 조회 결과는 프로세스별로 60초간 보관하고 만료 후 다음 요청에서 갱신한다. 모델이 하나면 해당 ID를 사용한다. 여러 개면 목록에 있는 VOC_AWS_GPU_MODEL 값으로만 선택한다.

모델이 사라졌거나 응답 모델이 다르면 캐시를 비우고 기존 재시도 한도 안에서 다시 조회한다. 조회 실패, 빈 목록, 모호한 선택이 계속되면 기존 상담사 이관 절차를 따른다. 각 추론 시도의 모델 ID는 voc.agent_call에 기록한다. 모델 목록만 조회하고 추론하지 않은 경우 호출 기록을 생성하지 않는다.

AWS 모드에서는 OPENAI_BASE_URL을 무시하고 다른 제공자로 재시도하지 않는다. /v1/chat/completions에서 도구 호출과 JSON Schema 출력을 지원해야 한다. Agent는 입력 한도 확인용 POST /tokenize와 복구용 GET /health도 필요하다. 실제 환경에서 프록시 경로와 인증을 확인한 뒤 신규 문의를 활성화한다. 로컬 테스트는 제공자를 비우거나 local로 두고 기존 OPENAI_BASE_URL을 사용한다.

이미지의 기본 명령은 오프라인 검사다. 실제 서비스는 추론(runtime, 배포 환경에서 DATABASE_URL 및 DB 역할 필요), 발송(maintenance delivery), 장애·만료 감시(maintenance watch)를 별도로 기동한다. 발송에는 VOC_AGENT_BOT_ID, VOC_DISCORD_REPLY_SOURCE_COMPANY, VOC_DISCORD_REPLY_PARENT_ID와 봇 자격 증명이 필요하다. 기존 수집 경로와 회사 매핑, 비공개 문의 스레드, DB 초기화 및 권한을 확인한다. voc.agent_watch 활성화 이전의 티켓은 기존 경로를 유지한다.

## 모델 호출 검증

Worker는 판단과 정책 근거 검증을 포함한 각 생성 요청 직전에 같은 vLLM의 `/tokenize`로 대화·도구·지시문을 계산한다. 서버의 `max_model_len`에서 출력 예산을 뺀 길이까지 허용한다. 로컬 설정은 4,096에서 512를 뺀 3,584토큰이다. 초과하면 생성을 건너뛰고 `CONTEXT_LIMIT`으로 이관한다. 토큰 계산도 호출 시간 제한에 포함된다.

`voc.agent_call.result_code`의 `INVALID_TOOL`은 도구 형식 또는 인자 검증 거부를 뜻한다. 한 번의 재시도까지 거부되면 답변을 발송하지 않고 `INFERENCE_FAILED`로 이관한다.

## 추론 중단과 이관 안내

추론 연결이 끊기면 호출 결과를 `INTERRUPTED`로 남긴다. 기존 재시도 1회의 시간 예산에서 최대 60초까지 로컬 vLLM의 `/health`를 확인한다. 기다리는 동안에도 작업 소유권과 장애 상태를 검사한다. 복구되지 않으면 남은 예산으로 마지막 시도를 수행한다.

새 이관은 동일 트랜잭션에서 `voc.agent_handoff_notice`에 안내 1건을 예약한다. 기존 이관은 소급 발송하지 않는다. 스키마와 이관 함수 적용 후 기존 `maintenance delivery` 루프에서 안내도 처리한다. 이 명령은 실제 발송 경로이므로 로컬 검증에는 모의 전송을 주입하는 `test_agent_schema.sh`를 사용한다.

- 이관 사유·분석·고객 원문을 제외한 고정 안내만 보낸다. 이미 답변했거나 종료된 건은 취소한다.
- 발송 전 실패 또는 확정 거절은 동일 본문과 nonce로 최대 3회 재시도한다. 서버의 대기 지시를 우선한다.
- 전송 결과가 불확실하면 `unknown`으로 보류한다. 운영자가 발송 증거를 확인할 때까지 자동 재발송하지 않는다. 안내 결과는 이관·분석·배정·질문 횟수·기한을 바꾸지 않는다.

## 실행

저장소 루트에서 src와 src/backend를 PYTHONPATH에 넣는다. Worker 의존성은 requirements.txt에 정의했다. 격리 시나리오는 추가로 backend와 collector 테스트 의존성, Docker의 pgvector/pgvector:pg16 이미지가 필요하다. 모델은 별도 환경에 준비한다.

```bash
export PYTHONPATH=src:src/backend
python -m workers.agent
python -m unittest workers.agent.test_worker
bash src/collector/test_agent_schema.sh
```

검증한 google/gemma-4-E4B-it 리비전은 4ecc2ba63bcac23ba4a767fc87025b1450f84c9c다. 로컬 모델 디렉터리 아래 model에 원본 파일, venv에 vLLM 0.35.0을 둔다. 첫 명령은 별도 터미널에서 실행한 뒤 종료할 때 Ctrl+C를 누른다.

```bash
bash src/workers/agent/serve_local.sh "$LOCAL_GEMMA"
AGENT_TEST_LOCAL_GPU=1 bash src/collector/test_agent_schema.sh
```

두 번째 명령은 임시 DB에 고정 시각과 가상 문의를 구성한다. Worker 전용 역할로 동시 선점, 소유 만료, 구버전 결과 거부, 생존 신호, 마감, 공개 철회 및 복합 질문을 검사한다. 실제 독립 프로세스도 다음 형식으로 실행한다.

```bash
python -m workers.agent.runtime --socket "$TEST_SOCKET" --database "$TEST_DB" --build "$BUILD_ID" --once --compare
```

로컬 PostgreSQL 연결 계정은 voc_agent_worker 역할을 사용할 수 있어야 한다. --once가 없으면 대기열을 계속 확인한다. 기본 호출 제한은 300초이고 비교 실험은 시도당 60초와 실행당 180초다. 모델은 루프백 주소만 사용한다. 대화·정책 본문은 호출 이력에 복제하지 않는다.

## 발송 연동

발송 Worker는 최초 발송을 시도하기 직전 예약 트랜잭션에서 voc.agent_delivery_ready(회사 ID, 티켓 ID, 요청 키)를 호출한다. false일 때도 상태 변경을 커밋하고 전송을 중단한다. 재시도 전에도 정책을 재확인한다. 거절 응답은 같은 nonce로 최대 세 차례 재시도하며 2·4·8초와 Retry-After 중 더 긴 시간을 적용한다. 응답 유실 시 최근 100건에서 본문·nonce·봇·스레드와 시각이 일치하는 단일 기록만 인정한다. 확인할 수 없거나 발송 도중 프로세스가 중단되면 unknown으로 보류한다. 별도로 확인한 기록은 recovery.reconcile로 대조한다. 발송 전에는 질문 횟수와 72시간 기한을 갱신하지 않는다.

## 전체 장애와 상담사 이관

- 독립 감시기가 전체 장애 300초를 확인하면 `voc.agent_outage`에 장애 시작과 5분 도달 시각을 기록한다. 이때 PENDING·PROCESSING 티켓 ID를 잠긴 행까지 `voc.agent_outage_target`에 한 번 저장하고 이관을 시작하기 전에 커밋한다.
- 복구를 확인하면 `recovered_at`을 기록하고 신규 문의 처리를 재개한다. 서버 수신 시각이 5분 도달 시각 이상, 복구 시각 미만이면 복구 후 Silver에 도착해도 바로 이관한다.
- 감시기는 Worker 상태와 독립적으로 한 번에 최대 200건을 처리한다. 잠긴 행과 발송 결과 미확정 건은 보류한다. 대상이 남아 있는 동안 Worker의 재선점과 기존 실행의 답변 확정을 차단한다.
- 이관과 대상 삭제는 같은 트랜잭션에서 처리한다. 잔여 대상이 0건이면 `completed_at`을 기록한다. 이 시각은 확정된 이관 작업의 완료만 뜻하며 Worker의 복구 여부와 독립적이다.

## 로컬 장애 검증 구성

- 격리 테스트는 test_agent_schema.sh에서 신규 및 이전 스키마에 대해 실행한다. maintenance의 watch는 독립 프로세스로 동작하며 마지막 생존 시각부터 300초와 발송 성공부터 72시간(END는 마지막 고객 메시지 수신부터 72시간)을 검사한다. delivery 모드는 실제 전송 경로이므로 로컬 Compose 및 k3s 구성에 포함하지 않는다.
- 이미지 voc-agent:local은 src를 빌드 문맥으로 workers/agent/Dockerfile에서 만든다. compose.local.yaml은 TEST_SOCKET, TEST_AGENT_USER, TEST_WATCH_USER를 사용한다. k3s.local.yaml은 단일 로컬 테스트 노드의 /tmp/voc-agent-test-db 소켓, agent-test-worker-db와 agent-test-watch-db Secret(PGUSER 등)을 요구한다. DB 이름은 agent_test이며 실서비스 자격 증명을 사용하지 않는다.
- 추론 Worker 두 개는 호스트 루프백의 로컬 모델에 접근한다. 테스트 DB 계정은 voc_agent_worker로 역할 전환이 가능해야 한다. 별도 감시 계정에는 테스트 티켓 잠금·이관·종료 권한이 필요하다. 이 설정은 신규 접수를 활성화하지 않는다.
- collector 이후 monitoring/schema.sql을 적용하면 voc_monitor.agent_metrics 집계를 읽는다. Grafana 데이터 파이프라인의 상세 분석에서 Agent Operations를 조회한다. 캐시 수치가 누락되면 0으로 간주하지 않는다.

## W17 격리 실행

저장소 루트에서 PYTHONPATH와 Python 환경을 위와 같이 준비한다. 각 명령은 별도의 임시 DB를 만들며, 신규 접수 전환은 해당 DB에서만 일어난다. 설정을 조합하면 시험 데이터가 섞일 수 있어 아래 명령은 따로 실행한다.

```bash
bash src/collector/test_agent_schema.sh
AGENT_TEST_LOCAL_GPU=1 AGENT_ACCEPTANCE=1 bash src/collector/test_agent_schema.sh
AGENT_TEST_LOCAL_GPU=1 AGENT_ACCEPTANCE=1 AGENT_FOCUS=handoff bash src/collector/test_agent_schema.sh
AGENT_TEST_LOCAL_GPU=1 AGENT_ACCEPTANCE=1 AGENT_FOCUS=limit bash src/collector/test_agent_schema.sh
AGENT_TEST_LOCAL_GPU=1 AGENT_ACCEPTANCE=1 AGENT_FOCUS=correction bash src/collector/test_agent_schema.sh
python -m workers.agent.check_inference
AGENT_LOAD_TEST=1 bash src/collector/test_agent_schema.sh
AGENT_MONITOR_TEST=1 bash src/collector/test_agent_schema.sh
docker build -t voc-agent:integration-322 -f src/workers/agent/Dockerfile src
AGENT_COMPOSE_TEST=1 bash src/collector/test_agent_schema.sh
python -m workers.agent.report "$PLAN" "$REVIEWED_JSON" "$NEW_REPORT_DIRECTORY"
```

- GPU 시험은 별도 터미널에서 serve_local.sh를 실행한 뒤 시작한다. OBS는 합성 입력과 실제 모델 응답을 기록한다. 모의 Discord가 수락한 ID와 DB 이력을 비교한다. 명령의 정상 종료만으로 의미상 정답이 보장되지 않는다.
- 부하 시험은 한 단계 1초, 최대 8개 DB 연결로 Bronze와 Silver를 직접 기록한다. 단계가 끝나면 고정 질문을 예약하고 모의 발송으로 대기열을 비운다. 지연 시간은 예정 시점부터 Silver 저장 완료까지다.
- 모니터링은 로컬 이미지 python:3.12-slim, prom/prometheus:v3.5.1, grafana/grafana:12.3.2를 요구한다. 외부 연결이 없는 네트워크에서 집계값을 1초 간격으로 대조한다.
- Compose 검증은 실행별 프로젝트를 만든다. 추론 연결은 차단하고 테스트에서 시작한 Worker 한 개를 종료해 다른 Worker의 작업 회수와 감시를 확인한다. 세션 종료 뒤 전용 컨테이너를 정리한다.
- 보고서 입력은 설계 문서 테스트케이스.md와 실행 증거를 검토한 JSON이다. results 객체는 사례 ID별 [판정, 근거]이며 summary는 설명 목록이다. load, model, acceptance는 표를 만들 행 목록이다. 빈 결과나 73건 누락은 거부하고 이전 디렉터리를 덮어쓰지 않는다. 실패 판정이 있으면 파일을 저장하고 종료 코드 1을 반환한다.
