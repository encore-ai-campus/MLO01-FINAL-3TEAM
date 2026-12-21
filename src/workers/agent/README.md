# Discord Agent 로컬 검증

신규 접수는 기본 비활성이다. 실제 Discord나 운영 DB를 사용하지 않는다. Worker는 발송 예약까지만 기록하며 네트워크 발송을 수행하지 않는다.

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

발송 Worker는 최초 발송을 시도하기 직전 예약 트랜잭션에서 voc.agent_delivery_ready(회사 ID, 티켓 ID, 요청 키)를 호출한다. false일 때도 상태 변경을 커밋하고 전송을 중단한다. 재시도 시 정책 유효성 확인과 전송 결과 대조는 #321에서 연결한다. 발송 전에는 질문 횟수와 72시간 기한을 갱신하지 않는다.
