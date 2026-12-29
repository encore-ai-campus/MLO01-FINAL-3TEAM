# Qwen3 임베딩과 상담사 검색

모델 서버는 Qwen/Qwen3-Embedding-0.6B의 고정 학습 리비전으로 입력 한 건당 L2 정규화된 1,024차원 벡터 하나를 반환한다. 원본 벡터는 PostgreSQL에 보관한다. Qdrant는 다시 만들 수 있는 코사인 검색 색인이다. 규정 답변은 검색된 원문을 기존 Ollama의 Qwen에 전달해 생성한다.

## 원문과 처리 순서

- Silver v4 고객 문의가 업무 티켓으로 투영되면 분류용 작업과 임베딩 작업이 각각 예약된다. 임베딩 워커는 `public.visible_ticket.title`과 그 티켓의 `public.ticket_message.body`를 읽는다. 메시지는 `sender_type='customer' AND message_type='inquiry'`인 같은 티켓의 모든 행을 `created_at, ticket_message_id` 순으로 줄바꿈을 넣어 합친다. 상담사 답변과 메모는 제외한다. Silver의 `title`과 `body_text`에서 업무 제목과 문의가 만들어지며 Discord 루트 폼은 `form_title`을 사용한다. CSV로 만든 업무 티켓도 같은 규칙을 따른다.
- 규정 업로드에서는 기존 파서가 `knowledge.section.heading_path`, `body_text`, 줄별 `source_positions`를 만든다. 원본 파일과 버전은 `knowledge.document_version`에 보존된다.
- PostgreSQL 트리거가 같은 트랜잭션에서 `voc.embedding_item`을 pending으로 만든다. 티켓 워커와 규정 워커는 같은 Python 명령 `run_embedding_worker`를 각각 `--document-type ticket`과 `--document-type policy`로 실행한다. 각 워커는 기존 `ticket_id` 또는 `section_id`로 대상을 골라 `FOR UPDATE SKIP LOCKED`로 3분간 선점한다. 긴 규정의 모델 응답을 기다리는 동안에도 티켓 워커는 새 티켓을 전송할 수 있다. 모델을 호출하기 전에 DB 트랜잭션을 닫는다. 원문이 다시 바뀌면 이전 임대의 결과는 폐기한다. 일시 장애는 5초부터 최대 10분까지 간격을 늘려 재시도한다.
- 워커가 원문을 **먼저** 분할하고 조각별로 문서 인코더를 호출한다. 체크포인트의 `tokenizer.json`에서 잘림과 배치 패딩을 해제한 상태로 제목·구분자·본문을 함께 센다. 정책 기본값은 512토큰 중 8개를 서빙 포맷에 남기고 최대 504토큰, 반복 제목은 최대 96토큰이다. 문단·표 행의 줄바꿈을 우선하고 아주 긴 한 줄은 여러 구간으로 나눈다. 구간은 새 본문 부분을 순서대로 읽으며 시작·끝 줄과 문자 오프셋을 보존한다.
- `voc.embedding_chunk`에 구간 UUID, 원문 범위, 모델명·리비전, `embedding vector(1024)`를 함께 저장한다. `voc.embedding_index_outbox`가 Qdrant upsert/delete를 전달한다. 색인에는 회사·자료 종류·모델·리비전·출처 ID와 규정 버전이 들어간다.
- Qdrant 티켓 검색을 설정하면 웹이 제목과 고객 문의들을 같은 순서로 묶고 긴 입력은 앞뒤와 중간의 최대 두 질의로 나눈다. 후보 청크의 코사인 점수는 PostgreSQL 원본 벡터로 계산한다. 같은 회사·도메인에서 현재 티켓보다 먼저 접수된 티켓을 최대 5건 반환한다. 필터에서 제외되는 후보가 검색 목록을 채우면 해당 범위의 저장된 청크에서 나머지 후보를 확인한다.
- 청크 검색이 꺼져 있거나 결과가 없으면 기존 `public.ticket.embedding` 검색을 사용한다. 이 벡터는 모델 서버가 티켓 단위로 적재하고, 청크 벡터는 별도 설정한 워커가 적재한다. 유사 티켓 API는 두 경로 모두 `ready`와 점수·전송된 답변을 반환한다. 벡터 준비 중에는 API가 `preparing`을 반환하고 상세 화면은 키워드 미리보기를 제공한다.
- 규정은 게시·시행 중인 버전에서 벡터와 BM25 후보를 각각 최대 12개까지 뽑고 순위를 결합해 최대 6개 조항을 근거로 가져온다. 색인 미완료·인코더 시간 초과·규정용 주소 미설정 시 기존 규정 키워드 검색이 동작한다.

