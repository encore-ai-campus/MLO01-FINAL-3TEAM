# KURE-v2 임베딩 계약 v1

이 문서는 모델 담당자와 맞출 HTTP 규격이다. 모델 서버는 질문과 문서를 토큰 행렬로 인코딩한다. 웹과 워커가 PostgreSQL에 원본 벡터를 보관하고 Qdrant에서 검색한다. 모델 담당자는 API의 전체 주소, 고정 리비전, 인증 방식, 모드별 최대 토큰 수와 배치 성능을 전달한다. 토크나이저, 마스킹, 정규화 또는 가중치가 바뀌면 리비전을 바꾼다.

## 요청과 응답

클라이언트는 `VOC_KURE_ENDPOINT`에 JSON으로 POST한다. 예시는 문서 한 건이다. 질문은 같은 경로의 `mode: "query"`를 사용한다. `id`는 배치 안에서 유일한 문자열이다. 문서 배치는 1~4건, 검색 요청은 1건이다.

```json
{
  "model": "nlpai-lab/KURE-v2",
  "revision": "team-revision-1",
  "mode": "document",
  "items": [{"id": "0", "text": "제2조 환불 신청\n미사용 이용권은 결제 후 7일 이내에 신청할 수 있다."}]
}
```

HTTP 200 응답의 자료형은 아래와 같다. 실제 JSON에서 `vectors`에는 토큰 순서대로 실수 128개짜리 배열을 넣는다. `token_count`는 바로 그 행의 수다.

```text
{
  model: string,
  revision: string,
  items: [{id: string, token_count: integer, vectors: number[token_count][128]}]
}
```

- 요청한 모델·리비전과 모든 ID를 그대로 반환한다. 응답 순서는 자유다. 유효 토큰마다 L2 정규화한 유한 벡터를 반환한다. 모드별 전처리와 모델의 검색 토큰 마스크는 서빙 측에서 적용하고 배치 패딩은 제외한다. 문장 평균이나 1차원 벡터는 계약 오류로 처리한다.
- 클라이언트는 행 수(1~8,192), 차원, 노름과 배치 정합성을 검사한다. 8,192는 응답 방어 한도다. 실제 입력 한도와 장문 처리 방식은 배포할 토크나이저 기준으로 확인한다. 문서 워커는 본문을 최대 1,100자씩 자르고 앞에 제목 최대 250자를 붙인다. 길이 초과로 문서 일부가 사라지는 경우가 없도록 모델 담당자와 대표 한글·표 입력으로 확인한다.
- 잘못된 요청은 4xx, 일시 과부하나 추론 장애는 429 또는 5xx로 응답한다. 웹은 질문 인코딩을 최대 6초 기다린다. 워커의 문서 인코딩 제한은 요청당 30초다. 실패한 문서는 DB에 남아 5초부터 최대 10분의 간격으로 재시도한다. 선택한 주소로만 호출하며 인증을 쓰면 `Authorization: Bearer …`를 보낸다.

## 데이터와 검색

1. Silver에서 티켓이 만들어지는 트랜잭션이 임베딩 작업을 예약한다. 분류 워커와 임베딩 워커는 각각 자기 작업을 소비한다. 티켓은 제목과 첫 고객 문의를 사용한다. 규정은 기존 파서가 저장한 조항 제목과 본문을 사용하며 같은 조항 안의 긴 표 행도 원문 위치를 유지한다.
2. 기존 `voc` 스키마의 `embedding_item`은 티켓 또는 조항 하나, 입력 세대·해시·리비전과 재시도 상태를 기록한다. `embedding_chunk`에는 구간 순서 및 원문의 줄·문자 위치가 들어간다. `embedding_token`에는 토큰 순번과 원본 `vector(128)`을 보관한다. `embedding_index_outbox`는 청크 단위의 색인 반영과 삭제를 보장한다. 새 설치와 기존 데이터 모두 같은 큐를 사용한다.
3. Qdrant는 청크 하나를 다중 벡터 한 점으로 색인한다. 질문의 각 토큰에 대해 청크 내 가장 큰 내적을 구한 뒤 합산한다(MaxSim). 정규화된 벡터의 내적은 코사인 유사도와 같다. 회사·리비전·자료 종류를 제한하고 티켓 또는 규정 조항별로 결과를 묶는다. 상담사 질문 벡터는 해당 검색 요청 동안 사용한다.
4. 유사 티켓은 자기 자신을 제외하고 같은 회사의 열람 가능한 티켓을 최대 5개 표시한다. 규정 검색은 게시돼 있고 오늘 시행 중인 버전만 대상으로 삼는다. 웹에서 권한과 원문을 재확인한 상위 3개 조항으로 Qwen이 답변하며, 문장마다 인용한 원문·위치·버전을 확인할 수 있다. 모델 미설정·일시 장애 또는 사용 가능한 색인 결과가 없는 경우 기존 키워드 검색을 사용한다.

## 활성화와 복구

Mac 배포 프로필의 `web.json` 옆 `kure.env`에 아래 값을 지정한다. 서비스명과 리비전은 예시이며 웹과 워커에서 접근 가능한 실제 주소로 교체한다. 사내 인증을 사용하면 같은 파일에 `VOC_KURE_API_TOKEN`을 두거나 Compose secret `kure_api_token`을 두 서비스에 연결한다. 로컬 환경 파일과 토큰은 Git에 올리지 않는다.

```dotenv
VOC_KURE_ENDPOINT=http://model.internal/v1/embeddings
VOC_KURE_REVISION=team-revision-1
```

배포기가 웹과 임베딩 워커에 `VOC_KURE_INDEX_URL`을 주입한다. Qdrant는 내부 Compose 네트워크와 영속 볼륨을 사용한다. 모델 설정을 비워서 배포하면 기존 문서와 티켓은 대기 상태가 된다. 모델 연결 후 워커가 자동으로 밀린 자료를 처리한다.

```sql
SELECT state, model_revision, count(*) FROM voc.embedding_item GROUP BY 1, 2;
SELECT count(*) AS retrying FROM voc.embedding_item WHERE state = 'pending' AND attempts > 0;
SELECT model_revision, count(*) AS chunks FROM voc.embedding_chunk GROUP BY 1;
SELECT operation, count(*) FROM voc.embedding_index_outbox GROUP BY 1;
```

새 모델 리비전으로 옮길 때는 `VOC_KURE_QUERY_REVISION`을 이전 버전으로 유지하고 `VOC_KURE_REVISION`에 새 값을 지정한다. 이 기간에는 서빙 API가 두 리비전을 모두 제공해야 한다. 새 리비전 적재와 색인 반영을 확인하고 예시 질문을 평가한 후 질문 리비전도 전환한다. 원문이 바뀌면 예전 원문에서 얻은 벡터는 검색 대상에서 즉시 빠진다.

색인 컬렉션을 잃으면 워커가 PostgreSQL에서 다시 채운다. 수동으로 전체 반영을 요청할 때는 웹 프로필 경로에서 아래 명령을 실행한다. 저장된 벡터를 그대로 읽으므로 모델 추론이 필요하지 않다.

```sh
docker compose -f web.json run --rm --no-deps embedding-worker python manage.py run_embedding_worker --rebuild-index --index-only --once
```
