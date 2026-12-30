# Discord·Gmail 상시 VOC 수집

Discord의 지정 채널에 사람이 작성한 일반 메시지와 답글을 수집한다. Gmail은 지정한 계정에서 사용자 라벨 이름이 정확히 **VOC**인 메일을 수집한다. 두 수집기 모두 테스트 표식 없이 작동한다. 실행 환경은 Docker Compose이며 호스트에는 Docker와 브라우저가 필요하다.

## 처음 실행

저장소 루트에서 다음 명령을 실행한다. 초기화는 .env에 채널 ID를 기록하고 Git에서 제외된 .local/collector에 DB 암호와 봇 토큰을 저장한다. 이미 설정한 값은 재사용한다. Discord 봇의 Message Content Intent와 해당 채널의 보기 권한을 켠다. 중단 시간의 누락분도 조회하려면 메시지 기록 보기 권한을 부여한다.

~~~bash
docker run --rm -it -v "$PWD:/project" -w /project python:3.12-slim python src/collector/prepare.py
docker compose build discord jobmanager
~~~

Gmail은 읽기 전용 OAuth를 쓴다. 기존 테스트의 .local/channel-probe/token.json이 있으면 바로 사용할 수 있다. 새 PC에서는 Gmail API를 활성화한 프로젝트의 데스크톱 OAuth 클라이언트 JSON을 .local/channel-probe/credentials.json에 놓고 다음 명령을 실행한다. 터미널이 출력하는 승인 주소를 같은 PC의 브라우저에서 열고 테스트 수신 사서함으로 승인한다. 승인 콜백은 호스트 루프백 포트 18765를 사용한다.

~~~bash
docker compose --profile setup run --rm --service-ports gmail-oauth
~~~

Gmail에 VOC 라벨을 만든 뒤 수집할 메일에 적용한다. 자동 적용은 Gmail 검색 옵션에서 수신 주소 등 규칙을 지정하고 **필터 만들기 → 라벨 적용 → VOC**를 선택한다. 첫 실행에서는 사서함 historyId를 저장한 뒤 라벨 대상 전체를 조회한다. 이후 15초마다 완료한 historyId 다음 변경을 조회한다. 새 메일과 기존 메일의 VOC 라벨 추가를 모두 확인한다. 라벨을 제거해도 이전에 적재한 원본은 보존한다. OAuth를 새로 승인해 토큰 파일을 교체하면 Gmail 컨테이너를 다시 만든다.

~~~bash
docker compose up -d --no-build
docker compose ps -a
docker compose logs --tail=20 discord gmail
~~~

init-db-topics의 종료 코드 0은 테이블 및 토픽 준비 완료를 뜻한다. discord·gmail의 healthy는 각 채널의 연결 또는 조회가 최근에 성공했다는 뜻이다. Flink 작업 상태는 로컬 브라우저에서 http://127.0.0.1:18081 로 확인한다.

## 기존 PostgreSQL 업그레이드

DB를 사용하는 수집 워커, 웹, 분류 워커, 학습·스케줄러를 중지하고 PostgreSQL 백업을 만든다.
새 소스의 `src/collector/schema-order.txt`에 나온 모든 SQL을 순서대로 한 트랜잭션에서 적용한다.
Compose의 `init-db-topics`도 같은 순서와 트랜잭션을 사용한다. SQL만 수동 적용할 때는 저장소 루트에서 실행한다.

~~~bash
schema_sql=$(
  while IFS= read -r file; do
    cat "src/$file" || exit 1
    printf '\n'
  done < src/collector/schema-order.txt
) &&
printf '%s\n' "$schema_sql" |
  docker compose exec -T postgres psql -qX -1 -v ON_ERROR_STOP=1 -U voc -d voc -f -
~~~

자동 로컬 배포는 이전 스키마가 남아 있으면 이 업그레이드를 먼저 요구한다.
스키마 초기화 후에 운영 분류 계정 `voc_live_classifier`를 생성한 경우, 기존 워커 권한을 설정한 다음 DB 소유자로 `src/collector/classifier_recontact_grants.sql`을 실행한다. 이 SQL은 재문의 판정에 쓰는 수동 종료 시각의 조회 권한을 부여하며 다시 실행할 수 있다.
업그레이드가 성공하면 새 버전의 서비스와 모니터링 조회를 배포한다.
이전 버전으로 돌아갈 때는 서비스와 함께 전환 직전 DB 백업을 복원한다.

`rename_schema.sql`은 기존 행과 참조 키를 유지하며 테이블과 컬럼 이름을 바꾼다.
응답 시간만 초에서 밀리초로 한 번 변환한다.
Kafka v4 메시지, 티켓 API, Parquet 학습 스냅샷은 기존 필드를 사용한다. 기존 모델 요청에는 응답 시간을 초 단위로 전달한다.


## Discord 문의 폼

팀 Discord의 `#voc-수집채널`에서는 `/문의하기`로 접수한 스레드마다 티켓 하나를 만든다. 일반 채팅과 임의로 만든 스레드는 수집 대상에서 제외한다. 문의자가 접수 스레드에 추가로 쓴 글은 같은 티켓에 붙고, 답변을 마친 뒤 새 글이 오면 재문의로 열린다.

`/문의하기` 폼에는 제목과 문의 내용만 입력한다. 각 새 스레드의 첫 메시지는 입력한 제목과 본문으로 티켓을 만들고 카테고리·감성 자동 분석을 요청한다. 카테고리 분류 결과와 부서 매핑이 준비되면 같은 회사의 자동배정 가능한 상담사에게 배정한다.

감성 분석을 활성화한 팀 채널에서는 첫 문의와 후속 고객 메시지마다 감성을 분석한다. 부정인 첫 문의는 제목과 본문을, 부정인 후속 문의는 본문을 `discord-softening` 워커에서 순화한다. 워커는 웹의 `AI 요약`과 같은 Ollama 모델을 사용한다. 로컬 Compose에서는 스키마와 워커가 준비된 뒤 `docker compose exec ticket-desk python manage.py run_discord_softening --enable`로 수집 연결을 활성화한다.

담당 상담사는 상세의 `감성 변경`에서 메시지의 감성을 수정할 수 있다. 부정으로 바꾸면 순화를 예약하고 `public.ticket.sentiment`도 부정으로 저장한다. 중립이나 긍정으로 바꾸면 해당 순화본을 삭제하고 원문을 보여 준다.

### 팀 /문의하기와 MCP 비공개 스레드 수집

팀 전용 채널의 `/문의하기` 폼은 제목과 문의 내용을 모두 입력해야 비공개 스레드를 생성합니다.
첨부파일은 접수 후 생성된 스레드에서 보낼 수 있습니다.
스레드 초대와 삭제 감사는 기존 봇이 처리합니다. 기본 모드에서는 봇이 직접 큐에 저장합니다.
DISCORD_FORM_MCP=1에서는 **최초 문의와 후속 답장 모두** 공통 MCP Client의 tools/call을 거칩니다.
봇은 최초 원본과 제목·실제 문의자·스레드 연결을 voc.discord_form_intake.pending_root에 보관합니다.
고객 답장이 도착하면 reply_target에 가장 큰 메시지 ID를 남기고 같은 구독 리소스로 변경을 알립니다.
삭제 감사 이벤트는 기존 경로를 유지합니다. 고객의 삭제가 저장보다 먼저 확정되면 대기 중인 원본을
비우고 해당 스레드의 뒤늦은 저장을 차단합니다. 이미 저장한 큐 이력은 보존합니다.

전환 전 기존 DB를 백업하고 수집기 교체 전에 src/collector/capture_schema.sql을 적용합니다.
기존 접수의 pending_root는 NULL이므로 최초 메시지를 재생성하지 않습니다. 기존 큐와 체크포인트를
유지합니다. 스키마 재적용도 가능합니다. 봇과 Client는 같은 버전으로 전환합니다.

1. 기존 봇 한 개와 기존 PostgreSQL, VOC_COMPANY 값을 유지합니다. 채널 보기·기록 읽기·본문 접근,
   비공개 스레드 생성 및 메시지 전송 권한을 확인합니다. 별도 브리지 봇과 동시에 실행하지 않습니다.
2. .local/collector/mcp/mcp-sources.json 배열에 mcp-discord-forms.example.json의 항목을 넣습니다.
   company는 실제 VOC_COMPANY와 일치해야 합니다. 같은 채널의 일반 메시지 소스는 제거합니다.
   같은 포트에서 discord_mcp_server를 따로 실행하지 않습니다.
3. 저장소 루트에서 아래 구성을 점검하고 승인된 전환 시에만 기존 discord와 mcp를 함께 재생성합니다.

~~~sh
docker compose -f compose.yaml -f compose.discord-forms.yaml --profile mcp config --quiet
docker compose -f compose.yaml -f compose.discord-forms.yaml --profile mcp up -d --build discord mcp
~~~

오버라이드는 discord에서 DISCORD_FORM_MCP=1을 켜고 mcp에 같은 네트워크 네임스페이스를 지정합니다.
도구는 루프백 전용이며 외부에 포트를 공개하지 않습니다. 동일 네임스페이스에 신뢰할 수 없는 프로세스를 두지 마세요.
#### 수집과 복구

- 구독 시도 후 첫 동기화를 실행합니다. list_voc_form_intakes는 미처리 원본을 8건씩 돌려줍니다.
  Client는 봇 작성자와 원본 ID, 채널, 문의자를 검증하고 접수 행을 잠가 등록 원본과 대조합니다.
  큐 저장과 pending_root 해제는 같은 트랜잭션입니다. 전체 기준 ID를 올리지 않아 늦게 커밋한 행도 남습니다.
- list_voc_thread_messages는 등록된 문의자의 본문이 있는 답장만 반환합니다. discord 식별자와
  form_root를 유지하며 스레드별 체크포인트는 해당 페이지의 큐 저장과 함께 갱신합니다.
  reply_target은 조회 우선순위 표시입니다. 저장 직후 중단돼도 체크포인트부터 다시 읽습니다.
- 변경 알림은 합쳐서 처리합니다. 동시 이력 조회는 최대 4개이고 같은 스레드는 한 번에 하나만 읽습니다.
  이력 요청 시작 간격은 최소 100ms입니다. 각 Discord 조회는 5초 제한이며 실패한 스레드에만
  재시도 시각을 기록합니다. 기본 MCP_CONCURRENCY=8에서 다른 연결을 위한 여유를 둡니다.
- 알림을 놓치면 기본 60초 폴링과 재접속 시 동기화로 복구합니다. Gateway 자체가 누락한 답장은
  16개씩 분할한 백그라운드 순회에서 확인합니다. 순회가 끝난 뒤 다음 주기를 기다리므로 전체 소요 시간은
  스레드 수에 따라 늘어납니다. 기본 30분 간격으로 최근 구간과 과거 구간을 스레드당 각각 최대 한 페이지씩 대조합니다.
- discord_mcp_intake와 discord_mcp_history 로그의 mode, tool_requests, elapsed_ms, reason, retry를 확인합니다.
  연결 실패는 disconnected, 구독 실패는 subscription_fallback을 확인합니다. 로그에 원문이나 커서를 넣지 않습니다.

#### 롤백

신규 접수를 잠시 제한하고 두 서비스를 유지한 채 아래 집계가 모두 0인지 확인합니다.
미처리 건이 있으면 연결·권한을 복구하고 MCP Client를 재시작해 먼저 처리합니다.
접수 행이나 커서를 수동으로 지우지 않습니다.

~~~sql
SELECT count(*) FILTER (WHERE pending_root IS NOT NULL) AS pending,
       count(*) FILTER (WHERE reply_target IS NOT NULL) AS changed
FROM voc.discord_form_intake
WHERE guild_id='1567812692176019546' AND parent_id='1574583810085879871' AND NOT deleted;
~~~

폼 소스만 설정에서 제거하고 오버라이드 없이 discord와 mcp를 재생성합니다. 다른 MCP 소스가 없다면
mcp를 중지합니다. 기본 모드 봇이 같은 스레드 체크포인트에서 재개하는지 확인한 뒤 접수를 엽니다.
추가한 열과 인덱스는 유지합니다.