## 유사 티켓의 검색 범위

웹은 로그인한 회사에서 열람 가능한 기준 티켓을 읽어 도메인과 접수 순서를 정한다. Qdrant는 같은 회사·도메인·모델·리비전에서 기준 티켓을 제외하고, 접수 시각이 더 이르거나 같은 시각에 번호가 더 작은 티켓을 질의당 최대 12건 찾는다. PostgreSQL에서 권한, 접수 순서, 연결 상태와 벡터 세대를 다시 검사하고 코사인 유사도로 최대 5건을 반환한다. 두 질의 사이에 기준 티켓의 범위나 원문이 바뀌면 후보를 사용하지 않는다.

- 티켓 포인트에 `ticket_domain`(도메인 UUID, keyword), `created_us`(유닉스 시각의 마이크로초, integer), `ticket_no`(8자리 번호의 정수값, integer)를 추가한다. 워커가 컬렉션의 누락된 필드 인덱스를 생성한다. 규정 포인트에는 이 세 값을 넣지 않는다.
- 티켓 워커는 기동 시와 이후 약 60초마다 청크 ID 순으로 최대 256개씩 PostgreSQL과 Qdrant의 세 값을 비교한다. 누락되거나 다른 포인트만 기존 색인 큐에 넣고 저장된 벡터를 같은 ID로 재전송한다. 재추론이나 PostgreSQL 마이그레이션은 필요 없다. 기존 삭제 작업과 재시도 대기 시간은 유지한다.
- 순차 배포 중 세 값이 모두 없는 이전 포인트는 후보로 허용하고 PostgreSQL에서 다시 제한한다. 배포 후 기존 청크와 Qdrant의 ID·세 값이 일치하는지, 색인 큐에 실패나 대기가 남았는지 확인한다. 롤백 시 구버전 웹은 추가된 필드를 무시한다.

## 티켓 대표 벡터와 검색 청크

| 경로 | 실제 입력 | 저장 목적 |
| --- | --- | --- |
| `voc.ticket_analysis_outbox` | `voc.ticket_embedding_text`의 제목과 고객 문의들. 전처리 이력과 후속 문의를 반영하고 16,000자 및 모델 길이 제한을 적용한다. | `public.ticket.embedding`으로 티켓 단위 대체 검색 |
| `voc.embedding_item` | 제목과 같은 티켓의 고객 문의 전체. 길이 예산 안에서는 한 건 그대로, 넘는 경우에만 분할한다. | `voc.embedding_chunk`로 거리 재계산과 색인 복구 |
| `voc.embedding_index_outbox` | PostgreSQL에 저장된 청크 벡터 | Qdrant에 복사. 모델 호출 없음 |

두 입력의 UTF-8 바이트가 같고 회사·티켓·모델 리비전까지 같은 경우에만 같은 게이트웨이 프로세스에서 진행 중인 계산과 완료 결과를 공유한다. 대표 벡터와 검색 청크는 각자 기존 저장 조건을 확인한 후 기록한다. 규정과 온라인 질문은 공유하지 않는다. 재시작, 만료, 다른 복제본에서는 다시 계산할 수 있다.

