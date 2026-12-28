# 티켓 분류 워커 병렬 처리

## 큐 처리 방식

티켓 하나에 카테고리와 감성 작업이 각각 등록된다. KLUE 배포 설정은 같은 큐를 읽는 워커를 두 개 실행한다. 두 워커가 비어 있으면 서로 다른 작업을 가져와 모델을 동시에 호출할 수 있다. 여러 티켓이 밀려 있다면 각 워커가 서로 다른 티켓을 처리할 수도 있다.

1. 워커는 미발행 요청과 실행할 작업을 각각 `FOR UPDATE SKIP LOCKED`로 선택한다. 회사, 이벤트, 전처리 버전, 본문 버전과 분석 종류가 같은 작업은 하나만 등록된다.
2. 작업을 선점한 트랜잭션이 끝난 뒤 모델을 호출한다. 다른 워커는 모델 응답을 기다리는 동안 다음 작업을 처리할 수 있다.
3. 결과 저장은 티켓 행에서 직렬화한다. 만료된 시도의 응답과 수동으로 수정한 값은 기존 검증 규칙으로 보호한다. 재시도 시 모델 호출은 반복될 수 있다.

## 배포와 확인

- `values-klue.json`은 `worker.replicas=2`, `worker.schemaMode=verify-schema`를 사용한다. 신규 환경의 기본 설정은 워커 한 개다. 복수 워커로 시작하기 전에 스키마 적용을 마쳐야 한다.
- 기존 운영 스키마에 추가 마이그레이션은 필요 없다. 승격 전 배포의 목표·최신·가용 복제 수를 비교한다. 두 워커가 모두 준비돼야 한다.
- 롤백할 때는 `worker.replicas=1`로 복원한다. 작업 중 종료된 워커가 있다면 기존 임대 만료와 재시도 기록을 확인한다. 큐를 임의로 비우거나 재등록하지 않는다.
- 격리 PostgreSQL에서 `test_two_workers_overlap_on_one_ticket_without_duplicate_attempts`는 두 연결이 모두 추론 단계에 도착한 뒤에만 모의 응답을 반환한다. 각 작업의 저장 결과와 시도 횟수를 확인한다. 테스트용 DSN에 운영 DB를 지정하지 않는다.

### 처리 구간 확인

아래 읽기 전용 쿼리는 최근 한 시간 동안 두 분석이 모두 첫 시도에 성공한 요청만 집계한다. 대기 시간은 큐 등록부터 감성 작업 시작까지이며, 겹침은 두 작업의 시도 구간 기준이다. 추론 HTTP 시간과 모델 내부 연산 시간은 별도로 비교한다.

```sql
WITH paired AS (
    SELECT j.company_id, j.event_id, j.preprocess_version, j.body_version,
           max(a.started_at) < min(a.finished_at) AS overlapped,
           max(a.started_at - j.queued_at) FILTER (WHERE j.analysis_kind = 'sentiment') AS wait_time
    FROM voc.classification_job j
    JOIN voc.classification_attempt a USING (request_id)
    WHERE j.queued_at >= now() - interval '1 hour'
      AND j.analysis_kind IN ('sentiment', 'category')
      AND j.state = 'succeeded' AND j.attempt_count = 1
      AND a.outcome = 'succeeded' AND a.attempt_no = 1
    GROUP BY j.company_id, j.event_id, j.preprocess_version, j.body_version
    HAVING count(DISTINCT j.analysis_kind) = 2
)
SELECT count(*) AS pairs, count(*) FILTER (WHERE overlapped) AS overlapping_pairs,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY wait_time) AS median_wait
FROM paired;
```

## CPU 비교 방법

[벤치마크 스크립트](../src/workers/classification/benchmark_sentiment.py)를 모델 서빙 이미지의 별도 컨테이너에서 실행한다. 실제 트래픽과 연결하지 않고 동일한 체크포인트를 `MODEL_PATH`에 준비한다. CPU 전용 PyTorch, cgroup v2, `voc_models` 모듈이 필요하다. 입력은 합성 문장으로 고정한다.

```bash
cd /app
MODEL_ANALYSIS_KINDS=sentiment PYTHONPATH=/app python -B /tmp/benchmark_sentiment.py
```

워밍업 후 각 조건을 다섯 번 측정한다. `ms`는 토큰화와 추론을 포함한 경과 시간이고 `cpu_ms`는 같은 구간의 컨테이너 CPU 사용 시간이다. 원격 API 왕복과 큐 대기는 제외한다. 스레드 수를 바꾸는 코드는 운영 서빙 프로세스에서 실행하지 않는다.

### 합성 입력 측정 결과

같은 체크포인트를 올린 별도 CPU Pod에서 측정했다. 게스트는 6 vCPU, 벤치마크 컨테이너는 CPU 한도 4개, PyTorch는 2.9.1 CPU 빌드다. 실제 서빙 프로세스의 설정은 변경하지 않았다.

| 입력 길이 | 1스레드 | 2스레드 | 4스레드 |
| --- | ---: | ---: | ---: |
| 41자 | 1.90초 | 1.81초 | 2.45초 |
| 164자 | 5.11초 | 5.30초 | 5.15초 |
| 328자 | 7.52초 | 7.00초 | 10.24초 |

[측정값 45개](sentiment-cpu-samples.csv)에서 같은 길이의 분류 결과는 모두 일치했다. 측정 구간에 컨테이너의 CPU 제한으로 강제 대기한 횟수는 0회였다. 공유 호스트의 부하와 입력별 편차가 있으므로 이 결과만으로 운영 처리량을 예측하기 어렵다.

328자에서 2스레드의 중앙값은 1스레드보다 약 7% 짧았지만 CPU 사용 시간 중앙값은 7.50초에서 8.83초로 늘었다. 4스레드는 328자에서 다섯 번 중 세 번이 워커의 10초 HTTP 제한 시간을 넘었다. 1스레드도 한 번 넘었다. 기준 설정은 1스레드로 유지하고, 운영 입력 길이 분포에 맞춘 동시 부하 시험에서 지연과 재시도율을 함께 비교한다.
