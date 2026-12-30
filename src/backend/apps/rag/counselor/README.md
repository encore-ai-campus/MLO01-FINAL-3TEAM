# 상담사용 지식 문서 API

로그인한 상담사 세션과 CSRF 토큰을 사용하는 Django 내부 API다. 고객 Agent에서는 기존 customer_policy와 Worker 전용 검색을 계속 사용한다. 외부 서비스용 인증 토큰을 새로 발급하지 않는다.

| POST 경로 | 입력 | 결과 |
|---|---|---|
| `/api/v1/rag/counselor/answer` | question, mode, continuation | answer, quotes, items, candidate_method 및 필요 시 parts, details, followup |
| `/api/v1/rag/counselor/retrieve` | question, top_k | 문서 후보 메타데이터와 candidate_method. 생성 모델은 호출하지 않는다. |
| `/api/policies/answer` | 기존 화면과 호환 | 위 answer와 같은 실행 경로 |

질문은 1~400자다. 검색 건수는 1~6이며 기본 6이다. mode는 auto가 기본이다. 직접 지정한 standard와 detailed는 자동 선택을 거치지 않는다. 추가 질문의 continuation에는 직전 응답의 followup.token을 사용한다. 다른 사용자나 세션에서 재사용할 수 없다.

```python
from apps.rag.counselor.service import CounselorRAG

rag = CounselorRAG(session_token(request))
hits = rag.retrieve("배송비 기준", top_k=3)
result = rag.answer("반품 절차와 예외를 설명해 주세요.", mode="detailed")
```

브라우저 호출 예시는 같은 출처의 로그인 화면에 적용한다.

```js
const response = await fetch("/api/v1/rag/counselor/answer", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    "X-CSRFToken": document.querySelector("[name=csrfmiddlewaretoken]").value
  },
  body: JSON.stringify({question: "배송비 기준은 무엇인가요?", mode: "standard"})
})
if (!response.ok) throw new Error(String(response.status))
const result = await response.json()
```

스트리밍이 필요하면 answer 요청의 Accept를 application/x-ndjson으로 지정한다. 각 줄은 단계 안내 또는 result, error를 담은 JSON이다. 토큰 단위 스트리밍은 제공하지 않는다. Python에서는 rag.stream을 사용한다.

회사와 권한은 서버에서 세션으로 결정한다. 응답 직전에 문서 효력과 사용자 권한을 재확인한다. 검색 캐시는 회사·임베딩 모델·리비전별로 구분하고 같은 스냅샷의 유효 청크, 행 버전, 제목을 비교한다. 문서 원문과 완성 답변은 캐시하지 않는다. 서비스의 답변 처리에는 기존 감사 이력 보관 정책이 그대로 적용된다.

상세 모드는 최대 세 주장을 생성할 수 있다. 각 주장에 근거를 연결해 한 번의 별도 검증 요청으로 확인한다. 일부 검증에 실패하면 부분 결론을 노출하지 않는다. 여러 주장이 검증되면 details의 quote_ids를 quotes의 id에 연결한다. 복합 질문은 parts별로 확인한다. 단일 주장일 때는 기존 answer와 quotes를 사용한다.


## 자동 답변 방식 운영

웹 프로세스 환경변수 `VOC_POLICY_ROUTING`으로 선택한다. 변경 시 웹 Pod를 순차 교체하고 두 Pod의 설정과 근거 추적 기록을 확인한다. 요청자가 전략을 지정할 수 없다.

| 설정 | 답변 동작 | 근거 추적 |
|---|---|---|
| `legacy` 또는 미지원 값 | 기존 자동 모드만 사용 | 선택 기록 없음 |
| `shadow` (기본값) | 기존 모드로 한 번만 생성하고 추천을 함께 기록 | 실제 적용, 추천, 사유, 처리 결과 |
| `active` | 질문 항목마다 검색 결과를 반영해 생성 모드 결정 | 실제 적용, 추천, 사유, 처리 결과 |

- 기존 자동 모드는 질문에 ‘자세히’, ‘상세히’, ‘상세하게’, ‘상세 안내’(붙여 쓰기 포함), ‘예외까지’가 있으면 상세를 선택한다. 명시적 요청은 계속 존중한다.
- v2는 이전 질문과 추가 조건을 합친 후 검색한 각 항목에 적용한다. 비교 대상이 명확하면 상세를 허용한다. 두 검색 방식을 비교할 수 없을 때는 기존 판단을 사용한다.
- 최상위 조항에서 예외를 발견하거나, 아래 순위 조건을 모두 만족하면 상세 후보로 둔다. 전형적인 날짜와 시각이 함께 나오거나 한 조항에 서로 다른 원화 금액이 세 개 이상인 사례는 일반 방식의 사례 필터를 유지한다. 이 보호 규칙은 검색에 따른 자동 확대에만 적용한다.
- 순위 조건은 벡터 1·2위 코사인 차이가 0 이상 0.03 미만이고, 벡터와 BM25의 1위가 다르며, 각각 상위 세 조항에 공통으로 등장한 최종 후보가 두 개 이상이고 첫 최종 후보도 이 교집합에 포함되는 경우다. 0.03은 실험값이다. 유사도와 RRF는 정답 확률을 나타내지 않는다.
- 조항이 없거나 원문 검토가 필요하면 보류를 권고한다. 실제 추가 질문 및 보류는 기존 생성기의 조건 확인과 인용 검증, 권한 재검증에 맡긴다. 최종 결과는 추천과 구분한다. 일반 모드에서도 조건 누락을 이유로 질문을 되물을 수 있다.
- 근거 추적 권한과 보관 정책은 동일하다. 백엔드가 허용한 검색 청크에만 원점수를 연결한다. RRF는 제목 우선순위 보정 전 점수다. 측정 불가한 점수는 비워 둔다. 추적이 제한된 사용자의 답변에 판단 정보가 노출되지 않는다.
- 문제가 발생하면 설정을 `legacy`로 되돌린다. 이전 방식으로 전환해도 검색 단계 점수 기록과 기존 이력은 남는다. 고객 Agent와 유사 티켓에는 이 라우터를 적용하지 않는다.

### 상담사 답변의 근거 묶기

`VOC_POLICY_COMPACT_EVIDENCE=1`을 웹 프로세스에 설정하면 일반 모드에서 연속된 동일 조항의 문서명과 제목을 한 번만 전달한다. 후보가 하나인 경우, 날짜와 시각이 붙은 사례가 있는 경우, 구조화된 표와 서술형 조항이 섞인 경우에는 기존 입력을 유지한다. 같은 제목이라도 다른 조항이면 묶지 않는다. 각 원문의 번호, 순서, 적용 조건과 예외는 그대로 유지한다. 별도 지침 `compact.md`를 사용한 초안은 기존의 개별 인용 검증과 권한 재확인을 거친다. 모델 입력을 묶기 전의 원문을 추적에 남긴다.

기본값은 `0`이다. `VOC_POLICY_ROUTING`과 독립적이므로 검색 후 모드 선택은 기존 설정을 따른다. 상담사 상세 답변, 두 대상을 대조하는 질문의 개별 비교 구간, 고객용 생성기, 조건 확인 질문, 인용 검증의 원문 형식은 변경하지 않는다. 복귀할 때에는 이 값을 `0`으로 바꾸고 웹 프로세스를 다시 시작한다. 별도 DB 작업이나 재임베딩은 필요 없다.