- 청크 워커는 티켓 문서 요청에만 `ticket_scope: [company_uuid, ticket_uuid]`를 보낸다. 게이트웨이는 이 식별자를 Intel에 보내지 않는다. 식별자가 없으면 결과를 재사용하지 않는다. 성공 결과는 최대 256개, 120초 동안 재사용하며 키에는 본문 대신 SHA-256을 쓴다.
- 티켓 문서는 첫 도착 후 최대 8ms 동안 모아서 4건까지 전송한다. Intel에서 한 번의 모델 호출로 처리하고 요청 ID 순서로 돌려준다. 오류와 불완전한 응답은 저장하지 않는다.
- 청크 워커가 읽기 전에 `LISTEN voc_embedding_work`를 등록한다. 작업 또는 색인 이벤트를 커밋할 때 빈 알림을 전송한다. 알림이 유실되어도 2초마다 DB 대기열을 확인한다. 티켓 대표 벡터는 기존 `voc_ticket_embedding_pending`을 유지한다.
- `ticket_store`, `chunk_store`, `ticket_batch`, `embedding.engine`, `index` 로그에서 DB 대기, 입력 준비, 게이트웨이 왕복, 모델 대기·추론, pgvector 저장, Qdrant 전송 시간을 확인한다. 왕복 시간에는 모델 처리 시간이 포함된다. 각 구간의 백분위수를 더해 전체 지연으로 해석하지 않는다. `/metrics`에서 요청·벡터 수, 재사용 횟수, 백엔드 가용성과 처리 시간 분포를 확인한다.

## 모델 서버와의 계약

프로젝트의 `ticket-embeddings` 서비스는 `/v1/documents`로 적재 요청을, `/query`와 `/v1/query/policy`로 티켓·규정 질의를 받는다. 질문은 요청당 1건이다. 적재 요청에는 최상위 `document_type`이 필수다. 티켓이면 `ticket`, 사내 규정이면 `policy`를 보내며 한 배치에는 같은 종류의 청크 1~4개가 들어간다. 같은 배치의 각 ID는 한 번씩 응답해야 한다. 순서는 자유다.

```json
{
  "model": "Qwen/Qwen3-Embedding-0.6B",
  "revision": "example-revision",
  "mode": "document",
  "document_type": "policy",
  "items": [{"id": "0", "text": "제2조 환불\n미사용 이용권은 결제 후 7일 이내에 환불을 신청할 수 있다."}]
}
```

응답은 `{model, revision, items: [{id, vector}]}` 형식의 JSON이며 `vector`에는 유한 수치 1,024개가 들어간다. 공통 질의 요청은 `model`, `revision`, `mode="query"`, `items` 네 필드를 보낸다. 티켓용 `/query`는 기존 형식인 `{"model":"<전체 워커 리비전>","text":"질문"}`도 받고 숫자 배열을 직접 반환한다. 요청한 리비전이 활성 리비전과 다르면 청크 검색을 건너뛰고 위의 티켓 단위 검색을 시도한다.

모델 서버가 대기 요청을 처리하는 순서는 실시간 질의(규정 질문과 유사 티켓 조회), 티켓 적재, 규정 적재 순이다. `document_type`은 스케줄링에 사용하며 임베딩할 텍스트는 각 항목의 `text`다. 모델은 티켓 배치 한 묶음 또는 규정 한 건의 추론이 끝날 때마다 우선순위를 다시 확인한다. 규정 청크 네 개를 함께 보내도 첫 번째를 처리하는 동안 질문이 들어오면 두 번째 청크보다 질문을 먼저 처리한다. 운영 체크포인트로 혼합 부하에서 질의 대기시간과 적재 처리량을 확인한다.

티켓 질문에는 유사 이슈를 찾는 지시문, 규정 질문에는 질문의 근거 조항을 찾는 지시문을 각 서빙 경로에서 적용한다. 문서는 원문을 그대로 인코딩한다. 질의용 지시문은 URL로 구분한다. 규정 전용 주소를 구성하기 전에는 규정 검색이 키워드를 사용한다. 온라인 질의에는 지시문·서빙 포맷용 64토큰을 확보한다. 448토큰을 넘는 티켓 질의는 앞부분과 마지막 고객 요청을 함께 사용하고, 조건이 긴 규정 질문은 원문 전체로 키워드 검색한다. 실제 두 지시문의 토큰 예산은 담당자가 제공한 체크포인트로 확인한다.

## 설정과 최초 검증

