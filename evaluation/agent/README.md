# Agent 평가용 Golden Dataset

저장소 루트에서 Python 3.10 이상으로 실행한다. 표준 라이브러리만 사용하며 네트워크 호출은 없다.

```bash
python3 -m unittest -v evaluation.agent.test_dataset
python3 -c 'from evaluation.agent.dataset import load_dataset; d = load_dataset(); print(len(d.cases), d.digest)'
```

FAQ v2를 바탕으로 만든 합성 문의 20건이다. PENDING은 사람의 정답 검토가 남았다는 뜻이다. END 두 건도 분모에 포함한다. GD-15와 GD-16은 마지막 발화가 같은 맥락 비교용이다. GD-19와 GD-20의 related_only 문항은 확답 근거로 쓰지 않는다.

Runner는 필터링 전에 load_dataset()으로 전체 파일을 검증한다. case.agent_input만 실행 어댑터로 넘긴다. messages()는 대화 순서대로 새 목록을 만든다. case.reference와 expected_decisions는 결과 저장과 채점에만 쓴다.

versions.py의 agent_version과 environment_version에 실제 실행 구성을 전달한다. file_hashes는 저장소 기준의 명시적인 코드·프롬프트 파일 목록만 받는다. 비밀값이나 환경 변수 전체를 구성에 넣지 않는다. 호출자는 모델 리비전과 체크포인트를 확인하고 미확인 값은 UNKNOWN으로 전달한다. 누락 경로는 Version.missing으로 확인한다. RunIdentity는 실행마다 새 UUID를 만들며 Git 커밋과 변경 여부는 버전 해시에서 제외한다. 종료 시 unchanged로 변경을 확인한다. 실제 구성 수집과 저장은 후속 Runner 및 DB 작업에 속한다.

## PostgreSQL 저장

[배포 전제와 격리 테스트](../../src/infra/web-delivery/DB_RELEASE.md#agent-평가-저장소-최초-배포)를 참조한다.
psycopg 3의 전용 autocommit 연결을 Store에 전달한다. 외부 호출은 트랜잭션 밖에서 수행한다.
start → record → score → finish 순서로 사용한다. 환경 변경 시 finish에 INVALID를 전달한다.
재평가는 INCOMPLETE 실행에 대해 claim_retry로 확보한 저장 결과를 사용하고 score에 retry=True를 준다.
중단된 RETRYING은 자동 해제하지 않는다. 최종 유효 도구는 steps의 마지막 OK intent로 집계한다.
실제 행동은 final.action에 기록한다. display에는 공개 승인한 사례 설명과 근거만 넣는다.
