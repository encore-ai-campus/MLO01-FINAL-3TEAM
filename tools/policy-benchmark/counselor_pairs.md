# 상담사 규정 찾기 비교 검증

## 실행 방법

저장소 최상위에서 실행한다. 외부 모델 호출과 데이터베이스 연결은 사용하지 않는다.

```sh
python3 -B -m unittest discover -s tools/policy-benchmark -p 'test_counselor_pairs.py'
PYTHONPATH=src/backend python3 -B -m unittest discover -s src/backend/tests -p 'test_counselor_grounding.py'
PYTHONPATH=src/backend python3 -B tools/policy-benchmark/financial_evidence_probe.py
python3 -B tools/policy-benchmark/counselor_pairs.py measurements.jsonl
```

금융 검사는 합성 질문과 가상 근거를 사용한다. 항목이 없는데 일반 취소 규정을 적용하는 오류와, 관련 문서가 있는데 답변을 보류하는 오류를 따로 센다. 두 항목을 함께 요청하면 각각 근거가 필요하다. 비용이 배송 질문의 배경이라면 비용 규정이 없어도 이 검사에서 중단하지 않는다. 항목이 있다고 답변이 확정되지는 않는다. 인용 검증과 권한 검사는 별도로 수행한다.

## 측정 파일

측정 결과에서 질문과 답변, 사용자 이름, 추적 식별자를 제거하고 각 실행을 JSON 한 줄로 기록한다. 비교하려는 조건 하나만 바꾸고 질문·모델·문서·동시성을 고정한다. 같은 질문을 연달아 비교하되 실행 순서를 번갈아 바꾼다. 표본이 적으면 반복 횟수와 서로 다른 질문 수를 분리해 해석한다.

| 키 | 의미 |
|---|---|
| study, case, repeat | 실험 구분, 비식별 문항 번호, 0 이상의 반복 구분 번호 |
| arm | 변경 전 off 또는 변경 후 on |
| supported | 평가 문서에서 답변 근거가 있는 문항인지 나타내는 참·거짓 값 |
| answered, passed, error | 인용된 답변 여부, 사전 채점 기준 통과 여부, 요청 오류 여부 |
| ms, search_ms, draft_ms, verify_ms | 전체 시간과 검색·초안·검증 소요 시간. 단위는 밀리초 |
| inference_ms, bridge_ms | 모델 HTTP 호출 시간의 합과 로컬 측정기에서 웹 중계 구간에 추가된 시간. 초안·검증과 중복되므로 합산하지 않는다 |
| input_tokens, output_tokens, calls | 모델 사용량에 기록된 입력·출력 토큰 수와 호출 수 |

각 쌍에 같은 정답 조건과 서로 다른 두 arm이 있어야 한다. 요청 실패, 누락, 중복이 있으면 집계를 중단한다. 문항마다 사전에 정한 근거·사실·의도·보류 조건으로 통과 여부를 매긴다. 근거가 있는 문항의 미답변은 추가 질문이 필요한 경우까지 포함하므로 원인을 따로 확인한다. P95는 정렬 후 95% 지점을 올림한 순번이다. 중앙값 차이는 각 쌍의 변경 후 시간에서 변경 전 시간을 뺀 값들의 중앙값이다.

자동 라우팅의 실험은 추천이 달라진 문항과 기존 모드를 유지한 대조 문항을 분리한다. Shadow는 추천을 기록하고 기존 모드를 선택한다. Active는 일반·상세 추천을 적용한다. 두 전략 모두 보류 추천만으로 최종 답변을 차단하지 않는다.