1. Intel 서버에서 `src/infra/registry/build-classifier.sh`의 `embedding` 대상이 빌드한 `src/ml/embedding-inference` 이미지에 읽기 전용 체크포인트를 연결한다. `TICKET_EMBEDDING_MODEL_DIR`와 `EXPECTED_REVISION`을 지정하고 `python server.py`으로 서비스한다. DB 연결 없이 실행한다. 내부망에서만 접근하도록 제한하고 `/healthz`가 준비 상태, 정확한 리비전, 1,024차원을 반환하는지 확인한다.
2. 운영 릴리스 도구가 외부에서 이미지 해시, 기동 명령, 이전 로컬 모델 대체 설정을 고정한다면 먼저 새 이미지와 Intel 전용 동작을 검증하고 승인된 배포 설정을 갱신한다. 해당 검증이 끝나기 전에는 전환하지 않는다.
3. 기존 스키마 순서대로 `src/collector/embedding_schema.sql`을 적용한다. 알림 함수 `voc.wake_embedding_worker()`와 트리거 `wake_embedding_item`, `wake_embedding_index`가 추가된다. 기존 데이터와 컬럼을 보존한다.
4. 게이트웨이는 기본 명령 `python worker.py`로 실행한다. 게이트웨이, 웹, 문서 워커의 모델 리비전을 일치시킨다. Intel URL이나 리비전이 비었거나 서버가 준비되지 않으면 준비 상태는 503이며 작업을 보존한다. Mac에서 추론하거나 RunPod로 재전송하지 않는다.

아래는 배포 설정 `web.json` 옆 `embedding.env` 예시다. 리비전은 실제 체크포인트의 전체 식별자로 교체한다. 일반 Compose에서는 같은 두 게이트웨이 변수를 실행 환경에 지정한다. `embedding-tokenizer/tokenizer.json`에는 문서 서빙 체크포인트에서 내보낸 파일을 둔다. 배포 프로필은 그 디렉터리를 웹·워커의 `/config/embedding`에 읽기 전용으로 연결한다. 토크나이저가 준비될 때까지 문서 작업은 대기한다.

```dotenv
REMOTE_EMBEDDING_BASE_URL=http://intel-encoder:8080
VOC_EMBEDDING_REVISION=qwen3:<checkpoint-digest>
VOC_EMBEDDING_DOCUMENT_URL=http://ticket-embeddings:8080/v1/documents
VOC_EMBEDDING_TICKET_QUERY_URL=http://ticket-embeddings:8080/query
VOC_EMBEDDING_TICKET_QUERY_FORMAT=legacy
VOC_EMBEDDING_POLICY_QUERY_URL=http://ticket-embeddings:8080/v1/query/policy
VOC_EMBEDDING_DOCUMENT_BATCH=1
```

- 티켓 전용 기존 서버를 쓰면 `legacy`를 설정한다. 공통 형식의 온라인 서버를 쓰면 `common`을 설정한다. 티켓 질의 주소를 생략하면 common 모드에서만 문서 주소를 공유한다. 규정 질의에는 규정 지시문이 설정된 독립 주소를 지정한다.
- `VOC_EMBEDDING_API_TOKEN` 또는 Compose secret `embedding_api_token`으로 Bearer 인증을 설정할 수 있다. Compose 서비스 이름을 쓰려면 호출할 웹·워커와 모델 서버 간 DNS·네트워크 연결이 필요하다.
- 실시간 질의는 6초, 문서 배치는 30초까지 기다린다. 초기 적재 배치는 1이다. 긴 규정 적재 중 티켓과 질문을 함께 넣어 다음 추론 순서, 질문의 왕복 시간, 규정 적재 재개를 모델 서버에서 확인한다. 설정 파일 갱신 후 `docker compose -f web.json up -d --no-deps --force-recreate ticket-embeddings web embedding-worker embedding-policy-worker`로 적용한다.
- 리비전 교체 중 이전 모델로 검색하려면 `VOC_EMBEDDING_QUERY_REVISION`과 필요시 `VOC_EMBEDDING_QUERY_TOKENIZER_FILE`에 검색용 리비전·파일 경로를 지정한다. 두 리비전을 동시에 서빙하는 경로가 필요하다. 학습 가중치·토크나이저·전처리가 달라지면 고정 리비전을 갱신하고 원문에서 다시 인코딩한다.
- 첫 검증은 유사 티켓의 정답 포함률(상위 5건), 규정 질문의 정답 조항 포함률(상위 3개)과 인용 원문을 각각 확인한다. 긴 표 끝의 예외, 근거 없는 질문, 타사 티켓·미게시/만료 규정 제외를 함께 점검한다. 초기 적재를 켠 상태에서 질문 p95와 키워드 전환 빈도를 측정한다.