#### 로컬 검증 기록 (#406)

외부 네트워크를 차단한 PostgreSQL 16과 ticketz-collector:314-check에 현재 src를 읽기 전용으로 연결했습니다.
Discord HTTP와 웹사이트 데이터는 합성 입력입니다. 운영 채널, 배포 및 Kafka 전체 구간은 이 검증에서 제외했습니다.

- src에서 전용 임시 클러스터의 CREATEDB 가능한 FORM_TEST_DSN을 설정한 뒤
  `python -m unittest collector.test_mcp_forms collector.test_collection collector.test_mcp collector.test_mcp_recovery collector.test_mcp_mapping infra.channel_probe.test_probe` 실행. 106개 통과.
  루프백 HTTP에서 최초·후속 도구를 각각 호출했습니다. Client 중단 중 직접 적재 0건,
  재연결 후 최초 10건과 답장 101건 저장, 재시작 시 추가 적재 0건을 확인했습니다.
  커밋 역전, 알림 누락·반복, 삭제 경합, DB 롤백과 직접 모드 전환도 포함합니다.
- 별도 전체 경로 검증에서 현재 Java 소스를 컴파일해 격리 DB에 Flink PostgresQueueJob을 연결했습니다.
  최초 문의 406000으로 티켓이 생성된 뒤 일반 후속 406001과 답글 406002를 순서대로 보냈습니다.
  루프백 HTTP MCP 호출 후 세 건 모두 Bronze JSON과 보관 파일이 입력 원문과 일치했습니다.
  Silver v4에서 최초 원본 작성자(봇 9)는 문의자 2002로 변환됐고 세 건 모두 customer_inquiry로 확인됐습니다.
  티켓 1개에 메시지 3개가 연결됐고 재접속 후 추가 적재, 저장 실패, 연결 오류, 검토 대기는 모두 0건이었습니다.
- schema-order.txt 순서로 초기화한 임시 DB에서 test_discord_form_intake.sql 통과.
  먼저 도착한 답장의 대기·재연결과 단일 티켓, 재문의 표시, 종료 후 답장 차단을 확인했습니다.
- 동일한 로컬 요청 간격에서 유휴 스레드 20개 순차 조회는 20회 2.236초였습니다.
  변경 3개와 반복 알림 8회에는 이력 조회 3회로 정상 답장이 0.682초 안에 저장됐습니다.
  한 스레드가 지연되고 다른 스레드가 429를 반환하는 동안 별도 웹사이트 MCP 수집은 0.117초였습니다.
  서로 다른 부하를 사용한 단일 실행 관측값이며 운영 처리량을 추정하는 수치로 쓰지 않습니다.

### 별도 시연 채널

팀 시연 채널에서 `/문의접수`를 열면 문의 유형, 제목, 문의 내용을 순서대로 입력한다. 처음 배치할 유형은 배송과 결제다.

1. 시연 고객사의 도메인에서 배송과 결제의 `public.category.category_id`를 확인한다. 빠진 항목만 해당 도메인에 등록한다.
2. 포털에 등록한 봇을 시연 전용 텍스트 채널에 연결한다. 메시지 본문 수신을 켜고 채널 보기, 기록 보기, 메시지 전송, 비공개 스레드 생성과 스레드 메시지 전송 권한을 확인한다.
3. 배포 환경의 봇 토큰을 수집기 Secret에 저장하고, 팀 접수 채널을 `voc.ticket_source_connection`에 연결한다. 아래 자동 접수 설정의 `auto_customer_start_at`을 활성화한다. 상담사 회신에는 기존 `TASK3_REPLY_CONNECTIONS`에서 해당 고객사와 Discord 서버에 맞는 봇 인증 정보를 사용한다.
4. 수집기 환경에 다음 값을 설정한 뒤 이미지를 배포한다. 예시의 UUID 두 개를 1번에서 확인한 실제 값으로 바꾼다.

```dotenv
DISCORD_CHANNEL_ID=팀_테스트_채널_ID
DISCORD_FORM_INTAKE=1
DISCORD_FORM_CATEGORIES='{"배송":"11111111-1111-4111-8111-111111111111","결제":"22222222-2222-4222-8222-222222222222"}'
```

새 비공개 문의 스레드의 이름에는 고객이 폼에 입력한 제목을 사용한다. 팀 Discord 문의가 수동 또는 자동으로 종료되면 티켓 서버의 `discord-thread-closure` 서비스가 스레드에 ‘문의가 종료되었습니다.’를 남기고 잠금 및 아카이브를 적용한다. 봇은 대상 채널에서 스레드 관리와 스레드에서 메시지 보내기 권한이 필요하다.


폼 설정을 켠 수집기는 폼 제출과 자신이 생성한 문의 스레드에서 요청자가 보낸 메시지를 수집한다. 제출한 유형은 티켓의 `category_id`에 저장되며 상담사가 수정할 수 있다. 감성 분석은 별도로 실행된다. 후속 문의는 팀 재문의 규칙의 연결 판단을 사용한다. 다른 도메인에 속하는 카테고리 값은 티켓으로 반영하지 않고 `voc.ticket_projection_issue`에 `invalid_discord_form_category`를 기록한다.

## 처리와 저장

| 단계 | 실행 서비스 | 동작 |
| --- | --- | --- |
| 수집 | discord, gmail | Discord Gateway의 새 메시지 이벤트와 Gmail API의 full Message를 채널별 원형으로 받는다. 다른 채널, Discord 봇·웹훅·시스템 알림은 제외한다. Gmail 메일 본문은 VOC 라벨로 조회한 대상에서 가져온다. |
| Bronze | db-worker, PostgreSQL | voc.capture_outbox에서 수집 원본을 선점한다. voc.bronze_message에 원본을 적재하고 정제 요청을 등록한 뒤, 같은 트랜잭션에서 수집 대기 건을 완료한다. |
| 정제 | Flink JobManager, TaskManager | voc.standardize_outbox에서 요청을 임대하고, Bronze 원본을 Silver v4 형식으로 변환한다. 정제 결과 또는 입력 검토 결과를 같은 행에 저장한다. |
| Silver | db-worker, PostgreSQL | `voc.silver_message`에 표준 필드를 컬럼별로 저장한다. `event_id`로 Bronze 원본을 찾고 `voc.review_event`에서 검토 사유를 확인한다. |
| 업무 티켓 | PostgreSQL | 확인된 고객 문의와 업무 채널이 연결되면 Silver 트랜잭션에서 고객, 티켓, 최초 문의 메시지, 모델 입력과 감성·카테고리 분석 대기 요청을 함께 저장한다. 수신 후에 업무 채널을 등록해도 기존 문의를 찾아 적재한다. |

**메시지 식별.** 회사·채널 유형·연결 계정 또는 서버·원천 메시지 ID로 같은 event_id를 계산한다. 다른 고객이 같은 글을 써도 서로 다른 원천 메시지 ID를 가지므로 별개로 저장한다. 전달은 재시도할 수 있으며, Bronze와 Silver의 유일 키로 같은 이벤트의 중복 행을 막는다.

**JSON 파일.** .local/collector/data/raw/<discord 또는 gmail>/<연결 해시>/<원천 메시지 ID>.json으로 채널 원본도 확인할 수 있다. 두 어댑터와 DB 워커는 PostgreSQL의 voc.capture_outbox와 voc.collector_checkpoint를 공유한다. 운영상 기준 원본은 PostgreSQL Bronze다. 원본 파일과 DB에는 고객이 작성한 내용이 들어 있으므로 로컬 접근을 제한한다.

### 공통 메시지 v4

| 공통 항목 | Discord | Gmail |
| --- | --- | --- |
| `schema_version`, `event_id` | 4, Bronze에서 받은 UUIDv5 | 동일 |
| `company_id`, `channel`, `connection_id` | 회사 ID, discord, 서버 ID | 회사 ID, gmail, 연결 사서함 |
| `source_message_id`, `source_conversation_id` | 메시지 ID와 실제 스레드 ID. 일반 채널의 새 글은 자기 ID, 답글은 확인된 최초 원글 ID | API 메시지 ID와 `threadId` |
| `source_channel_id`, `source_channel_name`, `reply_to_message_id` | 수신한 채널·스레드 ID, 수신 시 확인한 이름, 답글의 직접 부모 ID | 세 필드 모두 NULL |
| `sender_ref`, `sender_display_name` | 작성자 ID, 서버 별명 → 전역 이름 → 사용자명 순서의 표시 이름 | MIME `From`의 주소와 표시 이름 |
| `message_kind` | 확인한 고객 문의 또는 직원 답변, 근거가 없으면 `unknown` | 초안·자동 메일은 `other`, 보낸편지·연결 사서함 발신은 `staff_reply`, 그 밖에는 확인된 역할 또는 `unknown` |
| `title`, `body_text`, `body_version` | NULL, 메시지 본문, 최초 버전 1 | 제목 및 MIME 본문, 최초 버전 1. 평문을 우선하고 HTML만 있으면 텍스트를 추출한다. |
| `occurred_at`, `received_at` | 원문 작성 시각과 최초 수집 시각 | `internalDate`와 최초 수집 시각. 양 채널 모두 UTC 소수점 6자리, 원천 시각 누락 시 NULL |
| `source_metadata` | 빈 객체 `{}` | `label_ids`와 `to_addresses` 문자열 배열 |

Silver는 **메시지 한 건당 한 행**이다. 전체 표준 JSON은 결과가 반영될 때까지 정제 대기열에 보관하고, PostgreSQL에는 19개 필드와 DB 적재 시각 `standardized_at`을 둔다. Silver에서 JSONB를 사용하는 컬럼은 `source_metadata_json`이다. 원본은 Bronze의 `raw_payload_json`에서 조회한다. 부모 ID는 있지만 원글을 아직 확인하지 못한 Discord 답글은 `source_conversation_id = NULL`로 저장한다. 나중에 같은 회사·연결·채널에서 부모가 들어오면 후속 답글까지 연결한다.

`customer_inquiry`에서 업무 티켓을 생성한다. 같은 Gmail 스레드에서 온 후속 문의에도 새 번호를 발급한다. `voc.model_text_history`에 `body_text`를 저장하고, `voc.ticket_analysis_outbox`에 본문 버전별 감성·카테고리·임베딩 작업을 기록한다. 세부유형이 이미 지정된 Discord 접수는 카테고리 분류를 생략하고, 같은 접수에 이어진 고객 메시지는 기존 티켓의 임베딩을 갱신한다. 팀 Discord의 감성·순화 대상 메시지는 처리 중에 상태를 표시한다.

| 업무 테이블의 컬럼 | 티켓 생성 때 저장하는 값 |
| --- | --- |
| `TICKET.source_event_id`, `ticket_id`, `ticket_number` | Silver의 `event_id`를 원본 연결 키로 한 번만 기록한다. 업무 DB가 티켓 UUID와 회사별 고유 8자리 표시 번호를 발급한다. |
| `company_id`, `domain_id`, `channel_id`, `customer_id` | 등록된 수집 연결에서 회사·도메인·업무 채널을 확인하고, 같은 회사·채널의 `sender_ref`로 고객을 찾는다. |
| `title`, `status`, `created_at`, `updated_at` | 표시 제목은 50자 이내다. 제목이 없으면 본문의 첫 비어 있지 않은 줄에서 최대 40자를 사용한다. 표시할 문자가 없으면 ‘문의’를 사용한다. 초기 상태는 미처리, 두 시각은 최초 `received_at`이다. |
| `assigned_team_id`, `assignee_id`, `category_id`, `sentiment`, `embedding` | 초기값은 NULL이다. 감성·카테고리 분석 상태는 항목별 분류 대기로 시작한다. |
| `TICKET_MESSAGE.body`, `created_at` | 최초 고객 문의의 `body_text`와 `occurred_at`을 사용한다. 원천 시각이 없으면 `received_at`을 사용한다. |

#### Discord 예시

같은 회사의 테스트 서버에서 수집한 일반 메시지다. 아래 두 예시의 ID·본문·주소는 합성 데이터다.

