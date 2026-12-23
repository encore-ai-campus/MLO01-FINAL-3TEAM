# 수집부터 분석 큐 등록까지의 지연 측정

[읽기 전용 SQL](../tools/pipeline-latency.sql)은 최근 7일간 수집되어 티켓으로 연결된 최초 이벤트를 경로별로 집계한다. PostgreSQL의 읽기 전용 계정으로 실행한다. 조회 제한은 10초다.

```sh
psql -X -v ON_ERROR_STOP=1 -f tools/pipeline-latency.sql
```

특정 검증 건은 파일 복사본의 `params`에서 `NULL::text`를 8자리 티켓 번호 문자열로 바꾼다. 기간은 수집 시각 기준 `[since_at, until_at)`이다. 시간대를 명시해 기간을 고정한다. 결과에는 경로, 단계, 건수와 밀리초 단위 통계만 나온다. 최초 티켓을 만들지 못한 수집 실패, 기존 티켓의 후속 메시지는 대상에서 빠진다.

## 시간의 의미

자동 고객 확인 경로는 첫 Silver 저장 중 문의 유형이 확정되면 [표준화 요청](../src/collector/schema.sql)을 다시 등록한다. [큐 초기화 트리거](../src/collector/standardize_queue_schema.sql)가 1차 선점·결과 시각을 지운다. Silver 행의 `standardized_at`은 첫 INSERT 트랜잭션 시작 시각으로 남는다. [2차 저장](../src/collector/silver.py)이 문의 유형을 갱신하면 [티켓 생성과 분석 큐 등록](../src/collector/ticket_schema.sql)이 같은 트랜잭션에서 실행된다.

| 단계 | 시작 → 끝 | 포함되는 시간 |
|---|---|---|
| 01 | Bronze received_at → capture published_at | 수집기에서 찍은 시각부터 전달·폴링·저장·아카이브 처리까지 |
| 02 | capture published_at → Silver standardized_at | 첫 표준화, 결과 전달 및 첫 저장 트랜잭션 시작까지 |
| 03 | Silver standardized_at → auto_customer_confirmed_at | 첫 저장 트랜잭션에서 고객 문의로 자동 확인하기까지 |
| 04 | 자동 확인 → queue_claimed_at | 첫 저장 마무리와 재등록된 요청의 2차 선점 대기 |
| 05 | queue_claimed_at → queue_result_at | 2차 Flink 요청 조회, 표준화, JDBC 왕복과 결과 기록 |
| 06 | queue_result_at → 분석 queued_at | 결과 기록 후 최종 저장 트랜잭션이 시작될 때까지 |
| 07 | 분석 queued_at → queue_completed_at | Silver 갱신, 티켓 생성, 분석 큐 삽입 등을 포함한 최종 저장 완료 표시까지 |
| 08 / 09 | Bronze received_at → 분석 queued_at / queue_completed_at | 각각 01~06, 01~07의 티켓별 합계에 대한 통계 |

`queued_at`의 기본값 `now()`는 트랜잭션 시작 시각이다. `queue_completed_at`도 커밋 직전의 표시라 다른 워커의 실제 조회 가능 시각은 더 늦을 수 있다. 수집기와 DB 시계가 어긋나면 01과 총시간이 달라진다. 구간별 P95를 더해 전체 P95로 쓰지 않는다.

`auto_replay`는 Silver v4, 동일 본문 버전, 전처리 v1의 감성·카테고리·임베딩 세 종류가 동시에 등록되고 2차 시도 1회, 저장 실패 0회인 경우다. 이외 경로는 첫 제외 사유별로 건수만 반환한다. `incomplete`에는 과거 이관으로 선점 시각이 없는 행도 포함될 수 있다.

## 배포 후 대기와 처리 구분

[db-worker](../src/collector/postgres_queue.py)는 처리 트랜잭션 종료 후 `trace_id`에 원천 이벤트 UUID를 기록한다. 검증용 UUID를 기준으로 `stage=bronze`, `stage=silver outcome=requeued`, `stage=silver outcome=stored` 순서를 확인한다. 원본, 본문, 고객 식별자와 오류 내용은 남기지 않는다. UUID가 유효하지 않으면 `invalid`로 대체한다.

- `wait_ms`는 수집 시각 또는 Flink 결과 기록부터 DB의 조회 시각까지다. 가시성 지연, 폴링과 앞선 작업 대기를 포함한다.
- `process_ms`는 조회 결과를 받은 직후부터 트랜잭션 종료까지 단조 시계로 측정한다. SELECT 응답 전송 시간은 빠진다.
- Silver의 `flink_claim_ms`는 표준화 요청 트랜잭션 시작부터 선점까지다. 첫 저장 처리와 일부 겹치므로 합산하지 않는다. `flink_work_ms`는 각 회차의 선점부터 결과 기록까지다.
- 수집 대기가 크면 두 큐 모두 비었을 때의 db-worker 500ms 휴면을, 선점 지연이 크면 [Flink 운영 모드](../src/collector/flink/PostgresQueueJob.java)의 유휴 폴링 250ms와 적체를 함께 확인한다. 주기 변경 전후에는 DB 조회량과 CPU도 같이 측정한다.