```sql
SELECT state, model_revision, count(*) FROM voc.embedding_item GROUP BY 1, 2;
SELECT model_name, model_revision, count(*) FROM voc.embedding_chunk GROUP BY 1, 2;
SELECT operation, count(*) FROM voc.embedding_index_outbox GROUP BY 1;
```

컬렉션이 사라지면 워커가 PostgreSQL 원본으로 다시 채운다. 수동 재구축도 모델 추론을 호출하지 않는다.

```sh
docker compose -f web.json run --rm --no-deps embedding-worker python manage.py run_embedding_worker --rebuild-index --index-only --once
```

## Intel CPU 비교 실험

Intel CPU 2스레드, 동일한 Qwen3-Embedding-0.6B 체크포인트(`qwen3:e7beca799b7d…`)로 준비 호출 후 수행했다. 저장소 루트에서 Intel 추론 환경과 같은 의존성을 설치한 뒤 실행한다.

```sh
PYTHONPATH=src/workers/embedding python tools/benchmark_ticket_embeddings.py /checkpoint --rounds 4
```

합성 질문 16개에 정답 티켓을 2개씩 배정했다. 32개 티켓을 매회 새 식별자로 4회 반복했다. 4건씩 동시에 두 경로를 호출하며 그중 1건은 대표 입력에 후속 문의가 포함된다. 백분위수는 두 경로가 모두 완료될 때까지 걸린 시간으로, 각 조건 32묶음 기준이다.

| 조건 | 모델 호출 | 벡터 계산 | P50 | P95 | P99 | 티켓/초 | Recall@5 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 건별 추론 | 256 | 256 | 12.22초 | 13.26초 | 13.39초 | 0.325 | 93.75% |
| 동일 입력 재사용 및 배치 | 64 | 160 | 5.40초 | 5.95초 | 6.04초 | 0.743 | 93.75% |

동일 문서의 전후 최소 코사인 유사도는 0.99999988이었다. Recall@5는 첫 회의 32개 문서를 대상으로 질의별 정답 2개 중 상위 5개에 포함된 비율을 평균했다. 표본이 작아 특히 P99는 참고값이다. 고정한 토크나이저에서 정규식 관련 경고가 발생했으며 두 조건 모두 같은 설정을 유지했다. 네트워크·DB·Qdrant와 권한 필터를 제외한 프로세스 내 비교다. 배포 검증에서는 개별 티켓의 접수부터 검색 가능 시점까지 별도로 측정한다.

## 추가 문의와 벡터의 수명

1. 메시지를 전송해 같은 티켓의 고객 문의 행이 추가·수정·삭제되면 기존 DB 트리거가 티켓당 하나인 `voc.embedding_item`의 세대를 증가시킨다. 기존 업무 내역은 `ticket_message`에 남고 입력 중인 문장은 처리하지 않는다. 새 티켓으로 분리된 문의는 각 티켓을 독립적으로 처리한다.
2. 워커가 선점하기 전에 여러 번 변경되면 최신 상태를 한 번 읽는다. 처리 도중 변경되면 이전 선점 결과는 저장하지 않는다. 고객 문의가 여러 개인 기존 티켓은 워커의 주기적 버전 검사에서 재처리 대상으로 등록된다. 단일 문의를 일괄 재추론하지 않는다.
3. 제목과 전체 고객 문의를 길이 예산에 맞춰 자른다. 짧은 티켓에 한 줄을 덧붙이면 한 청크를 교체한다. 긴 티켓은 같은 모델·리비전에서 회사, 입력 텍스트, 순번과 원문 범위가 모두 같은 기존 청크를 재사용한다. 이전 형식은 처음 한 번 새로 계산한다. 앞부분을 수정해 경계가 바뀌면 여러 청크를 다시 계산할 수 있다.
4. DB 트랜잭션 안에서 변경·제거된 청크를 삭제하고 새 청크를 삽입한다. 색인 큐에서 Qdrant의 기존 ID를 삭제하고 새 ID를 반영한다. 발화별 벡터 이력을 누적하지 않는다. 모델 전환 중에는 같은 원문에 여러 모델 리비전이 공존할 수 있다. 색인 전파 중에도 조회 시 DB의 최신 세대와 권한을 확인한다.