~~~json
{
  "schema_version": 4, "event_id": "077d63e7-947e-5741-b60d-4600835449d7",
  "company_id": "encore", "channel": "discord", "connection_id": "555",
  "source_message_id": "101", "source_conversation_id": "101",
  "source_channel_id": "444", "source_channel_name": "문의", "reply_to_message_id": null,
  "message_kind": "unknown", "sender_ref": "777", "sender_display_name": "시험 고객",
  "title": null, "body_text": "배송 상태를 확인해 주세요.", "body_version": 1,
  "occurred_at": "2026-11-24T01:02:00.012000Z", "received_at": "2026-11-24T01:02:03.456789Z",
  "source_metadata": {}
}
~~~

#### Gmail 예시

수신 당시 VOC 라벨과 수신처는 알 수 있지만, 발신자의 업무 역할은 아직 확인하기 전이다.

~~~json
{
  "schema_version": 4, "event_id": "d05e49bd-410b-5c65-be41-7667bbced38f",
  "company_id": "encore", "channel": "gmail", "connection_id": "help@example.test",
  "source_message_id": "a1", "source_conversation_id": "same-thread",
  "source_channel_id": null, "source_channel_name": null, "reply_to_message_id": null,
  "message_kind": "unknown", "sender_ref": "buyer@example.test", "sender_display_name": "메일 고객",
  "title": "배송 문의", "body_text": "배송 상태를 확인해 주세요.", "body_version": 1,
  "occurred_at": "1970-01-01T00:00:01.001000Z", "received_at": "2026-11-24T01:02:03.456789Z",
  "source_metadata": {"label_ids": ["VOC", "INBOX"], "to_addresses": ["help@example.test", "archive@example.test"]}
}
~~~

## 기존 직원에게 티켓 조회 권한을 부여하고 수집 채널 연결하기

DB 관리자가 저장소 루트에서 `docker compose exec postgres psql -X -U voc -d voc`로 접속한다. 새 환경의 첫 회사·직원 등록은 [저장소 실행 가이드](../../README.md)를 따른다. 같은 psql 세션에서 조회 결과를 확인한 뒤 각 `\set`의 UUID를 실제 값으로 바꿔 실행한다.

먼저 실제 직원과 소속 회사를 확인하고 이 직원에게 `ticket.read`를 부여한다.

~~~sql
\set ON_ERROR_STOP on
SELECT s.staff_user_id,s.email,c.name AS company,c.domain_id
FROM public.staff_user s JOIN public.company c USING(company_id) ORDER BY s.email;
\set employee '직원_UUID'
SELECT company_id FROM public.staff_user WHERE staff_user_id=:'employee' \gset
INSERT INTO public.staff_permission(staff_user_id,permission_id)
SELECT :'employee',permission_id FROM public.permission WHERE code='ticket.read'
ON CONFLICT DO NOTHING;
~~~

회사의 도메인이 비어 있을 때만 다음 블록으로 도메인을 연결한다. 새 산업 도메인이 필요하면 `INSERT INTO public.domain(name) VALUES ('소매') RETURNING domain_id;`에서 이름을 실제 값으로 바꿔 등록한다.

~~~sql
SELECT domain_id,name FROM public.domain ORDER BY name;
\set domain_id '산업_도메인_UUID'
UPDATE public.company SET domain_id=:'domain_id'
WHERE company_id=:'company_id' AND domain_id IS NULL;
~~~

다음으로 원천·발신자를 대조하여 해당 회사의 실제 고객 문의 한 건을 고른다. 이 문의의 수집 경로를 같은 회사의 업무 채널에 연결한다. Gmail은 사서함, Discord는 서버와 실제 방·스레드 ID로 연결된다. 업무 채널을 처음 만들 때는 아래에서 `channel_id`를 입력하기 전에 `INSERT INTO public.channel(company_id,name,type) VALUES (:'company_id','문의 접수',:'src_channel') RETURNING channel_id;`를 실행한다.

~~~sql
SELECT event_id,source_company_id,source_channel_type,source_connection_id,source_channel_id,sender_ref,title,message_kind,received_at
FROM voc.silver_message WHERE schema_version=4 ORDER BY received_at DESC LIMIT 20;
\set inquiry '확인한_이벤트_UUID'
SELECT source_company_id AS company_id,source_channel_type AS channel,source_connection_id AS connection_id,coalesce(source_channel_id,'') AS room
FROM voc.silver_message WHERE event_id=:'inquiry' AND schema_version=4 \gset src_
SELECT channel_id,name,type FROM public.channel WHERE company_id=:'company_id';
\set channel_id '업무_채널_UUID'
INSERT INTO voc.ticket_source_connection(source_company_id,source_channel_type,source_connection_id,source_channel_id,company_id,channel_id)
VALUES (:'src_company_id',:'src_channel',:'src_connection_id',:'src_room',:'company_id',:'channel_id')
ON CONFLICT DO NOTHING;
UPDATE voc.standardize_outbox SET verified_message_kind='customer_inquiry'
WHERE event_id=:'inquiry' AND target_schema_version=4 AND EXISTS (
    SELECT FROM voc.ticket_source_connection WHERE source_company_id=:'src_company_id' AND source_channel_type=:'src_channel'
      AND source_connection_id=:'src_connection_id' AND source_channel_id=:'src_room'
      AND company_id=:'company_id' AND channel_id=:'channel_id'
) RETURNING event_id;
~~~

워커가 재정제한 후 발급된 번호를 확인한다. 미등록 경로·누락된 발신자·미설정 회사 도메인은 `reason`에 표시된다. 설정을 보완한 뒤 같은 건만 재시도하려면 `SELECT voc.project_ticket(:'inquiry');`를 실행한다.

~~~sql
SELECT s.message_kind,t.ticket_number,t.status,i.reason
FROM voc.silver_message s LEFT JOIN public.visible_ticket t ON t.source_event_id=s.event_id
LEFT JOIN voc.ticket_projection_issue i ON i.event_id=s.event_id
WHERE s.schema_version=4 AND s.event_id=:'inquiry';
~~~

### 지정된 문의 채널에서 자동으로 티켓 발행하기

등록한 업무 채널을 고객 문의 접수 전용으로 운영할 때 자동 발행을 켠다. Discord는 연결된 방에 사람이 보낸 일반 메시지와 답글을, Gmail은 연결 사서함에서 `VOC` 라벨로 수집한 외부 발신 문의를 대상으로 한다. Flink가 직원 답변·자동 발신·초안 등으로 분류한 메시지, 발신자가 없는 메시지, Gmail 스팸·휴지통 메일은 자동 발행 대상에서 제외한다.

기존 DB에는 아래 스키마를 한 번 적용한다. 새 설치는 `init-db-topics`가 적용한다.

~~~bash
docker compose exec -T postgres psql -X -1 -v ON_ERROR_STOP=1 -U voc -d voc < src/collector/channel_intake_schema.sql
~~~

다음 SQL을 위에서 확인한 회사와 해당 업무 채널의 정확한 수집 경로에 대해 실행한다. `auto_customer_start_at`은 최초 수집 시각(Bronze `received_at`) 기준이다. 받은 지 오래된 메일도 활성화 후 처음 `VOC` 라벨을 붙여 수집하면 접수될 수 있다.

~~~sql
UPDATE voc.ticket_source_connection SET auto_customer_start_at=clock_timestamp()
WHERE company_id=:'company_id' AND channel_id=:'channel_id' AND auto_customer_start_at IS NULL
  AND (source_company_id,source_channel_type,source_connection_id,source_channel_id)=(:'src_company_id',:'src_channel',:'src_connection_id',:'src_room')
RETURNING source_channel_type,auto_customer_start_at;
~~~

적격 Silver가 처음 `unknown`으로 저장되면 DB가 해당 이벤트의 역할을 확인하고 기존 outbox로 Flink 재정제를 요청한다. 두 번째 결과가 `customer_inquiry`이면 같은 이벤트에 업무 티켓 한 건이 생성된다. `voc.standardize_outbox.auto_customer_confirmed_at`에는 최초 자동 결정 시각이 남는다. 운영자가 지정한 역할이 우선하며, 잘못된 결정은 그 이벤트의 `verified_message_kind`를 적절한 역할로 수정해 재정제할 수 있다. 정책을 해제할 때는 같은 경로의 `auto_customer_start_at`을 NULL로 바꾼다. 활성화 전 수집분은 기존 역할을 유지한다.

## 확인과 재처리

~~~bash
docker compose exec -T postgres psql -U voc -d voc -c "
SELECT b.source_channel_type, b.source_message_id, b.origin, o.queue_claimed_at, o.queue_result_at, o.queue_completed_at, o.queue_error,
       s.schema_version, s.body_version, s.message_kind
FROM voc.bronze_message b
JOIN voc.standardize_outbox o ON o.event_id=b.event_id AND o.target_schema_version=4
LEFT JOIN voc.silver_message s ON s.event_id=b.event_id AND s.schema_version=4
ORDER BY b.received_at DESC LIMIT 20;"
docker compose exec -T postgres psql -U voc -d voc -c "SELECT reason, count(*) FROM voc.review_event WHERE schema_version=4 GROUP BY reason;"
docker compose exec -T discord python -m unittest infra.channel_probe.test_probe collector.test_collection
~~~

저장소 루트에서 `python3 src/collector/test_silver_v4_integration.py`를 실행하면 Kafka 비교 프로필에서 합성 Discord·Gmail 메시지로 기존 경로를 검증한다. 임시 Compose 프로젝트는 고유한 이름과 별도 볼륨을 쓴다. 기존 v1 DDL 파일을 `--v1-schema 파일경로`로 전달하면 v1 이관도 검증한다.

### 중단 후 재시작과 기존 설치 전환

- **Discord**는 지정 서버·채널(또는 개별 스레드)의 마지막 REST 확인 메시지 ID 다음부터 복구한다. 대상 메시지와 페이지 커서는 한 PostgreSQL 트랜잭션으로 저장한다. 같은 메시지가 Gateway에서 먼저 들어와도 REST 커서는 이력 확인 뒤에만 전진한다. 기존 설치는 과거 파일 커서를 가져오고, 새 설치는 최초 시작 시각부터 수집한다. 기록 조회 권한이 없으면 커서를 유지하고 그 구간을 capture_issue에 기록한다. 이미 삭제된 메시지는 Discord에서 복원할 수 없다.
- **Gmail**은 사서함·라벨별로 bootstrap 또는 active 단계와 historyId를 남긴다. 최초 전체 조회 및 이력 조회 도중 종료되면 저장한 기준점부터 재조회하고, 확보한 메일은 event_id로 건너뛴다. 마지막 이력 페이지까지 확보해야 새 historyId를 커밋한다. 만료 응답(404)은 capture_issue에 기록하고 현재 라벨 전체를 다시 대조한다. 조회 전에 라벨이 사라졌거나 메일이 삭제된 경우도 사유로 기록한다.
- **DB 워커**는 수집 대기 행을 잠그고 Bronze와 정제 요청을 함께 반영한다. 프로세스가 중단되면 트랜잭션이 롤백되고 해당 행을 다시 가져갈 수 있다.
- **Flink**는 토큰과 만료 시각으로 정제 작업을 임대한다. 이전 임대의 결과는 거부하고, 한도에 도달하면 큐에 최종 실패 시각과 오류 코드를 남긴다. 검증에서 걸러진 입력은 검토 기록으로 남긴다.

기존 **Kafka 운영 설치**에서는 전환 전에 이전 Compose 기준으로 수집기와 원본 발행기를 먼저 중지한다. 기존 Kafka 원문을 Bronze까지 반영하고 정제 요청·결과·검토의 소비 상태를 확인한다. 이후 기존 DB 워커와 Flink 작업을 중지한다. 이전 Kafka 볼륨은 검증이 끝날 때까지 보관한다. PostgreSQL 큐 초기화는 저장 결과가 있는 과거 요청을 완료로 이관하고, Bronze가 있지만 결과를 확인할 수 없는 요청은 처리 대상으로 둔다.

