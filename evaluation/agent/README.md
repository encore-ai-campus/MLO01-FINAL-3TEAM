# Agent 평가

| 경로 | 역할 |
| --- | --- |
| [datasets/golden.jsonl](datasets/golden.jsonl) | 합성 문의 20건과 기대 결과 |
| [src/dataset.py](src/dataset.py), [src/versions.py](src/versions.py) | 입력 검증과 버전 계산 |
| [src/collector](src/collector/) | Agent 실행과 정책 검색 근거 수집 |
| [src/evaluator](src/evaluator/) | 규칙 기반 채점과 Judge 호출 |
| [src/runner](src/runner/) | 실행, 재채점, 외부 서비스 연결 |
| [src/storage](src/storage/) | DB 저장과 대시보드용 결과 구성 |
| [sql](sql/), [scripts](scripts/) | 정책 조회 권한 설정 예시와 격리 검증 |
| [tests](tests/) | 회귀 테스트와 합성 입력 |

저장소 루트에서 `python -m evaluation.agent --help`로 실행 옵션을 확인한다. 실제 평가 전 [로컬 Runner](#로컬-runner)의 설정과 비용 안내를 확인한다.

Worker와 backend 의존성을 설치한 환경에서 다음 명령으로 전체 테스트를 탐색한다. 폐기용 DB 연결 정보가 없으면 DB 테스트는 건너뛴다.

```sh
PYTHONPATH=src:src/backend python -m unittest discover -s evaluation/agent/tests -t .
```

평가 환경 해시에는 코드의 상대 경로와 내용이 포함된다. 디렉터리 변경 전후에는 같은 데이터셋과 Agent를 사용해도 평가 환경 버전이 달라진다. 이전 실행의 Judge 재시도는 해당 실행 당시의 코드에서 진행한다.

## Golden Dataset

저장소 루트에서 Python 3.10 이상으로 실행한다. 표준 라이브러리만 사용하며 네트워크 호출은 없다.

```bash
python3 -m unittest -v evaluation.agent.tests.test_dataset
python3 -c 'from evaluation.agent.src.dataset import load_dataset; d = load_dataset(); print(len(d.cases), d.digest)'
```

FAQ v3를 바탕으로 만든 합성 문의 20건이다. PENDING은 사람의 정답 검토가 남았다는 뜻이다. GD-07·08은 END 선택과 확정, 추가 발송·이관 없음, 질문 수 유지, ANSWERED 상태와 마지막 고객 메시지 수신 시각 기준 72시간 만료를 확인한다. 종료 사유는 수집만 한다. GD-15와 GD-16은 마지막 발화가 같은 맥락 비교용이다. GD-19와 GD-20의 related_only 문항은 확답 근거로 쓰지 않는다.

Runner는 필터링 전에 load_dataset()으로 전체 파일을 검증한다. case.agent_input만 실행 어댑터로 넘긴다. messages()는 대화 순서대로 새 목록을 만든다. case.reference와 expected_decisions는 결과 저장과 채점에만 쓴다.

versions.py의 agent_version과 environment_version에 실제 실행 구성을 전달한다. file_hashes는 저장소 기준의 명시적인 코드·프롬프트 파일 목록만 받는다. 비밀값이나 환경 변수 전체를 구성에 넣지 않는다. 호출자는 모델 리비전과 체크포인트를 확인하고 미확인 값은 UNKNOWN으로 전달한다. 누락 경로는 Version.missing으로 확인한다. RunIdentity는 실행마다 새 UUID를 만들며 Git 커밋과 변경 여부는 버전 해시에서 제외한다. 종료 시 unchanged로 변경을 확인한다. 실제 구성은 Runner가 수집해 실행 정보와 함께 저장한다.

## PostgreSQL 저장

[배포 전제와 격리 테스트](../../src/infra/web-delivery/DB_RELEASE.md#agent-평가-저장소-최초-배포)를 참조한다.
psycopg 3의 전용 autocommit 연결을 Store에 전달한다. 외부 호출은 트랜잭션 밖에서 수행한다.
start → record → score → finish 순서로 사용한다. 환경 변경 시 finish에 INVALID를 전달한다.
재평가는 INCOMPLETE 실행에 대해 claim_retry로 확보한 저장 결과를 사용하고 score에 retry=True를 준다.
중단된 RETRYING은 자동 해제하지 않는다. 최종 유효 도구는 steps의 마지막 OK intent로 집계한다.
실제 행동은 final.action에 기록한다. display에는 공개 승인한 사례 설명과 근거만 넣는다.

## Agent와 정책 검색 결과 수집

저장소 루트에서 Worker 및 backend 의존성을 설치한 Python으로 실행한다.

```sh
PYTHONPATH=src:src/backend python -m unittest evaluation.agent.tests.test_collector
```

Runner는 합성 데이터만 사용해 `collect(case.agent_input, policy=policy, now=aware_datetime)`를 호출한다.
결과를 `Store.record(run_id, case.case_id, result, result["latency_ms"], result["status"])`로 저장한다.
운영 큐를 가져오지 않고 같은 그래프와 출력 검사를 거쳐 메모리에서 확정한다. sent는 항상 false다.
steps의 intent는 모델 선택, decide는 규칙 적용, post_search는 검색 후 판단이다. final에는 안전 검사 후 결과가 남는다.
retrieval은 분해된 질문별 후보와 생성 근거를 구별한다. 공개 철회로 invalid가 반환되면 비교 대상에서 제외한다.
외부 Judge의 별도 전송 승인과 전송 직전 재검사는 후속 평가 단계가 담당한다.

Policy에는 고정 회사 UUID 문자열, 전용 읽기 연결 팩토리, 동일 회사로 접근을 제한한 검색 함수,
(버전 UUID 문자열, 문단 UUID 문자열)별 FAQ 매핑을 제공한다. 검색 함수는 기존 semantic.search 규약을 따른다.
`sql/policy_views.sql`은 DBA용 일회성 예시이며 마이그레이션에 포함되지 않는다. 운영 Worker 계정을 재사용하지 않는다.
`python -m evaluation.agent.scripts.check_policy`는 빈 로컬 vip_eval_ci에 schema-order.txt를 적용하고 고정 회사 UUID(int=1)와
qa_policy 역할로 위 뷰를 만든 일회성 테스트 전용이다. PGPORT로 임시 DB 포트를 지정한다.
합성 문서를 생성하고 공개를 철회하므로 실행 후 임시 DB 전체를 폐기한다.

## Evaluator와 Judge

저장소 루트에서 httpx와 jsonschema가 설치된 Python으로 실행한다. HTTP 테스트는 MockTransport만 사용한다.

```sh
python -m unittest evaluation.agent.tests.test_evaluator
```

- 실행마다 Judge를 새로 만든다. 회사에 고정한 Policy와
  외부 제공 승인 함수 approve(case, refs, data)를 주입한다. API 방식은 인증된 동기 httpx.Client를 사용한다. 승인 함수는 전송할 합성 대화와 정답,
  최종 문구, 실제 근거까지 외부 제공 및 개인정보 기준에 맞는지 매번 확인하고 명시적으로 True를 반환해야 한다.
  권한 조회 장애는 예외로, 승인 거부는 False로 구분한다. 실제 호출 전 모델 권한과 비용을 확인한다.
- `report = evaluate(case, result, judge, k=k)`는 수집된 EXECUTED 결과만 채점한다. K를 지정하지 않으면
  보조 Recall은 N/A다. 평가 규칙 버전에는 RULES_HASH와 데이터셋 해시, Judge 버전에는 PROMPT와
  judge.py 해시를 포함한다. 시도별 usage가 없으면 비용을 미확인으로 둔다.
- `store.score(run_id, case.case_id, **report.storage())`로 저장한다. 검색어만 미채점이어도
  확정된 응대 판정은 task_verdict 지표에 보존한다. 불완전한 실행의 응대 판정 범위는
  v_evaluation_metrics의 task_verdict 분모로, 채점 완료 건수는 v_evaluation_summary.scored로 읽는다.
  재평가 때는 같은 원본과 구성으로 retry=True를 사용한다. report.invalid이면 Runner가 실행을
  INVALID로 종료하고 재평가하지 않는다. 실환경 CLI와 비용 합산은 Runner 작업에 포함된다.
- `summarize({case_id: report, ...})`는 응대 성공률과 판정 가능 범위, 전체 채점 완료율을 분리한다.
  P95는 가까운 순위 방식이다. 20건 전체가 아닌 실행이나 미완료 실행은 공식 비교에 쓰지 않는다.

## 로컬 Runner

저장소 루트에서 Worker 및 backend 의존성, httpx와 psycopg 3을 설치한 Python을 사용한다.
아래 run 명령은 실제 추론과 유료 채점을 수행할 수 있다. 환경 승인 및 예산을 먼저 확인한다.

```sh
export PYTHONPATH=src:src/backend
python -m evaluation.agent run
python -m evaluation.agent run --case GD-17
python -m evaluation.agent run --scenario SEARCH_ASK
python -m evaluation.agent retry-judge --run-id <UUID>
```

|설정|내용|
|---|---|
|EVAL_WRITER_DSN, EVAL_POLICY_DSN|vip_eval_writer와 기업 고정 조회 전용 계정의 개별 연결 문자열|
|EVAL_COMPANY, EVAL_APPROVAL_FILE|기업 UUID와 외부 전송 승인 JSON 파일의 로컬 경로|
|EVAL_K, EVAL_INDEX_REVISION|상위 문단 수 1~6, 실제 검색 인덱스 리비전|
|EVAL_MODEL_REVISION, EVAL_FINETUNING|확인한 불변 모델 리비전과 BASE 또는 체크포인트. 미확인 시 생략하고 비교 제외|
|EVAL_JUDGE_PROVIDER|기본값은 `openai`. ChatGPT 로그인 기반 채점은 `codex`|
|EVAL_MAX_JUDGE_REQUESTS|명령당 최대 Judge 호출 수. API 재시도 또는 Codex 프로세스 실행 기준|
|EVAL_JUDGE_KEY|OpenAI API 방식에서만 필요한 Judge 전용 인증 키|
|EVAL_INPUT_USD_PER_MILLION, EVAL_OUTPUT_USD_PER_MILLION|OpenAI API 방식에서만 필요한 입력·출력 100만 토큰당 USD 단가. 캐시 할인 미반영 추정치|

### Codex CLI와 저장 결과 재채점

`codex login status`가 ChatGPT 로그인을 표시하는 환경에서 실행한다. Codex CLI 0.180.0으로 검증했다.
아래 명령은 공통 DB 연결, 외부 전송 승인 파일, 호출 상한 설정이 필요하다.

```sh
export EVAL_JUDGE_PROVIDER=codex
python -m evaluation.agent regrade --run-id <원본-UUID>
python -m evaluation.agent retry-judge --run-id <새-UUID>
```

- `regrade`는 전체 실행 한 건의 저장 응답을 새 실행으로 채점한다. 원본이 COMPLETED 또는 INCOMPLETE이고 모든 사례의 실행 결과가 있어야 한다. 같은 데이터셋, 문항 스냅샷, 입력 해시, 회사 및 현재 공개 정책 권한을 확인한다. 수집기, 추론 서버, 검색 인덱스를 호출하지 않는다.
- 원래 Agent 버전과 커밋, 응답, 검색 근거, 지연 시간을 유지한다. 각 결과의 `source_run_id`에 직전 원본을 남기고 Judge 호출 기록은 새로 시작한다. CLI 버전과 모델명, 채점 코드가 평가 환경에 반영된다. 같은 환경에서 다시 채점한 두 실행을 Grafana에서 비교한다.
- 부분 실패 시 새 실행 ID로 `retry-judge`를 호출한다. 같은 Judge 환경에서 실패한 사례만 처리한다. `run`에도 같은 제공자 설정을 적용할 수 있다.
- Codex는 의미 평가가 필요한 사례마다 별도 임시 폴더에서 `codex exec --ephemeral`을 실행한다. 승인된 합성 입력과 공개 근거를 표준 입력으로 전달한다. 로그인 오류나 실행 실패 시 API로 자동 전환하지 않는다. CLI가 보고한 토큰 수를 저장하며 구독 사용량에 API 단가를 적용하지 않는다.

Agent는 기존 Worker의 VOC_LLM_PROVIDER 및 vLLM 설정을 사용한다. 검색은
VOC_EMBEDDING_POLICY_QUERY_URL, VOC_EMBEDDING_INDEX_URL, VOC_EMBEDDING_QUERY_REVISION,
VOC_EMBEDDING_QUERY_TOKENIZER_FILE과 서비스의 인증 설정을 사용한다.
인덱스 주소는 인프라에서 기업 범위를 강제한 경로로만 설정한다. CLI는 승인된 주소 일치만 확인한다.

정책을 갱신할 때는 20건의 `policy_reference`에 같은 고객용 문서 URL, 양의 정수 `version`, 시행일 `effective_date`(YYYY-MM-DD)를 지정한다. 변경된 문항의 정답을 검토하고 JSONL 해시와 승인 파일의 버전 UUID, 문단 매핑, 검색 인덱스를 갱신한다. 문서 URL의 UUID와 승인 파일의 버전 UUID는 별개다.
Runner는 모델 호출 전에 공개 정책의 문서 ID, 승인된 버전 UUID, 버전 번호, 시행일과 참조 문항 매핑을 확인한다. 재채점은 해당 실행의 스냅샷과 저장된 환경을 기준으로 공개 정책을 다시 확인한다.

승인 파일은 관리자가 외부 제공을 승인한 합성 데이터셋과 공개 FAQ 문단만 포함한다.
저장소 밖에서 관리하며 매 전송 직전에 다시 읽는다. 아래는 비활성 예시다.

```json
{"company":"<회사 UUID>","dataset":"<JSONL SHA-256>","external_judge":false,
 "faq_version":"<승인된 문서 버전 UUID>","sections":{"<문단 UUID>":"Q01"},
 "scoped_index":"<기업 고정 검색 주소>"}
```

승인된 경우에만 external_judge를 true로 설정한다. 인증 키를 JSON에 넣지 않는다.
retry-judge는 기존 스냅샷과 ENV를 사용한다. Agent·인덱스 호출 없이 정책 공개 범위와
전송 승인, 원본 해시, 채점 버전을 확인한다. 승인 철회나 데이터 변경으로 INVALID가 되면 재사용하지 않는다.
이미 RETRYING인 사례는 자동 재실행하지 않는다. 비용과 실행 프로세스를 먼저 확인한다.

표준 출력은 실행 ID, 상태, 분모별 지표, 실패·미채점 ID와 추정 비용을 담은 JSON이다.
사용량을 확인할 수 없는 시도가 있으면 비용은 null이다. 종료 코드 0은 채점 완료(오답 포함),
1은 미완료 또는 무효, 2는 인자·설정·실행 오류다. 실 API를 사용하지 않는 테스트는
`python -m unittest evaluation.agent.tests.test_runner`로 실행한다. DB 통합 테스트는 폐기용
vip_upgrade_ci에만 EVALUATION_TEST_DSN을 설정한 경우 실행된다.