## 문서 검색의 BM25 캐시

질문마다 회사·버전·시행 기간과 현재 조회 권한으로 대상 청크를 다시 고른다. 고객 검색은 게시되어 시행 중인 공통 문서로 제한한다. 이 범위에서 역문서 빈도와 평균 길이를 다시 계산한다. 한 회사의 허용 목록이나 최종 검색 결과를 다른 요청에서 재사용하지 않는다.

프로세스별 캐시는 회사·청크 ID와 문서 제목, 조항 경로, 본문을 합친 내용의 해시를 키로 삼는다. 값은 단어 빈도와 길이로 제한한다. 텍스트가 바뀌면 새로운 키를 사용한다. 예산은 프로세스당 약 32 MiB이며 파이썬 객체의 예상 크기 기준이다. 실제 프로세스 메모리 제한과 다르다. 오래 쓰지 않은 항목을 먼저 제거하고 프로세스 재시작 시 비워진다. 질문이나 검색 결과를 캐시에 저장하지 않는다.

## 검색 후보 비교 실험

`tools/benchmark_search_candidates.py`는 전용 격리 네트워크의 PostgreSQL과 Qdrant만 사용한다. PostgreSQL에 임시 테이블과 HNSW 인덱스를 만들고 롤백하며 Qdrant에 무작위 이름의 컬렉션을 만들고 검증 후 삭제한다. 테스트 데이터는 1,024차원 합성 벡터 4,096건과 질의 64건이다. 같은 주제 여부와 전수 검색의 상위 5개 집합 일치 여부를 별도 집계한다. 전체 질의 중 16건은 대응 주제가 없다.

저장소 루트에서 기존 리소스와 이름이 겹치지 않는 환경에 아래와 같이 실행한다. 웹 이미지에는 NumPy와 psycopg2가 필요하다.

```sh
docker build -t vip-search-test -f src/backend/Dockerfile src
docker network create --internal vip386-isolated
docker run -d --rm --name pg386 --network vip386-isolated -e POSTGRES_PASSWORD=fixture pgvector/pgvector:pg16
docker run -d --rm --name q386 --network vip386-isolated -e QDRANT__TELEMETRY_DISABLED=true qdrant/qdrant:v1.16.3
docker exec pg386 pg_isready -U postgres
# 두 서비스가 준비되면 실행
docker run -i --rm --network vip386-isolated --entrypoint python vip-search-test - < tools/benchmark_search_candidates.py
docker stop pg386 q386
docker network rm vip386-isolated
```

`early`는 Qdrant에서 접수 순서 범위를 먼저 제한한다. `late`는 후보를 가져온 후 PostgreSQL에서 범위를 제한한다. 양쪽 모두 DB에서 최종 조건을 적용한다. 이는 티켓당 한 포인트, 단일 회사·도메인으로 단순화한 실험이다. HNSW 경로는 PostgreSQL 실행 계획을 확인하고, Qdrant는 기본 검색 설정을 사용한다. 네트워크 왕복 수와 필터 적용 방식이 달라 절대 시간으로 운영 엔진을 선정하지 않는다. 운영 후보 수와 유사도 하한은 실제 정답표로 재검증한다.

### 지식 문서 배치와 동시 질의 점검

같은 게이트웨이 프로세스에 지식 문서 질의나 문서 적재가 진행 중이면 새 질의는 최대 800ms 기다린다. 대기 중이거나 실행 중인 질의가 있으면 다음 문서 요청은 최대 300ms 기다린다. 시간이 지나면 기존 경로로 진행하므로 GPU 동시 요청이 여전히 발생할 수 있다. 티켓 적재와 유사 티켓 조회는 이 대기를 거치지 않는다.