기존 **SQLite 또는 파일 대기열 설치**에서는 새 서비스를 시작하기 전에 PostgreSQL을 띄우고 아래 이관 명령을 실행한다. SQLite의 대기·완료 기록, 체크포인트, Discord 폼 연결, 수집 이슈와 과거 pending 파일을 가져온다. 이미 Bronze에 있는 이벤트는 수집 완료로 표시한다.

~~~bash
docker compose --profile setup run --rm --no-deps --build capture-migrate
docker compose up -d --build
~~~

초기화는 과거 Silver와 요청을 `voc.silver_messages_v1`, `voc.standardize_outbox_v1`에 보존하고 **모든 Bronze 원본**에 대해 v4 요청을 한 번씩 등록한다. 이전 검토 기록도 버전 1로 보존한다. 초기화를 반복해도 기존 v4 큐 상태는 유지된다.

한 건을 다시 정제할 때는 해당 `event_id`와 `target_schema_version = 4` 행의 `published_at`을 NULL로 바꾼다. 수신 경로와 고객을 확인한 뒤 같은 행의 `verified_message_kind`를 지정하면 해당 건의 정제 큐 상태를 초기화하고 다시 처리한다. 같은 버전의 동일 본문은 기존 행을 재사용하고, 같은 버전의 다른 본문은 검토 기록을 남긴다. 승인된 본문 정정에는 새 `body_version`을 사용한다.

DB와 Flink는 Compose 내부 네트워크에서 접근한다. 토큰은 서비스별 읽기 전용 비밀 파일로 마운트하며 Docker 빌드 컨텍스트에는 필요한 소스 파일만 포함한다. 이 구성은 단일 DB를 사용하는 로컬 프로토타입이다.


### MCP 공급자 연결

Collector는 하나의 Python MCP SDK 전송 코드를 공유합니다. 공급자별로 연결 주소를 고르고, 고객사 연결 단위로 승인된 조회 Tool과 응답 매핑을 설정합니다.

| provider | 기본 연결 | 조회 대상 |
| --- | --- | --- |
| gmail | https://gmailmcp.googleapis.com/mcp/v1self | 문의 메일과 스레드 |
| discord | 설정에서 봇 기반 MCP 서버 URL 지정 | 일반 텍스트 채널과 답장 |
| notion | https://mcp.notion.com/mcp | 문의 페이지와 데이터베이스 |
| zendesk | 설정에서 Zendesk Bridge 연결 URL 지정 | 지원 티켓 |
| slack | https://mcp.slack.com/mcp | 채널 메시지와 답글 |
| intercom | https://mcp.intercom.com/mcp | 고객 상담 대화. EU 워크스페이스는 https://mcp.eu.intercom.com/mcp 지정 |
| hubspot | https://mcp.hubspot.com | CRM 지원 티켓 |
| linear | https://mcp.linear.app/mcp | 고객 요청 이슈와 댓글 |

실제 채널을 연결하기 전 공급자 계정에서 필요한 권한으로 인증을 완료하고 발급된 Bearer 토큰의 파일 경로를 지정합니다. 공급자별 최초 OAuth 승인과 운영 계정 검증은 별도입니다. HTTP는 토큰 없이 루프백에서만 허용합니다. Tool 목록만 확인하는 명령은 문의 본문이나 DB를 조회하지 않습니다.

~~~powershell
$env:PYTHONPATH = "src"
python -m collector mcp-probe --provider notion --token-file "C:/path/to/notion-token"
python -m collector mcp-probe --connection-type CUSTOMER_MCP --provider discord --mock
~~~

### 기존 팀 Gmail 이력 유지 전환 (#374)

Discord 폼과 Gmail은 같은 `VOC_COMPANY=encore`를 사용합니다. 전환 전
`voc.ticket_source_connection`에서 두 경로가 같은 내부 company_id를 가리키고
Gmail의 source_connection_id가 실제 메일함 주소이며 auto_customer_start_at이 설정됐는지 확인합니다.
수신 별칭은 필터 전달 확인에만 씁니다. 실계정 확인과 전환은 별도 승인 후 진행합니다.

1. 전환 시각(UTC), 기존 메일함의 마지막 historyId, 큐 미처리 건수와 채널별 마지막 메시지를 기록합니다.
   기존 Gmail 수집을 마치고 미처리분을 비운 뒤 해당 수집기만 중지합니다.
   Discord 폼 설정과 기존 DB, 볼륨, 체크포인트는 유지합니다.
2. 로컬 MCP 설정 배열의 Discord 항목을 보존하고 [Gmail 예시](mcp-gmail.example.json)의
   한 항목을 추가합니다. company는 `encore`, connection은 OAuth 승인에 사용한 고정 이름,
   gmail_label과 GMAIL_LABEL은 모두 `VOC`, gmail_legacy_mailbox는 기존 OAuth 메일함의 소문자 주소로 지정합니다.
   연결 시 동일한 읽기 전용 토큰으로 Gmail users/me/profile을 대조합니다. 계정이 다르거나
   라벨을 하나로 확인할 수 없으면 수집하지 않습니다. 실주소나 토큰은 저장소에 올리지 않습니다.
3. 아래 명령으로 서비스 목록에서 discord와 mcp가 포함되고 gmail이 제외되는지 확인합니다.
   프로필 변경만으로 이미 실행 중인 수집기가 멈추지는 않습니다. 기존 gmail 프로세스와
   같은 계정의 일반 DIRECT 설정이 모두 비활성인지 확인한 후 MCP를 시작합니다.

```sh
docker compose --env-file .local/collector/team-forms.env -f compose.yaml -f compose.discord-forms.yaml -f compose.gmail-migration.yaml --profile mcp config --services
```

4. 첫 조회는 전체 이력을 대조합니다. 기존 historyId와 별개로 MCP의 연결 및 스트림·메일함별
   체크포인트에 마지막 페이지 성공 시 스캔 시작 시각(초)을 저장합니다. 기본 중첩은 10분,
   보정은 60분입니다. 더 오래된 메일에 뒤늦게 붙은 라벨은 별도 대조가 필요합니다.
   메시지별 VOC 라벨을 요구하고 발신·임시저장·스팸·휴지통·채팅을 제외합니다.
   일반 DIRECT의 스트림·메시지 해시 대신 기존 회사·gmail·메일함·Message ID로 식별하여
   capture_outbox와 bronze_message에 있는 건을 건너뜁니다. 미수집 과거 메일도 들어올 수 있습니다.
5. 기존 정제기를 위해 발신자, 제목, 평문을 Gmail 형식으로 구성하고 MCP 응답은 raw.mcp_message에 보존합니다.
   원본 MIME 전체나 첨부파일을 복원하지 않습니다. Thread ID는 재문의 후보를 찾는 데 사용합니다.
   같은 고객의 열린 후보가 하나이고 스레드와 분류가 일치하면 기존 정책에 따라 연결됩니다.
   ticket_message의 실제 ticket_id와 ticket의 inquiry_state, inquiry_target_id를 함께 확인합니다.
   연결된 접수 이력도 ticket에 남습니다. 재실행 전후 큐·Bronze·Silver·메시지 건수와
   voc.ticket_projection_issue를 비교합니다.
6. 롤백 시 MCP 설정에서 Gmail 항목만 제거하고 MCP를 다시 실행해 Discord 구독을 확인합니다.
   Gmail 오버라이드를 빼고 기존 gmail 수집기를 재개합니다. 기존 historyId가 만료되면
   기존 수집기가 라벨 기준으로 재조회합니다. 두 체크포인트와 적재 이력은 삭제하지 않습니다.

### Gmail 전용 문의 계정의 DIRECT 수집 (gmail_legacy_mailbox 미설정)

[`mcp-gmail.example.json`](mcp-gmail.example.json)은 공식 Gmail MCP 서버용 설정 예시입니다.
활성화할 때만 해당 항목을 로컬 `.local/collector/mcp/mcp-sources.json` 배열에 추가합니다.
기존 `gmail` 작업의 `GMAIL_LABEL`은 이 경로에서 사용하지 않습니다. 두 수집기를 같은 계정에 동시에 실행하지 마세요.
공유 Collector 이미지에는 세 채널의 수집 모듈이 포함됩니다.

- 회사와 계정마다 별도 `company`, `connection`, `oauth_file`을 사용합니다. 같은 계정의 `stream`은 고정합니다.
  OAuth 승인 범위는 `gmail.readonly`입니다. 인증 파일은 Git에 올리지 않습니다.
- 기본값은 특정 라벨, 발신자, 읽음, 받은편지함 여부에 제한을 두지 않습니다. 보관한 수신 메일도 포함합니다.
  `SENT`, `DRAFT`, `TRASH`, `SPAM`, `CHAT`, `CATEGORY_PROMOTIONS`, `CATEGORY_UPDATES`는 제외합니다.
  Gmail의 분류에 의존하므로 광고가 남거나 고객 메일이 제외될 수 있습니다.
- 선택적으로 `"gmail_label": "고객 문의"`를 추가하면 `list_labels`로 이름을 찾아 메시지별로 적용합니다.
  이름이 없거나 모호하면 수집을 중지합니다. 조건을 바꿔도 이미 지난 구간을 자동으로 다시 수집하지는 않습니다.
- 최초 실행은 `search_threads`의 모든 페이지를 읽고 `get_thread`로 메시지별 라벨과 본문을 확인합니다.
  발송 답장은 제외하고, 고객 답장에 포함된 인용문은 본문에 그대로 둡니다. 빈 본문은 제목, 제목도 없으면
  `본문 없음`으로 매핑합니다. 원본 메시지 JSON은 변경하지 않습니다.
- 같은 회사·연결·스트림의 Gmail Message ID로 이벤트 ID를 생성합니다. 페이지 내 중복을 제거하고
  `voc.capture_outbox`에 있는 이벤트는 저장 요청에서 제외합니다. 동시 실행 시 기존 고유 제약도 적용됩니다.
  Thread ID는 `conversation_id`를 거쳐 Silver의 `source_conversation_id`로 전달합니다. 티켓 병합 규칙은 변경하지 않습니다.
- 모든 페이지가 성공하면 마지막 페이지와 함께 **해당 조회를 시작한 시각**을 초 단위로 저장합니다.
  다음 검색은 이 시각에서 `gmail_overlap_minutes`(기본 10분)를 뺀 구간부터 시작하고
  `internalDate`(밀리초)로 경계를 확인합니다. 예를 들어 10시에 성공한 뒤 12시에 재시작하면 09:50부터 확인합니다.
  중간에 실패하면 기존 완료 시각에서 검색을 다시 시작합니다. `pageToken`은 실행 중에만 사용합니다.
  겹침보다 늦게 검색되는 과거 메일은 빠질 수 있습니다. 구독 전환과 주기적 전체 대조는 이 경로에 포함되지 않습니다.

### Discord DIRECT

[`mcp-discord.example.json`](mcp-discord.example.json)은 일반 텍스트 채널 한 곳을 읽습니다.
봇에 채널 보기, 메시지 기록 보기 권한과 Message Content Intent를 허용합니다.
서버에만 `DISCORD_GUILD_ID`, `DISCORD_CHANNEL_ID`를 전달하고 봇 토큰 파일을
`/run/secrets/discord_token`에 읽기 전용으로 연결합니다. 토큰은 MCP 인자로 받지 않습니다.

- `python -m collector.discord_mcp_server`로 서버를 실행합니다. `list_voc_messages`는
  `http://127.0.0.1:18767/mcp`에서만 제공합니다. 별도 컨테이너를 쓸 때는 수집기와 네트워크 네임스페이스를 공유합니다.
- 기본 수집 대상은 사용자의 일반 글과 답장입니다. 봇과 웹훅은 제외합니다.
  테스트에서만 `DISCORD_VOC_PREFIX=VOC-TEST`를 지정했습니다. 이후 접두어를 없애도 지난 메시지를 자동으로 다시 읽지 않습니다.
- 메시지 ID 순서로 페이지를 처리하고 마지막으로 확인한 ID를 저장합니다. 같은 작성자의 답장은 같은 채널의
  최초 글까지 따라갑니다. 원글이 삭제됐거나 작성자가 다르면 별도 대화로 처리합니다.
  첨부파일만 있으면 본문에 ‘첨부파일만 있음’을 표시하고 원본 JSON을 보존합니다. 폼과 비공개 스레드는 제외합니다.
  본문과 첨부파일이 모두 비면 권한 문제로 인한 누락을 막기 위해 페이지 처리를 중단합니다. 스티커만 있는 글도 해당할 수 있습니다.

