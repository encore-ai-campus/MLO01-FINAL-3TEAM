# Discord Agent 로컬 검증

신규 접수는 기본 비활성이다. 실제 Discord나 운영 DB를 사용하지 않는다. 추론 Worker는 발송을 예약한다. 검증 스크립트는 Discord 통신을 모의 객체로 대체한다.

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

## 로컬 장애 검증 구성

- 격리 테스트는 test_agent_schema.sh에서 신규 및 이전 스키마에 대해 실행한다. maintenance의 watch는 독립 프로세스로 동작하며 마지막 생존 시각부터 300초와 발송 성공부터 72시간을 검사한다. delivery 모드는 실제 전송 경로이므로 로컬 Compose 및 k3s 구성에 포함하지 않는다.
- 이미지 voc-agent:local은 src를 빌드 문맥으로 workers/agent/Dockerfile에서 만든다. compose.local.yaml은 TEST_SOCKET, TEST_AGENT_USER, TEST_WATCH_USER를 사용한다. k3s.local.yaml은 단일 로컬 테스트 노드의 /tmp/voc-agent-test-db 소켓, agent-test-worker-db와 agent-test-watch-db Secret(PGUSER 등)을 요구한다. DB 이름은 agent_test이며 실서비스 자격 증명을 사용하지 않는다.
- 추론 Worker 두 개는 호스트 루프백의 로컬 모델에 접근한다. 테스트 DB 계정은 voc_agent_worker로 역할 전환이 가능해야 한다. 별도 감시 계정에는 테스트 티켓 잠금·이관·종료 권한이 필요하다. 이 설정은 신규 접수를 활성화하지 않는다.
- collector 이후 monitoring/schema.sql을 적용하면 voc_monitor.agent_metrics 집계를 읽는다. Grafana 데이터 파이프라인의 상세 분석에서 Agent Operations를 조회한다. 캐시 수치가 누락되면 0으로 간주하지 않는다.