규정 질의의 추론 API 응답 제한은 5초, 웹의 임베딩 요청 제한은 6초로 유지한다. 질의 간 텍스트와 벡터를 공유하지 않고 개별 요청의 추적 ID를 유지한다.

1. 새 게이트웨이가 모든 복제본에서 실행되는지 확인한 뒤 정책 워커의 기존 배치 설정을 기록한다. 웹과 티켓 워커의 설정은 유지한다.
2. 동일한 검증용 문서로 정책 워커의 `VOC_EMBEDDING_DOCUMENT_BATCH`를 1, 2, 4 순서로 시험한다. 이 값은 한 조항 안에서 묶는 청크의 상한이다. 3개 청크인 조항에서 설정 4는 3개를 한 번에 보낸다. 여러 회사나 조항의 입력을 합치지 않는다.
3. 적재와 동시에 별도 정책 질의를 실행해 질의 P95, HTTP 오류, CPU 전환, 큐 대기, DB·색인 완료와 벡터 일치를 비교한다. GPU 가동 시간과 CPU 전용 시간을 나누어 측정한다. 질의 지연이나 오류가 늘면 기존 설정으로 복구한다. 벡터 모델·차원·청크 경계는 바뀌지 않으므로 배치 설정을 원복할 때 기존 자료를 재적재할 필요가 없다.

## 규정 질의 임베딩 추적

실제 질의 요청마다 웹이 무작위 UUID를 만들어 내부 `X-VIP-Trace-ID` 헤더로 전달한다. 요청 본문, 벡터, 고객 정보와 토큰은 기록하지 않는다. 같은 회사에서 동일 질의를 동시에 기다리는 경우 원 요청의 ID를 공유한다. 규정 문서 적재와 티켓 처리 경로는 집계에서 제외한다.

| 로그 | 확인할 값 |
|---|---|
| 웹 | `web_timing.embedding_traces`로 해당 요청에 연결된 ID를 찾는다. `event=policy_embedding`의 `source=gateway`가 실제 요청이고 `source=joined`는 기존 요청을 기다린 시간이다. 캐시 적중은 `policy.vector_cache_hit.calls`로 집계한다. |
| ticket-embeddings | `stage=policy_gateway`의 `wait_ms`는 문서 처리와 조율한 대기시간이고 `upstream_ms`는 추론 API 왕복 및 응답 검증 시간이다. |
| embedding-api | `stage=policy_engine`의 `engine_ms`는 추론 API 내부 처리 시간이다. 성공한 요청의 `backend=aws_gpu`와 `backend=intel`을 구분하며 오류에는 `backend=none`을 기록한다. |
| GPU 시도 | `stage=policy_gpu_reply`에서 연결과 TLS 협상 시간 `connect_ms`, 요청 송신부터 수신·디코딩까지의 `response_ms`, 그 안에 포함된 GPU 연산 시간 `infer_ms`를 비교한다. 늦게 도착한 GPU 응답이 있을 수 있으므로 최종 처리 장비는 반드시 `policy_engine`에서 판단한다. |
| CPU 전환 | `stage=policy_gpu_fallback`의 `reason`과 `gpu_wait_ms`로 스케줄 외 처리, 비활성, 설정, 동시 처리 한도, 전송 오류, HTTP 상태, 시간 초과, 잘못된 응답 등을 구별한다. `stage=policy_cpu`에서 `queue_ms`와 `inference_ms`를 비교한다. |

동일 ID의 중첩된 구간을 합산하지 않는다. 예를 들어 `upstream_ms - engine_ms`에는 네트워크 외에 직렬화, 검증 및 HTTP 처리도 포함된다. 측정 구간의 CPU 전환율은 GPU 가동 중에 실제로 전송되고 성공한 고유 ID 중 Intel에서 완료한 비율로 계산한다. 스케줄 외 처리와 비활성, 실패 및 추적이 끊긴 건수는 따로 보고한다. 배포 직후 웹·게이트웨이·추론 API의 버전이 섞여 있는 동안에는 연결된 ID 수를 먼저 확인한다.