### Notion DIRECT

[`mcp-notion.example.json`](mcp-notion.example.json)의 `<VIEW_URL>`을 승인된 데이터베이스 보기 링크로 바꾸고
문의 제목·내용·문의자·생성 시각 및 수정 시각 속성 이름을 확인합니다.
`notion-query-data-sources`로 보기의 모든 페이지를 읽습니다.

#### 공개 문의 폼의 이메일 수집

1. 기존 문의 DB에 `이메일` 속성(Email)을 추가하고 기존 `문의자` 텍스트 속성은 유지합니다.
2. 같은 DB의 폼에서 이메일 질문을 해당 속성에 연결하고 필수로 지정합니다. 승인 후 외부에는 폼 링크만 공유합니다.
   문의 DB와 개별 페이지는 비공개로 두고 수집용 보기는 외부에 공유하지 않습니다.
3. 수집용 보기의 MCP 응답에 이메일이 포함되는지 확인합니다. 기본 속성명은 `이메일`입니다.
   다른 이름이나 중첩 응답을 쓰면 소스 설정의 `notion_email_path`를 실제 경로(예: `contact.email`)로 지정합니다.
4. 새 페이지의 단일 이메일 주소는 앞뒤 공백을 제거한 뒤 Bronze의 `context_json.notion_form.submitted_email`에 담습니다.
   일반적인 ASCII 주소 형식만 검사하며 소유권 인증은 하지 않습니다. 주소가 없거나 잘못된 경우 원본 문의는 수집하고
   발송용 필드를 생략합니다. 원본 응답에는 개인정보가 있으므로 로그에 출력하지 않습니다.

- `external_sender`는 문의자 이름, `external_id`와 `mapped.conversation_id`는 같은 Notion 페이지 ID를 유지합니다.
- 기존 페이지도 다음 전체 조회에서 수집 이력이 확인되면 현재 주소를 `voc.notion_form_contact`에 반영합니다.
  수집 이벤트 ID는 고객사·연결·스트림·페이지에 따라 결정됩니다. 처음 수집한 Bronze 원본, 티켓, 개별 발송 기록은 그대로 둡니다.
- 발송 대상 조회 시 해당 이벤트의 현재 주소를 우선합니다. 현재 주소 행이 아직 없을 때만 최초 제출 주소를 사용합니다.
  주소를 지우거나 형식이 잘못되면 현재 주소를 NULL로 저장해 이전 수신자를 다시 선택하지 않습니다.
  이전 Gmail 대화의 발신자 대조에는 발송 당시 `ticket_message.delivery_recipient`를 사용합니다.
- 배포 전 `notion_form_contact` 마이그레이션을 적용하고 Notion 수집 역할에 해당 테이블의 SELECT, INSERT, UPDATE,
  상담 백엔드에 SELECT 권한을 준비합니다. 기존 체크포인트 초기화나 티켓 재생성은 필요하지 않습니다.

#### Gmail 답장을 원래 Notion 티켓에 연결

- #409가 원본 티켓과 문의 이벤트를 지정해 기록한 `notion_gmail_send` 발송 중
  `sent` 상태이며 발송 시각과 Gmail 메시지·대화 ID가 있는 건을 사용합니다.
  `voc.notion_gmail_thread`는 등록된 고객사·메일함·대화 ID만 수집기에 제공합니다.
  Gmail 수집 역할에는 이 뷰의 SELECT 권한이 필요합니다.
- 기존 메일함을 사용하는 Gmail MCP 수집기는 등록된 대화에 한해 메시지의 VOC 라벨 조건을 생략합니다.
  발송본, 임시 보관함, 스팸, 휴지통 제외와 수집 시작 시각은 유지합니다.
  기존 메일함은 `label:VOC`로 검색합니다. 등록된 대화가 있으면 같은 시간 범위에서
  라벨 제한 없이 ID만 추가 검색하고 등록된 ID만 상세 조회합니다. 한 번 읽은 대화는
  같은 수집 주기 안에서 다시 열지 않습니다. 두 검색을 모두 마친 뒤 체크포인트를 이동합니다.
  [격리 검증 결과와 요청 수 비교](intake-performance.md)를 참고하세요.
- 고객사·메일함·대화 ID·발송 당시 수신자와 고객 발신자가 모두 일치하면 원래 티켓에 추가합니다.
  다른 발신자나 새로운 대화는 일반 Gmail 접수 경로로 보냅니다. 발송 결과가 미정이면
  `notion_gmail_pending`으로 보류하고 결과 저장 시 다시 대조합니다. 여러 티켓이 일치하면
  `notion_gmail_ambiguous`로 보류합니다. 두 사유는 `voc.ticket_projection_issue`에서 확인합니다.
- 격리 DB에 수집 스키마를 준비한 후 `test_notion_gmail.sql`로 연결·분리·재처리를 확인합니다.
  이 테스트는 모의 발송 기록을 사용하고 종료할 때 데이터를 롤백합니다.

#### 페이지 식별과 재조회

- Page ID를 문의와 대화의 식별자로 사용하고 원본 URL을 보존합니다. 본문이 비면 제목, 둘 다 비면 ‘본문 없음’을 사용합니다.
- 전체 조회가 성공하면 페이지별 수정 시각, 제목·본문 해시, 페이지별 주소 변경 감지용 해시를 체크포인트에 저장합니다.
  주소와 체크포인트는 같은 트랜잭션에서 갱신합니다. 이전 형식의 체크포인트도 읽을 수 있습니다.
  이미 수집한 행의 내용 변경과 기타 수정은 따로 집계합니다. 기존 큐 원본은 유지하고 수정본을 새 문의로 적재하지 않습니다.
  보기에서 사라진 ID도 보존하므로 이 방식은 대규모 초기 이관용으로 검증하지 않았습니다.

### 세 채널 실행과 체크포인트

저장소 루트에서 `docker build -f src/collector/Dockerfile -t ticketz-collector:local src`로 빌드합니다.
아래는 이미지 안에서 실행할 명령입니다. 기본 진입점이 `python -m collector`이므로
`docker run`에서는 이미지 이름 뒤에 역할과 옵션만 지정합니다.

1. Git에서 제외한 `.local/collector/mcp-oauth`를 `/oauth`에 쓰기 가능하게 연결합니다.
   Gmail 데스크톱 OAuth JSON은 `/oauth/gmail/credentials.json`에 둡니다. Gmail 최초 승인 명령은 이 디렉터리의
   `token.json`을 교체하므로 다른 계정에는 별도 마운트를 사용합니다.
2. 아래 각 승인 명령을 별도로 실행합니다. 호스트 포트는 각각 `-p 127.0.0.1:18765:18765`,
   `-p 127.0.0.1:18766:18766`으로 제한합니다. 같은 PC에서 승인 링크를 열고 계정과 워크스페이스를 확인합니다.
   Notion은 `/oauth/notion/<company>/<connection>/`에 등록 정보와 토큰을 저장합니다.
3. 세 예제 배열의 객체를 하나의 배열로 합쳐 `/config/mcp-sources.json`에 읽기 전용으로 연결합니다.
   인증 시 사용한 회사·연결 ID를 유지합니다. `DATABASE_URL`은 수집 스키마가 준비된 테스트 Primary로 지정하고
   Discord 서버와 같은 네트워크 네임스페이스에서 마지막 명령을 실행합니다.

~~~sh
python -m collector gmail-oauth --mcp --company ticketz-test --connection direct-gmail
python -m collector notion-oauth --mcp --company ticketz-test --connection direct-notion-voc
python -m collector mcp --once --mcp-config /config/mcp-sources.json
~~~

`CaptureStore`는 읽기·쓰기가 가능한 연결에서 회사·채널·연결·스트림별 체크포인트를 관리합니다.
`save_page`는 큐 기록과 해당 체크포인트 변경을 같은 트랜잭션으로 처리합니다.
`--once`에서 연결 하나가 실패해도 나머지 연결을 시도하고 실패 종료 코드를 반환합니다.

### #316 격리 PostgreSQL 검증 결과

승인된 테스트 계정에서 최초 수집 후 채널별 문의를 한 건씩 추가했습니다.
새 프로세스에서 증분 조회를 반복하고 별도 롤백 트랜잭션에서 전체 범위를 재조회했습니다.

| 채널 | 최초 | 신규 | 최종 | 재시작 중복 | 전체 재조회 중복 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Gmail | 5 | 1 | 6 | 0 | 0 |
| Discord | 4 | 1 | 5 | 0 | 0 |
| Notion | 3 | 1 | 4 | 0 | 0 |
| 합계 | 12 | 3 | 15 | 0 | 0 |

- 15건의 원본 JSON, ID, 본문, 발신자, 대화 ID와 시각을 대조했습니다. Gmail 신규 메일은 스팸함에서 수동 이동 후 수집됐습니다.
- 임시 Gmail 인증 파일 오류 시 다른 두 연결이 처리됐고 저장 오류 시 큐와 체크포인트가 함께 롤백됐습니다.
  읽기 전용 세션 거부와 Notion 중간 페이지 실패도 확인했습니다.
- 모의 CUSTOMER_MCP 서버에서 네 스트림을 두 번 조회해 큐 4건과 체크포인트 4개를 확인했습니다.
  테스트 DB와 컨테이너는 검증 후 제거했습니다. 구독·장애 자동 복구와 Replica 전환은 검증 범위에서 제외했습니다.
- 오프라인 회귀 테스트는 의존성이 설치된 환경의 `src`에서 `python -m unittest collector.test_collection collector.test_mcp`로 실행합니다.

### 공통 수집 설정

활성 연결을 .local/collector/mcp/mcp-sources.json에 등록합니다. 예를 들어 다음은 자체 MCP 서버의 공통 문의 형식을 사용하는 설정입니다. 아래 Tool과 응답 경로는 예시이며 실제 공급자 설정은 계정에서 노출된 스키마에 맞춥니다.

~~~json
[
  {
    "company": "example",
    "connection": "customer-support",
    "connection_type": "CUSTOMER_MCP",
    "stream": "inquiries",
    "endpoint": "https://support.example.test/mcp",
    "tool": "list_voc",
    "fields": {
      "id": "external_id",
      "body": "message",
      "sender": "customer.id",
      "title": "subject",
      "occurred_at": "created_at"
    },
    "items_path": "data.items",
    "next_cursor_path": "data.next_cursor",
    "has_more_path": "data.has_more",
    "cursor_argument": "cursor",
    "mapping_version": "1",
    "token_file": "/config/mcp-token"
  }
]
~~~

- 응답은 structuredContent의 JSON 객체 또는 하나의 JSON 텍스트 블록을 받습니다. 목록·필드·커서는 점으로 구분한 경로로 지정합니다. 응답 포맷이나 페이지 처리 계약이 다른 계정은 먼저 MCP Tool 응답을 확인합니다.
- Tool 호출은 설정한 이름과 서버 입력 스키마로 제한합니다. 재시작 후에도 쓸 수 있는 증분 커서가 있는 Tool에만 cursor_argument를 지정합니다. 커서 없는 스냅샷은 최대 500건의 단일 응답을 사용합니다.
- 티켓 자동 접수에는 public.channel의 mcp 채널, voc.ticket_source_connection의 회사·연결·스트림 라우트, auto_customer_start_at 설정이 필요합니다.

#### Ticketz의 MCP Host 역할

Ticketz 애플리케이션이 Host이고 Collector가 연결 설정, 권한 범위, Client 생성과 종료, 조회 및 저장을 담당합니다. Host는 별도로 배포하는 서버가 아닙니다. 아래 화살표는 호출 흐름과 저장 경로입니다.

