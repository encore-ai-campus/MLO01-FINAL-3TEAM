# 상담사용 지식 문서 API

로그인한 상담사 세션과 CSRF 토큰을 사용하는 Django 내부 API다. 고객 Agent에서는 기존 customer_policy와 Worker 전용 검색을 계속 사용한다. 외부 서비스용 인증 토큰을 새로 발급하지 않는다.

| POST 경로 | 입력 | 결과 |
|---|---|---|
| `/api/v1/rag/counselor/answer` | question, mode, continuation | answer, quotes, items, candidate_method 및 필요 시 parts, details, followup |
| `/api/v1/rag/counselor/retrieve` | question, top_k | 문서 후보 메타데이터와 candidate_method. 생성 모델은 호출하지 않는다. |
| `/api/policies/answer` | 기존 화면과 호환 | 위 answer와 같은 실행 경로 |

질문은 1~400자다. 검색 건수는 1~6이며 기본 6이다. mode는 auto가 기본이다. "자세히", "상세하게", "예외까지" 등 명시적 요청은 detailed, 나머지는 standard로 처리한다. 호출자가 둘 중 하나를 직접 지정해도 된다. 추가 질문의 continuation에는 직전 응답의 followup.token을 사용한다. 다른 사용자나 세션에서 재사용할 수 없다.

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