~~~mermaid
flowchart LR
    subgraph Host["Ticketz · MCP Host"]
        H["Collector · 회사와 연결별 그룹"]
        C1["MCP Client · 직접 연결"]
        C2["Custom MCP Client · 고객사 연결"]
        M["Connector · 인자와 응답 해석"]
        V["원본 보존 및 필드 검증"]
        H --> C1
        H --> C2
        C1 --> M
        C2 --> M
        M --> V
    end
    C1 <-->|DIRECT| S1["채널 MCP Server"]
    C2 <-->|CUSTOMER_MCP| S2["Customer MCP Server"]
    V -->|한 트랜잭션| Q[("PostgreSQL 수집 큐 + 체크포인트")]
    Q --> W["기존 DB Worker 및 표준화 파이프라인"]
~~~

- `mcp_source.py`의 `groups_for`와 `sync_group`이 한 주기에 회사·연결별로 하나의 Client를 만들고 한 서버에 연결합니다. 같은 연결의 여러 스트림은 세션을 공유하고 커서는 각각 저장합니다. 8개 공급자 프로필은 항상 실행 중인 인스턴스 수를 뜻하지 않습니다.
- `mcp_client.py`는 SDK 통신과 설정된 Tool 탐색·입력 검증을 담당합니다. `mcp_connector.py`의 `Connector`는 조회 인자 구성, 페이지 해석, 이벤트 변환을 담당합니다. `connector_for`에서 계약에 맞는 구현을 선택합니다. 일반 서버는 불투명 커서를 그대로 전달합니다. #311 모의 서버에만 `CustomerMockConnector`의 채널별 커서 검사와 `get_cursor` 사전 조회를 적용합니다.
- `sync_source`는 한 페이지 전체를 검증한 후 `CaptureStore.save_page`로 큐와 커서를 함께 저장합니다. 이 단계의 성공은 티켓 생성 완료를 뜻하지 않습니다. 구독·장애 복구(#314), 실제 공급자 연결(#316), Agent는 별도 범위입니다.

#### 연결 경로 선택

| connection_type | 접속 대상 | 설정 |
| --- | --- | --- |
| DIRECT | 채널 자체 MCP 또는 운영자가 승인한 채널용 MCP | provider 필수. 기본 URL이 없으면 endpoint 지정. 외부 모의 계약은 [직접 연결 예시](mcp-direct.example.json) 참고 |
| CUSTOMER_MCP | 고객사의 통합 MCP | 운영 연결은 endpoint 필수. Tool과 인자를 고객사 계약에 맞게 등록 |

연결 설정은 운영자가 관리합니다. 같은 company와 connection을 가진 스트림은 한 폴링 주기 동안 한 세션을 공유합니다. 인증 파일과 URL이 달라지면 별도 connection을 사용합니다. 체크포인트 키는 회사·mcp·연결·스트림입니다. 연결 유형을 변경할 때 기존 체크포인트를 재사용하지 않도록 새 연결 ID를 지정하세요. 서로 다른 연결 간 중복 제거는 수행하지 않으므로 같은 원본에는 한 경로만 활성화하세요.

기존 설정에서 유형이 생략되면 모의 설정 또는 provider가 없는 설정은 CUSTOMER_MCP, 나머지는 DIRECT입니다. 새 설정에는 유형을 명시하세요. 운영 DIRECT는 provider만으로 수집할 수 없으며 조회 Tool 이름, 인자, 필드와 페이지 계약이 필요합니다. 원본 레코드는 raw에 유지하고 context에 연결 유형과 매핑 결과를 기록합니다. Agent 없이 설정이 수집 계획을 결정합니다.

#### 인증

사전 발급된 Bearer 파일(token_file) 또는 승인 완료된 OAuth 파일(oauth_file) 중 하나를 지정합니다. 모의 환경에서는 인증 파일을 허용하지 않습니다. 운영자는 신뢰하는 HTTPS 주소만 등록하고 연결별로 인증 파일을 분리하세요. 일반 토큰은 매 주기 다시 읽습니다. 최초 로그인과 공급자별 동의 화면은 별도입니다.

OAuth 갱신은 표준 refresh_token 폼과 공개 클라이언트 또는 client_secret_post를 사용하는 서버에 한정합니다. Compose에서 .local/collector/mcp-oauth를 /oauth로 마운트합니다. 저장소 밖의 보호된 전용 파일을 사용할 때는 마운트를 조정하세요. 파일별로 한 수집 프로세스만 쓰도록 하고 교체 쓰기 권한을 부여하세요. JSON 필드는 company, connection, endpoint(해당 MCP 주소와 일치), token_url, client_id, refresh_token, 선택 client_secret, access_token, expires_at(Unix 초)입니다. 만료 60초 전부터 갱신하며 응답의 Bearer 토큰과 정수 expires_in 및 회전된 refresh_token을 함께 저장합니다. 초기 승인이 취소되면 재인증이 필요합니다.

#### 로컬 직접 연결 검증

별도 모의 외부 채널 서버가 필요합니다. 127.0.0.1:8788에서 /gmail/mcp의 search_mail, /discord/mcp의 read_messages, /notion/mcp의 list_feedback을 호출합니다. 로컬 모의 계약이며 실제 공급자 Tool 이름과 구분합니다. 응답 필드는 mcp_profiles.py의 DIRECT_MOCKS를 참고하세요.

~~~powershell
$env:PYTHONPATH = "src"
python -m collector mcp --mcp-config src/collector/mcp-direct.example.json --once
~~~

#### #311 고객사 모의 서버 검증

[서버 실행 안내](../../tools/mock-customer-voc/README.md)에 따라 데이터를 준비하고 서버를 시작하기 전에 서버 터미널에서 `$env:MOCK_VOC_MODE = "website"` 또는 `"legacy"` 중 하나를 지정합니다. 모드 전환 시 서버를 재시작합니다. 두 모드의 주소는 동일한 `http://127.0.0.1:8787/mcp`입니다. 서버 실행에 필요한 MOCK_VOC_API_KEY는 REST 전용이며 모의 MCP에는 보내지 않습니다.

| 모드 | Collector 설정 | 첫 수집과 재실행 |
| --- | --- | --- |
| website | [ticketz-website.json](../../tools/mock-customer-voc/ticketz-website.json) | 홈페이지 3건 → website:3 → 재실행 추가 0건 |
| legacy | [ticketz-sources.json](../../tools/mock-customer-voc/ticketz-sources.json) | 기존 Gmail·Discord·Notion 각 50건 → 각 채널의 마지막 위치 50 |

홈페이지는 CUSTOMER_MCP에서만 허용하며 `customer-website` 연결과 `website` 스트림을 사용합니다. 현재 모의 서버에서는 두 모드를 동시에 활성화할 수 없습니다. 발신자가 없는 합성 데이터는 매핑 결과에만 모의 발신자를 기록하고 원본에는 추가하지 않습니다.

서버와 Collector는 같은 호스트에서 실행합니다. 별도 Collector 터미널에서 SDK가 설치된 환경과 초기화한 개발용 PostgreSQL의 DATABASE_URL을 사용하세요. 아래 두 명령 중 실행 중인 서버에 맞는 명령만 선택하세요.

~~~powershell
$env:PYTHONPATH = "src"
# website
python -m collector mcp --mcp-config tools/mock-customer-voc/ticketz-website.json --once
# legacy
python -m collector mcp --mcp-config tools/mock-customer-voc/ticketz-sources.json --once
~~~

`--once`는 스트림당 최대 10페이지를 처리합니다. 기본 페이지 크기가 2인 legacy 모드에서는 빈 큐 기준 3회 실행 시 누적 60 → 120 → 150건이며 4회째 추가 0건입니다. 홈페이지는 첫 실행 후 동일 설정으로 재실행해 건수가 유지되는지 확인합니다. 임시 모의 DB에 website-004 한 건을 추가하면 다음 실행에서 해당 한 건만 저장되고 커서는 website:4가 됩니다.

~~~sql
SELECT connection_id, count(*) FROM voc.capture_outbox
WHERE company_id = 'mock-customer' AND channel = 'mcp'
GROUP BY connection_id;

SELECT connection_id, scope_id, position FROM voc.collector_checkpoint
WHERE company_id = 'mock-customer' AND channel = 'mcp';
~~~

실제 운영 서버 설정을 등록한 경우 Collector/Flink 이미지와 DB 스키마가 갱신된 환경에서 명시적으로 가동합니다.

~~~bash
docker compose --profile mcp up -d --build mcp db-worker taskmanager
docker compose logs -f mcp
~~~

## #314 하이브리드 수집 운영

기존 `python -m collector mcp --mcp-config /config/mcp-sources.json`을 사용합니다.
`--once`는 최초 조회만 수행합니다. 동일한 원본은 DIRECT와 CUSTOMER_MCP 중 한 경로에만 지정합니다.
한 스트림의 실행 주체는 한 프로세스로 제한합니다. 여러 수집기를 동시에 띄우면 조회가 중복될 수 있습니다.

- 연결별 Client와 스트림별 직렬 실행 작업을 둡니다. 알림은 조회를 깨우며 본문과 커서를 전달하지 않습니다.
  구독 승인 후 첫 조회를 수행하고, 조회 중 여러 알림이 도착하면 한 번 더 확인합니다.
- `MCP_CONCURRENCY=8`은 상시 수집의 동시 Tool 요청 수입니다. 페이지 사이와 DB 저장 중에는 자리를 반환합니다.
  한 연결의 전송 장애는 해당 세션 전체의 재접속을 유발할 수 있습니다.
- `MCP_GMAIL_SECONDS=600`은 DIRECT Gmail의 조회 완료 후 다음 조회까지의 대기 시간입니다.
  Gmail 전용 연결은 증분 조회로 통신 상태를 확인하며 별도 헬스체크 요청을 보내지 않습니다.
  기존 중첩 조회를 유지하고 `MCP_GMAIL_REPAIR_MINUTES=60` 범위를 별도로 대조합니다. Pub/Sub를 사용하지 않습니다.
- `MCP_POLL_SECONDS=60`은 나머지 구독 불가 스트림의 기본값입니다. `MCP_RECONCILE_SECONDS=1800`마다
  누락을 대조합니다. 별도 일일 검사는 없습니다. 소스 JSON에 양의 정수
  `poll_seconds`, `reconcile_seconds`를 지정하여 개별 조정할 수 있습니다.
- `MCP_HEARTBEAT_SECONDS=10`, `MCP_HEARTBEAT_TIMEOUT=8`. 구독·장주기 연결은 tools/list로 통신을
  확인합니다. 단주기 폴링과 Gmail 전용 세션은 조회 결과를 활용합니다. Gmail은 폴링 주기로 인증 변경을 검사합니다. OAuth 갱신 시 재접속합니다.
  통신 성공이 구독 전달이나 DB 저장 성공을 보장하지 않습니다.
- MCP 2026-07-28의 subscriptions/listen과 Resource 목록, 승인 URI를 확인합니다.
  고객사에서 문의 리소스를 제공한다면 해당 스트림의 `change_uri`를 지정합니다. 모의 고객사와
  Ticketz Discord는 URI가 내장되어 있습니다. 구독 미지원 또는 해제 시 Polling으로 보완합니다.
- 통신 실패 시 1·2·4·8·16·32·60초 상한과 0~20% 무작위 단축을 적용합니다.
  HTTP 429 응답에 숫자 Retry-After가 노출되면 해당 값을 따릅니다. 401·403이나 재인증 요구는
  권한을 점검합니다. DB 오류 시 쓰기 연결을 복구하고 마지막 커밋을 다시 읽습니다.
- 운영 로그에서 company/connection/stream별 subscribed, changed, heartbeat_ok(6회 중 1회),
  subscription_fallback, disconnected, sync_failed, sync_complete, reconciled, audit_failed를 확인합니다.
  tool_requests는 도구 탐색과 호출 횟수입니다. count는 조회 처리 건수이며 최종 티켓 수와 다릅니다.
  contract_or_cursor 오류는 원본 보존 기간, 커서와 응답 형식을 확인합니다. 체크포인트를 임의로 삭제하지 않습니다.
### 정합성 대조와 복구 (#314)

배포 전에 기존 DB에 `capture_schema.sql`의 `voc.collection_audit` 생성을 적용하고 수집기 계정의
조회·삽입·갱신 권한을 확인합니다. 새 이미지에는 `mcp_audit.py`가 포함됩니다. 이미 지정한 환경변수와
소스별 설정은 새 기본값보다 우선합니다. 기존 API 수집기와 `--once`에는 주기 설정을 적용하지 않습니다.

- 정상 수집은 `collector_checkpoint`를 전진시킵니다. 별도 검증은 원본 ID와 `capture_outbox`를 대조하고
  누락분을 저장한 뒤 `collection_audit`에 진행 위치를 남깁니다. 그 사이에 중단되면 같은 구간을 다시
  읽고 이벤트 ID로 중복을 막습니다. 한 스트림에는 하나의 수집기만 실행합니다.
- 기본 30분마다 최근 구간과 과거 한 조각을 검증합니다. 최근 구간은 직전 성공 위치에 겹침을 적용합니다.
  진행 중인 과거 순환의 종료점은 고정하고 도달하면 다음 회차부터 다시 시작합니다. 첫 실행은 주기만큼
  대기하며 작업 시간과 공급자 지연만큼 다음 실행이 늦어질 수 있습니다. 재연결은 진행 중인 마감 시각을
  유지하며 프로세스 재시작 시 저장된 검증 위치를 읽습니다.
- 고객사 모의 서버는 최근 100개 위치를 겹쳐 조회하고 과거는 처음부터 순환합니다. 한 구간당 최대
  10페이지, 페이지당 최대 100개입니다. 새 서버는 ID만 비교하고 누락 ID의 본문만 묶어 읽습니다.
  이전 서버는 기존 페이지 응답을 이용합니다. 숫자 오프셋 연산은 추가 전용 모의 계약에만 적용합니다.
- DIRECT Discord는 원본 메시지 순서를 이용합니다. 팀 폼은 #406의 최초 접수 및 변경 스레드 우선
  처리를 유지하고 활성 스레드의 후속 메시지를 최초 메시지 다음부터 대조합니다. 최근 겹침은 1시간입니다.
  삭제된 스레드와 이미 원본이 사라진 문의의 재구성은 보장하지 않습니다.
- Gmail은 수신 시각 기준으로 최근 최소 60분을 겹쳐 조회합니다. 과거는 최신 시각에서 역순으로
  이동하며 첫 범위 폭은 24시간입니다. 검색 결과가 많으면 본문 조회 전에 폭을 절반씩 줄이고,
  빈 범위는 폭을 늘립니다. 페이지 토큰은 개별 검색에서만 사용합니다. 이 작업도 동일한 30분 주기입니다.
- Notion은 승인된 View에서만 유효한 페이지 토큰을 사용합니다. 완전한 보기를 읽은 후에만 스냅샷을
  저장하므로 같은 스트림의 조회를 직렬화합니다. 기존 페이지 수정은 집계만 합니다.
- 동시 요청 기본 상한 8개 안에서 대조용 요청은 전체 한 번에 1개만 실행합니다. 상한을 1로 설정하면
  실행 중인 하나의 API 응답을 기다릴 수 있습니다. DB 처리 중에는 요청 슬롯을 점유하지 않습니다.
- `audit_range`와 `audit_range_failed`의 범위는 모의 오프셋 또는 초 단위 시각입니다.
  `partial`은 다음 조각 대기, `complete`는 해당 구간 완료, `retry`는 같은 구간 재시도,
  `unknown`은 원본 범위 확인 불가입니다. 임의 커서의 과거 조회 계약이 없으면
  `historical_range_unavailable`과 `unknown..unknown`을 남깁니다. `capture_issue`는 이전 실패 기록도
  보존합니다. 공급자의 보존 기간, 권한, 남은 원본을 확인한 뒤 재검증하고 운영 커서를 임의 수정하지 않습니다.

아래 조회로 원문이나 커서를 노출하지 않고 검증 상태와 과거 실패 구간을 확인합니다.

```sql
SELECT channel, lane, status, count(*), min(last_success_at), max(updated_at)
FROM voc.collection_audit GROUP BY channel, lane, status;
SELECT channel, reason, reference, recorded_at FROM voc.capture_issue
WHERE reason LIKE 'audit\_%' OR reason = 'historical_range_unavailable'
ORDER BY recorded_at DESC LIMIT 20;
```

### Discord Gateway 사용

기존 Discord DIRECT의 봇과 일반 채널을 사용합니다. View Channel, Read Message History 및 본문 접근
권한(Message Content Intent)을 확인합니다. 봇을 추가로 생성할 필요는 없습니다.
Discord MCP 서버 프로세스에만 `DISCORD_MCP_GATEWAY=1`을 설정한 후 기존 서버 실행 명령을 사용합니다.
수집기가 서버와 같은 네트워크 네임스페이스에서 127.0.0.1:18767에 접근해야 합니다. Gateway가
끊기면 10초마다 조회 신호를 보냅니다. 임시 연결 장애는 discord.py가 재접속합니다.
봇 토큰 오류나 장기 중단은 서버 로그 확인 후 원인을 고치고 재시작합니다.
환경 변수를 제거하고 서버와 수집기를 재시작하면 기존 조회 방식으로 복귀합니다.

### Notion Webhook 선택 설정

기본은 비활성이고 공개 포트가 없습니다. 설정 파일 오류나 바인딩 실패 시 notion_hook_disabled를 기록하고 폴링으로 수집합니다. 공개 수신 금지 환경에서는 이 단계를 생략하고 Snapshot 조회를 유지합니다.
Webhook은 Notion의 별도 연결 설정과 접근 권한이 필요합니다. 기존 MCP OAuth만으로 등록되지는 않습니다.

1. 사내 승인된 TLS 프록시에서 정확한 POST /hooks/notion/<route> 하나만 18768로 전달합니다.
   route는 무작위 영숫자 32자 이상으로 생성합니다. 접근 로그에서 경로·서명·본문을 제외하고 요청 빈도,
   시간과 본문(64 KiB)을 제한합니다. 원문 바이트와 X-Notion-Signature를 보존합니다.
   기본 바인딩은 127.0.0.1이며 Compose에서 포트를 게시하지 않습니다. 별도 프록시 컨테이너를 쓴다면
   격리 네트워크에서만 MCP_HOOK_BIND를 변경합니다. 수집기나 DB를 직접 공개하지 않습니다.
2. .local/collector/mcp/hooks.json에 아래 형식으로 저장합니다. secret_file은 다른 OAuth 파일과 분리하고
   부모 디렉터리에 수집기와 관리자만 접근하도록 설정합니다. Compose에서 MCP_NOTION_HOOKS=/config/hooks.json
   으로 시작합니다. 기존 소스의 company, connection, stream 값을 일치시킵니다.

```json
[{
  "company": "ticketz-test", "connection": "direct-notion-voc", "stream": "voc-collection",
  "route": "REPLACEWITHRANDOMALPHANUMERICROUTE",
  "enrollment": true,
  "secret_file": "/oauth/notion-webhook-key",
  "workspace_id": "<workspace ID>", "subscription_id": "<subscription ID>"
}]
```

3. 등록 모드는 시작 후 10분 동안만 최초 확인 토큰을 secret_file.pending에 저장합니다.
   Notion 연결의 Webhooks에서 HTTPS 주소를 등록하고 관리자만 해당 파일을 읽어 Notion의 Verify 절차를 진행합니다.
   검증 실패 시 파일을 승인하지 않습니다. 검증 후 실제 workspace_id와 subscription_id를 확인하고
   pending 파일을 secret_file로 옮겨 권한을 제한합니다. enrollment를 false로 바꾸고 재시작합니다.
4. page.created, page.properties_updated, page.content_updated 등 필요한 이벤트만 선택합니다.
   HMAC-SHA256, 워크스페이스 및 구독 ID가 일치하는 알림만 승인된 보기를 다시 읽습니다.
   최근 이벤트 ID 4096개를 메모리에서 중복 제거합니다. 재시작 후에는 DB 중복 방지가 적용됩니다.
   비활성화하려면 프록시 경로와 Notion 구독을 해제하고 MCP_NOTION_HOOKS를 비워 재시작합니다.

## MCP 매핑 제안 사전 검증 (#324)

최초 연결 또는 응답 형식 변경 때 [매핑 예시](mcp-mapping.example.json)와 같은 JSON 한 건을 검사합니다.
Ticketz 운영자가 승인한 조회 Tool 하나와 기존 Source 하나를 묶어 `ToolPolicy`를 만듭니다.
후보마다 별도 정책을 사용합니다. Tool 이름이 같아도 회사, 연결, 서버, 스트림 또는 설정이 다르면 거부합니다.
설명은 후보 선정용이며 읽기 힌트나 설명만으로 권한을 부여하지 않습니다.
승인 Schema와 현재 Schema는 Ticketz가 확보한 사본을 사용합니다. 제안자가 정책, Schema, 정답을 공급하면 안 됩니다.

`src`에서 합성 예시를 실행합니다. `website()`는 테스트용 기존 설정과 승인 정책, 제안 JSON,
[합성 응답 및 정답](fixtures/mcp_mapping/)을 읽습니다. 운영 인증 파일을 읽지 않습니다.

```python
from collector.mcp_mapping import dry_run
from collector.test_mcp_mapping import website

source, policy, proposal, sample, expected = website()
result = dry_run(source, policy, proposal, sample, schema=policy.input_schema, expected=expected)
print(result.status, result.reason, result.count)  # VALID matched 1
```

- 입력은 UTF-8 기준 최대 32 KiB, 깊이 12 이하입니다. 중복 키와 미등록 설정은 거부합니다.
  허용 키는 tool, arguments, fields, items_path, next_cursor_path, has_more_path, cursor_argument입니다.
  경로는 점으로 분리한 속성명만 읽습니다. 배열 인덱스와 표현식 실행은 지원하지 않습니다.
  기존 Connector와 같이 점이 포함된 실제 키가 중첩 경로보다 우선합니다.
- arguments는 중첩 값까지 고정합니다. 일반 계약에서 운영자가 max_limit을 지정한 경우에만
  정수 limit을 1부터 해당 상한까지 제안할 수 있습니다. 현재 Schema와 다음 호출의 커서 인자도 검사합니다.
  변경된 Schema는 새 승인 전까지 거부합니다. Schema 검사는 오프라인에서 수행합니다.
- VALID는 합성 페이지와 정답의 원본 ID, 발신자, mapped 전체가 일치한 상태입니다.
  result.candidate로 복사된 Source를 얻습니다. 기존 설정을 덮어쓰거나 자동 실행하지 않습니다.
  INVALID는 계약 위반 또는 정답 불일치입니다. REVIEW_REQUIRED는 정답 부재 또는 식별자·페이지 경로
  변경입니다. 두 경우 모두 후보를 반환하지 않습니다. 로그에는 상태, 사유, 건수만 남깁니다.
- 한 페이지에 1~500건을 사용하며 각 매핑 경로가 적어도 한 번 나타나야 합니다.
  한 페이지의 결과만으로 모든 업무 의미, 페이지 간 누락, 실서버 권한이나 DB 라우팅을 보장할 수 없습니다.
  실제 사용 전 승인된 설정과 현재 Schema를 다시 확인합니다. 버전은 Ticketz가 관리하며
  mapping_version만 바꿔도 기존 event_id가 변경되거나 Bronze·Silver가 자동 재처리되지는 않습니다.
- Gmail 스레드, Discord, Notion View, 모의 고객사 계약은 고정합니다. Gmail의 상세 응답과
  Notion의 View 응답은 기존 파서로 검사합니다. Gmail 검색과 필터링, Notion 전체 Snapshot,
  #314 복구는 기존 수집기가 담당합니다. #374의 gmail_legacy_mailbox 및 Discord 문의 폼은
  일반 매핑 적용을 차단하고 기존 gmail 및 discord 이벤트 경로를 유지합니다.

### 회귀 및 격리 DB 검증

저장소 루트에서 다음 명령을 사용합니다. 통합 테스트에는 Docker Compose와 현재 소스로 빌드한
수집기 및 Flink 이미지, pgvector/pgvector:pg16이 필요합니다. 별도 이미지 태그를 쓰면
MAPPING_WORKER_IMAGE와 MAPPING_FLINK_IMAGE로 지정합니다.

```sh
docker build -f src/collector/Dockerfile -t encore-voc-collector:local src
docker build -t encore-voc-flink:local src/collector/flink
cd src
python -m unittest collector.test_collection collector.test_mcp collector.test_mcp_recovery collector.test_mcp_mapping infra.channel_probe.test_probe
python collector/test_mcp_mapping_integration.py
```

통합 테스트는 임시 암호와 외부 포트가 없는 내부 네트워크를 사용합니다. 새 DB에 기존 SQL을 적용하고
합성 홈페이지 라우트를 등록합니다. MCP 응답만 모의 객체로 공급하며 기존 sync_source, CaptureStore,
DB Worker, Flink PostgresQueueJob, Silver v4와 티켓 생성 트리거를 실행합니다.
테스트 종료 시 해당 Compose 프로젝트와 볼륨을 정리합니다.

| 합성 입력 | Bronze | Silver | 고객 | 티켓 | 문의 메시지 | 생성 오류 |
|---|---:|---:|---:|---:|---:|---:|
| Dry Run | 0 | 0 | 0 | 0 | 0 | 0 |
| VOC-001 최초 | 1 | 1 | 1 | 1 | 1 | 0 |
| VOC-001 재수집 | 1 | 1 | 1 | 1 | 1 | 0 |
| VOC-002 추가 | 2 | 2 | 1 | 2 | 2 | 0 |

위 수치는 합성 홈페이지 통합 검증 결과입니다. 실제 모델 성능이나 실채널 적재 결과로 해석하지 않습니다.

### 운영 Discord 장애 알림 (선택)

팀의 장애 알림 전용 채널에서 만든 Discord 수신 Webhook URL 한 줄을
Git에서 제외된 .local/collector/mcp/discord-alert-url 파일에 저장하고 파일 접근을 제한합니다.
Compose 환경에 MCP_DISCORD_ALERT_WEBHOOK_FILE=/config/discord-alert-url 을 설정한 뒤
mcp 서비스를 다시 만듭니다. 운영 배포에서는 같은 환경변수에 마운트한 Secret 파일 경로를 지정합니다.
URL을 설정 JSON, 로그, 이슈에 적지 않습니다. 기존 봇 토큰과 Notion 수신 설정은 그대로 둡니다.

- 상시 수집에서 연결 장애는 회사·연결별, 구독 실패는 스트림별 최초 한 번 알립니다.
  연결은 정상 조회 성공 후, 구독은 재등록 승인 후 각각 복구 메시지를 보냅니다.
  기본 폴링, 정상 토큰 교체와 단발 실행은 알리지 않습니다.
- 내부 Notion 웹훅이나 Discord Gateway 자체의 전달 누락은 MCP 연결 상태와 별개입니다.
  알림은 수집기에서 감지한 MCP 연결 및 구독 오류만 다룹니다.
- 전송은 별도 비동기 작업입니다. 네트워크 오류와 서버 오류는 최대 60초 간격으로 재시도합니다.
  HTTP 429는 Retry-After를 따르고 다른 4xx는 상태 코드만 기록하고 건너뜁니다.
  메모리 대기열(256건)과 장애 상태는 프로세스별이며 재시작 시 사라집니다.
  수집기 전체 중단이나 장기 통신 장애 감시에는 외부 모니터링이 필요합니다.

## #403 설정 → 채널에서 수집 제어

- #451 Gmail의 명시적 할당량 오류는 ‘할당량 초과’, 원인이 불명확한 HTTP 429는 ‘호출 제한’으로 표시한다.
  둘 다 켜짐을 유지하며 기본 폴링 간격 600초와 서버의 재시도 요청을 고려한다. 수동 OFF는 대기를 취소한다.
- #450 Notion 폼의 답변으로 등록된 스레드의 후속 메일은 해당 고객사·메일함의 Gmail 스위치를 따른다.
  Notion OFF만으로 이미 등록된 스레드의 메일 수집이 중단되지는 않는다. Gmail OFF는 재문의도 중지한다.
  Gmail 수집 계정에는 voc.notion_gmail_thread 조회 권한이 필요하다.

사전 구성된 Gmail·Discord·Notion을 기술 관리자 권한(`can_manage_channels`)으로 제어한다.
토큰·원본 URL을 웹에 전달하지 않는다. 화면은 3초마다 GET `/api/settings/channels/`을 조회한다.
POST `/api/settings/channels/<id>/`에는 CSRF 토큰, `enabled=true|false`, 조회한 `revision`이 필요하다.
이미 같은 값이면 성공한다. 오래된 버전으로 상태를 바꾸거나 수집기 응답이 끊긴 상태에서 시작하면
409가 반환된다. 새로 조회한 상태를 확인한 뒤 다시 요청한다.

### 채널 화면에서 스위치가 보이지 않을 때

- Gmail·Discord·Notion에 ‘수집 연결 미등록’이 표시되면 웹 계정에서 볼 수 있는 제어 행이 없는 상태다.
  기존 수집기가 동작 중일 수도 있으므로 이 표시만으로 수집 중지를 판단하지 않는다.
- 운영자는 수집기 이미지에 `collector.mcp_control`이 포함되는지, 실행 중인 프로세스가 제어 루프를
  사용하는지, `voc.mcp_stream`에 등록한 행과 고객사 매핑이 일치하는지 순서대로 확인한다.
  제어 행 수동 삽입으로 스위치를 노출하지 않는다. 변경을 읽는 수집기가 있어야 한다.
- 등록된 연결의 활성화는 수집 시작 요청이다. ‘수집 중’으로 바뀌는지 확인한다.
  중지 요청 후 ‘비활성’이 되면 해당 스트림의 조회가 멈춘다. 공유 세션은 다른 스트림을 위해 유지될 수 있다.

### #403 검증 기록

| 검증 환경 | 확인한 결과 |
| --- | --- |
| 실계정 읽기 및 일회용 DB | 공식 Gmail MCP의 VOC 메일 1건, Discord 일반 채널 10건, Notion 보기 5건을 각각 수집했다. 중지 중 신호를 보내도 호출·체크포인트 변화가 없었고 재개 후 표본 ID 중복·누락이 없었다. |
| 모의 MCP 및 격리 DB | Gmail 할당량 대기 중 중지, 등록된 재문의의 재개 후 저장, 공유 세션 격리, Discord 폼 중지와 답글 경로를 검증했다. |
| 배포 후보 이미지 격리 검증 | `5822af1` 이미지로 제한된 채널별 DB 계정과 모의 MCP를 사용했다. 관리자 인증만 대체한 Django 제어 함수로 순차 중지·재개 및 중복 요청을 검사했다. 중지 중에는 해당 체크포인트가 고정되고 다른 채널은 계속 수집했다. 전체 OFF에서 재시작한 뒤 설정을 유지했고 재개 후 Gmail 5건, Discord 6건, Notion 5건의 원본 ID가 누락·중복 없이 일치했다. |
| 운영 전환 확인 (2026-12-30) | Notion → Gmail → Discord 순서로 이미지 교체 후 각각 동기화 또는 구독·조회 성공을 확인했다. 세 스트림 모두 수집 중이며 운영 DB를 사용하는 관리자 템플릿에서 세 스위치가 ON으로 렌더링됐다. 운영 중지나 테스트 문의 생성은 하지 않았다. |
| 별도 실계정 검증 필요 | 운영과 분리된 원본에서 중지 중 신규 문의를 만든 뒤 재개하여 원본 ID를 대조한다. Discord 최초 폼 거절과 재제출, 기존 스레드 답글 보정, Notion 답변 이후 Gmail 재문의의 원본 티켓 연결도 확인한다. |

### 최초 배포와 전환

1. 기존 설정 파일과 DB의 연결 매핑, 체크포인트, 수집 중인 프로세스 목록을 대조한다.
   동일한 고객사·연결에 속한 스트림은 하나의 구성 파일에 모두 넣는다. 복제본은 같은 구성으로 실행한다.
   `voc.ticket_source_connection`의 외부 고객사와 연결, 채널이 맞아야 화면에 표시된다.
   일반 MCP는 mcp/connection/stream, 기존 Gmail은 gmail/mailbox/빈 문자열, 팀 폼은 discord/guild/parent를 쓴다.
2. 기존 스키마에 `capture_schema.sql`을 먼저 적용한다. 관리 화면 계정에는 `voc.mcp_stream` 조회 및
   enabled, revision, state 갱신 권한이 필요하다. 수집기는 조회·삽입·갱신과 세션 단위 PostgreSQL 연결이 필요하다.
   Discord 폼 서버 및 구 수집 경로도 행 잠금을 위한 조회·갱신 권한을 점검한다.
   #419의 capture_owner 소유권 인계와 승인 정책을 유지한다. UI 스위치는 소유권을 이전하지 않는다.
3. 구버전과 신버전 수집기가 같은 원본을 동시에 읽지 않도록 기존 작업을 정리한 후 교체한다.
   기존 Gmail 메일함은 gmail_legacy_mailbox를 반드시 명시하고 팀 Discord는 DISCORD_FORM_MCP=1로 전환한다.
   구 수집기는 이 매핑이 등록된 뒤에는 OFF 상태에서도 대신 수집하지 않는다.
4. 저장된 희망 상태가 최우선이다. 최초 등록 시 기존 MCP 체크포인트 또는 팀 폼 이력이 있거나
   K3s에서 별도로 승인된 연결은 시작한다. 그 외 새 제어 대상은 기본 OFF다.
   이력이 없는 기존 실행 대상만 모은 구성에 한해 최초 이관 시 MCP_NEW_STREAMS_ENABLED=1을 사용할 수 있다.
   설정 파일에서 삭제한 연결은 45초 후 응답 없음으로 표시되며 새로 시작할 수 없다.
5. 최초 코드·설정 파일 배포 후 스위치 전환에는 프로세스 재시작이 필요 없다. 1초 간격으로 상태를 확인한다.
   상태가 중지 중이면 완료를 기다린다. 다른 스트림이 실행 중인 공유 세션은 유지한다.
   중복 실행을 막기 위해 동일 연결이 실행 중이면 --once가 실패한다. 단발 실행은 기존 OFF를 지키고
   미등록 구성은 명시한 이번 실행에만 사용하며 스위치를 새로 만들지 않는다.

### 검증과 복구

- 외부와 분리된 일회용 PostgreSQL의 FORM_TEST_DSN을 지정한 뒤 src에서
  `python -m unittest collector.test_mcp_control collector.test_mcp_forms collector.test_mcp_recovery`를 실행한다.
  백엔드는 pgvector가 있는 일회용 VOC_TICKET_TEST_ADMIN_DSN으로
  `python manage.py test tests.test_tickets.TicketTests -k channel`을 실행한다.
- 각 연결을 켜고 원본 ID와 마지막 적재 시각을 확인한다. OFF가 확정되면 신규 문의 적재와 체크포인트
  이동이 없어야 한다. 이전에 커밋된 큐의 후속 처리와 기존 문의의 삭제 통지 처리는 계속된다.
  다시 켠 뒤 원본 ID로 누락·중복을 대조한다. 로컬 모의 MCP 검증과 실계정 검증을 별도로 기록한다.
- 재개 시 마지막 커밋 위치와 기존 보정 로직을 사용한다. 중지 기간 수집에 대한 고객사 동의와 보관 정책을
  전환 전에 확인한다. 삭제·권한 만료·보관 기간 경과, Notion 스냅샷 사이 변경 이력은 복구를 보장하지 않는다.
  중지 중 거절한 Discord 신규 폼은 저장되지 않으므로 다시 제출해야 한다.
- 롤백은 대상 OFF 확인 → 새 수집기 종료 → 기존 소유권·구성 복원 → 기존 수집기 하나만 시작 순서로 한다.
  구버전은 이 스위치를 무시하므로 중지 대상은 구 구성에서도 제외한다. 혼합 버전에서 기존 Gmail·폼 수집기로
  되돌릴 때는 수집기를 모두 멈춘 상태에서 대상 제어 행을 별도 백업 후 이관한다. 큐·체크포인트·티켓은 유지한다.
