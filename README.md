# MLO01-FINAL-3TEAM

- 팀명 : MLO01-FINAL-3TEAM
- 프로젝트 기간 : 26.11.13 \~ 27.01.07
- 프로젝트 주제 : VoC 분석 모델의 무중단 배포 및 실시간 모니터링 시스템
- 팀원 : 김민서, 신동엽, 안길찬, 이인건, 이형인

## 티켓 목록 실행

저장소 루트에서 수집기 설정과 Django 서명 키를 준비한다. 준비 명령은 기존 비밀번호·토큰·키를 재사용하며, 기존 설치에서 한 번 실행하면 필요한 Django 키를 추가한다. 새 환경은 [수집기 가이드](src/collector/README.md)에 따라 Gmail 인증도 진행한다.

```bash
python3 src/collector/prepare.py
docker compose build db-worker ticket-desk
docker compose up -d --no-build ticket-desk db-worker
```

브라우저에서 [전체 티켓](http://127.0.0.1:18082/tickets/) 또는 [내게 할당된 티켓](http://127.0.0.1:18082/tickets/?scope=mine)을 연다. Django가 로그인한 직원의 회사와 `ticket.read` 권한을 확인한 뒤 PostgreSQL 조회 결과를 HTML로 렌더링한다. 예전 화면 번호 북마크와 로컬 HTML 진입 링크도 지원한다.

사업자·직원·고객의 실제 매핑은 관리자가 등록한다. 등록한 수집 연결에서 `customer_inquiry`로 확인된 Silver 메시지가 들어오면 티켓번호와 첫 문의 메시지를 한 트랜잭션으로 생성한다. 수집 기록의 `message_kind`가 `unknown`이면 확인 전까지 업무 목록에서 대기한다. [회사·권한·채널 연결과 Silver 적재 가이드](src/collector/README.md)

새 로컬 DB에서 첫 직원을 등록하려면 회사와 도메인을 먼저 구성한다. 관리자가 아래 명령에 새 직원의 비밀번호를 입력하면 Argon2id 해시가 출력된다.

```bash
docker compose exec ticket-desk python -c "from getpass import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass('새 직원 비밀번호: ')))"
docker compose exec postgres psql -U voc -d voc
```

빈 DB에서는 psql에서 첫 회사와 산업 도메인을 등록한다. 기존 회사가 있다면 아래 INSERT를 건너뛰고 `SELECT company_id,name,email_domain FROM public.company;`로 소속 회사 UUID를 확인한다.

```sql
\set ON_ERROR_STOP on
\prompt '산업 도메인 이름: ' industry
\prompt '회사 이름: ' company_name
\prompt '회사 이메일 도메인(@ 제외): ' mail_domain
BEGIN;
INSERT INTO public.domain(name) VALUES (:'industry') RETURNING domain_id \gset
INSERT INTO public.company(name,email_domain,domain_id)
VALUES (:'company_name',lower(:'mail_domain'),:'domain_id') RETURNING company_id;
COMMIT;
```

다음 명령으로 첫 직원을 등록한다. 로그인 이메일은 등록한 회사의 이메일 도메인과 일치해야 한다. 기존 직원은 수집 가이드의 권한 부여 단계부터 진행한다.

```sql
\prompt '소속 회사 UUID: ' company_id
\prompt '회사 이메일: ' email
\prompt '직원 이름: ' staff_name
\prompt 'Argon2id 해시: ' password_hash
INSERT INTO public.staff_user(company_id,email,name,password_hash)
VALUES (:'company_id'::uuid,lower(:'email'),:'staff_name',:'password_hash');
```

## Django 화면과 소스 구조

| 위치 | 역할 |
| --- | --- |
| `src/backend/apps/accounts` | 로그인·로그아웃·직원 세션 |
| `src/backend/apps/preferences`, `assignment` | 신속답변·개인 화면·메신저·자동 배정 설정 |
| `src/backend/apps/tickets` | 티켓 목록·내 티켓·필터·상세·고객 대화 |
| `src/backend/apps/followup` | 티켓 추적·후속 연락·알림 이력 |
| `src/backend/apps/workspace`, `collaboration`, `analytics` | 업무 홈·받은 요청·VoC 분석의 시연 화면 |
| `src/backend/templates`, `src/backend/static` | 공통 레이아웃·탐색·정적 파일 |
| `src/collector`, `src/infra/channel_probe` | Discord·Gmail 수집, Flink 정제, PostgreSQL 적재 및 채널 점검 |

`src/workers/classification/`은 Silver에서 파생된 분류 작업을 처리하고, `src/ml/serving/`은 실제 모델 추론 API를 제공한다. 고정 응답 모델은 카나리 시연의 fixture에서 실행한다. [VoC 데이터 계약](src/contracts/README.md) · [Mac에서 Kubernetes 카나리 시연하기](src/infra/canary-demo/README.md)

### 유사 티켓 조회

기본 Compose에서는 `docker compose up -d --build ticket-desk db-worker`로 티켓 데스크, 임베딩 워커와 스키마를 준비한다. **워커가 실행되는 서버**의 `.local/ticket-models/active/`에 운영할 **KURE-v1** 또는 **Qwen3-Embedding-0.6B**의 완전한 SentenceTransformer 체크포인트를 둔다. 이 폴더 바로 아래에 `config.json`, `modules.json`, 토크나이저, 풀링 설정과 safetensors 가중치가 있어야 한다. 다른 저장 위치는 `VOC_TICKET_MODELS_DIR`로 상위 폴더를 지정한다. 자동 릴리스 환경의 기본 위치는 서버의 운영 디렉터리 아래 `.local/ticket-models/active/`다.

실행 중인 워커가 운영 폴더를 확인하고 새 문의를 우선 처리한 뒤 기존 티켓의 누락된 벡터도 채운다. 모델 변경 시에는 같은 상위 폴더에 완전한 체크포인트를 준비한 뒤 `active` 경로를 교체한다. 심볼릭 링크를 사용한다면 대상 파일도 컨테이너에 연결한 모델 폴더 안에서 읽을 수 있어야 한다. 서비스가 가중치와 설정을 식별해 같은 버전의 벡터끼리만 비교한다. 회사·도메인과 열람 권한 범위 안에서 현재 티켓보다 먼저 접수된 티켓을 코사인 유사도순으로 최대 5건 표시한다. 점수 하한은 없으며 검색 결과는 기존 상세의 **유사 티켓**을 펼쳐 확인한다. 조회 API는 `GET /api/tickets/{ticket_id}/similar`다.

Qdrant 청크 검색을 활성화하면 같은 유사 티켓 API와 상세 화면에서 해당 결과를 먼저 사용한다. 청크 검색에서 후보를 찾지 못하면 기존 티켓 벡터를 조회한다. 벡터 준비 중에 상세 화면을 열면 키워드가 일치하는 이전 티켓을 미리 볼 수 있다. [청크 검색 설정](src/contracts/qwen-dense-embeddings.md)

#### 상담사 질문·티켓·규정 임베딩

같은 Compose 네트워크의 웹과 적재 워커는 `http://ticket-embeddings:8080`에 JSON으로 POST한다. 워커 프로세스 하나가 같은 체크포인트를 한 번 로딩해 모든 요청에 사용한다.

| 작업 | 경로 또는 접수 방식 | 우선순위 | Qwen 입력 |
|---|---|---:|---|
| 상담사가 유사 티켓을 검색 | `/query` | 1 | 같은 문제와 조치가 필요한 티켓을 찾는 지시문 + 질문 |
| 상담사가 사내 규정을 검색 | `/v1/query/policy` | 1 | 답변의 근거가 되는 규정 조항을 찾는 v1 지시문 + 질문 |
| 신규·수정 티켓을 자동 벡터화 | DB 적재 워커 또는 `/v1/documents`에서 `document_type: "ticket"` | 2 | 접두어 없는 티켓 원문 |
| 사내 규정 조각을 벡터화 | `/v1/documents`에서 `document_type: "policy"` | 3 | 접두어 없는 조항 원문 |

시작한 추론은 끝까지 실행한다. 티켓 한 건 또는 문서 한 조각이 끝날 때마다 대기 중인 최상위 우선순위를 선택하며, 같은 순위는 접수 순서대로 처리한다. 여러 조각을 한 요청에 보내도 조각 사이에 질문을 처리한다. DB 적재 워커는 새 티켓이 커밋되면 알림을 받아 같은 대기열에 등록한다. 클라이언트의 6초 제한에는 실행 중인 조각과 앞선 질문을 기다리는 시간도 포함된다.

질문은 한 요청당 1건, 문서는 1~4건을 받는다. 아래 예시의 `revision`에는 `docker compose logs ticket-embeddings`에서 `Active embedding revision`으로 기록된 키 전체를 넣는다. 세 경로 모두 `model`, `revision`, `items[{id, vector}]`를 반환한다. 각 벡터는 1,024차원이며 L2 정규화된다. 입력 상한은 지시문·특수 토큰을 포함해 512토큰이다. 규정 질문의 전처리는 `/v1/query/policy` 경로에 고정하고 기존 티켓·문서 벡터의 리비전을 유지한다.

```json
{"model":"Qwen/Qwen3-Embedding-0.6B","revision":"<활성 모델 키>","mode":"query","items":[{"id":"q1","text":"미사용 이용권의 환불 기한은 며칠인가요?"}]}
```

```json
{"model":"Qwen/Qwen3-Embedding-0.6B","revision":"<활성 모델 키>","mode":"document","document_type":"ticket","items":[{"id":"T-42","text":"카드 대금이 두 번 청구됐습니다."}]}
```

```json
{"model":"Qwen/Qwen3-Embedding-0.6B","revision":"<활성 모델 키>","mode":"document","document_type":"policy","items":[{"id":"제2조","text":"미사용 이용권은 결제일로부터 7일 이내에 환불을 신청할 수 있다."}]}
```

문서 요청은 최상위 `document_type`이 필수이며 값은 `ticket` 또는 `policy`다. 이 값은 한 배치의 모든 항목에 적용되므로 두 종류를 보낼 때는 각각 요청한다. 문서 유형을 누락하거나 다른 값을 보내거나 질문 요청에 이 필드를 넣으면 HTTP 400을 반환한다.

기존 티켓 데스크의 단건 형식 `{"model":"<활성 모델 키>","text":"질문 원문"}`도 사용할 수 있다. 이 형식은 벡터 배열 하나를 반환한다. 입력·배치 오류는 HTTP 400, 활성 모델 또는 리비전 불일치는 409, 추론 실행 오류는 503으로 응답한다.

업무 앱의 `presentation/`에서 요청과 폼을 검증하고, `services.py`에서 권한과 업무 규칙을, `repository.py`에서 데이터 조회를 담당한다. 앱별 `templates/`와 `static/`이 페이지와 브라우저 상호작용을 제공한다. 스키마는 기존 Compose 초기화 서비스가 관리한다.

티켓 목록·상세는 PostgreSQL에서 조회한다. 업무 홈·수신함·분석 화면의 예시 데이터는 화면에 시연용으로 표시한다. [화면 설계](docs/화면설계.md)

### 상담사용 Qwen 스킬

상담 권한이 있는 직원은 개인 담당자 배정 전에도 티켓 상세의 **AI 요약**에서 상황과 현재 요청을 한 문단으로 확인할 수 있다. 인용된 메일을 제외한 고객 본문이 150자 이하면 한 문장, 450자 이하면 최대 두 문장, 그보다 길면 최대 세 문장으로 압축한다. 발송된 상담 답변에 중요한 진척이 있으면 요약에 함께 담는다. 문의가 종료되면 요약 컨트롤도 닫힌다.

고객과 상담사가 서로 다른 언어를 사용해도 AI 요약은 한국어로 표시한다. 주문번호·오류 코드 등은 인용한 메시지의 표기를 유지할 수 있다. 한국어 요청 표현이나 물음표가 없는 외국어 문의는 같은 로컬 Qwen이 근거문을 먼저 한국어로 옮긴다. 다른 문의는 직접 요약하고 검증에 실패하면 필요한 외국어 근거문을 번역해 재시도한다. 번역에는 첫 고객 문의와 최근 대화를 우선해 최대 여섯 개의 외국어 근거문을 사용한다. 일부를 생략하면 화면에 표시한다. 유효한 한국어 결과가 없으면 원문을 요약으로 노출하지 않고 다시 시도할 수 있는 안내를 표시한다.

회사 관리자는 **설정 → 업무 관리 → 사내 규정 관리**에 들어갈 때 로그인한 계정의 비밀번호를 확인한다. 관리 화면 안에서는 최대 15분 동안 등록·개정·게시할 수 있다. 다른 업무 화면으로 나갔다가 다시 들어오면 비밀번호를 다시 확인한다. 카테고리를 선택하고 DOCX, HWPX, XLSX, XLSM, PPTX, PDF 파일 한 개(최대 16 MiB)를 첨부한다. 점선이 표시된 첨부 영역은 파일을 끌어오면 강조되고, 영역 위에 올리면 배경과 안내 문구가 바뀐다. 파일을 선택하거나 끌어다 놓은 후 **등록하고 미리보기**에서 조항을 확인하고 게시한다. **뒤로가기**를 누르면 카테고리 편집·미리보기에서는 직전 등록 화면으로, 규정 목록에서는 들어온 업무 화면으로 돌아간다. **카테고리 편집**에서 회사별 항목을 추가하거나 삭제한다. 삭제한 카테고리의 기존 규정도 계속 조회하고 개정할 수 있다.

같은 회사·카테고리·문서명이 한 문서다. 다음 버전을 만들려면 목록의 **개정판 등록**을 선택한다. 같은 파일과 시행일도 명시적으로 v2, v3로 등록할 수 있다. 일반 등록에서 동일한 파일과 시행일을 다시 보내면 기존 버전을 연다. **문서 삭제**를 누르면 팝업에 문서명·최신 버전·본문 일부가 표시된다. **확인**을 누른 뒤 현재 비밀번호를 입력하고 **모든 버전 삭제**를 누르면 해당 문서의 원본·개정 이력·검색 조항이 함께 삭제된다. 확인 중 개정판이 추가되면 최신 버전을 다시 확인한다.

DOCX와 HWPX의 표는 문단 순서에 맞춰 읽고, 셀 안에 표가 있으면 안쪽 표까지 내려가 행·열 위치를 기록한다. ‘조항’ 열이나 ‘제1조’ 같은 제목이 있으면 조항별로 분리하고, 일반 비교표는 본문의 해당 조항에 포함한다. 파서 개선 전에 게시한 문서는 개정판으로 다시 등록해 미리보기를 확인한 후 게시한다.

상담사는 우측 하단 **사내 규정 찾기**에서 질문을 입력하고 조항을 선택한다. 자기 회사에서 당일 시행 중인 게시본을 키워드로 검색하고, 답변의 문서명·버전·시행일·원문 위치를 확인한다.

#### 형식별 원문 확인

| 형식 | 미리보기와 답변의 출처 | 등록 시 확인할 내용 |
|---|---|---|
| HWPX | 본문 구역·문단, 표의 행과 중첩 셀 경로 | 각주·미주나 변경 추적이 있으면 본문에 반영한다. 파서가 자동 번호를 해석할 수 없다고 알리면 번호를 텍스트로 바꿔 등록한다. |
| XLSX · XLSM | 시트 이름과 셀 범위, 세로 병합 시 원래 셀 주소 | 보이는 시트·행·열에서 값을 읽는다. VBA는 실행하지 않는다. 수식의 마지막 저장값을 사용하므로 계산 결과가 비었거나 오류가 있으면 안내된 셀에서 다시 계산해 저장한다. 해석하기 어려운 숫자 서식은 단위를 포함한 텍스트로 붙여 넣는다. |
| PPTX | 슬라이드 번호, 도형의 문단, 표의 행·열 범위 | 보이는 슬라이드의 텍스트 상자·그룹·표를 읽는다. 발표자 노트와 숨긴 슬라이드·도형은 검색에서 제외된다. 이미지, 차트, SmartArt에 규정이 있으면 본문이나 표로 옮긴다. |
| PDF · 스캔 PDF | PDF 쪽 번호와 추출된 행 번호. 스캔 영역에는 OCR 표시 | 텍스트를 우선 읽고 이미지의 한글·영문을 인식한다. 같은 쪽의 보이는 표는 열 위치가 일치할 때 머리글과 값을 연결한다. 복잡한 병합표·다단 편집, 금액·기한은 원본과 대조한다. |

PDF는 한 번에 최대 200쪽, 처리 시간은 파일당 60초다. 암호가 있으면 해제하고 한도를 넘으면 나누어 등록한다. 백엔드 이미지에 Tesseract와 한국어·영어 인식 데이터가 포함된다. 양단 조항의 레이아웃 분석에는 PDF 워커용 Docling 의존성과 로컬 모델 파일이 필요하다. 웹과 별도 Python 환경을 사용하는 배포에서는 `VOC_POLICY_PDF_RUNTIME`에 읽기 전용으로 마운트한 절대 경로를 지정한다. 워커는 그 아래 `env/bin/python`과 `models/`를 사용한다. 웹 컨테이너와 같은 Linux 아키텍처와 Python 버전에서 가상환경을 만들고 [PDF 전용 의존성](src/backend/requirements-policy-pdf.txt)을 설치한다. Docling 모델은 미리 내려받아 `models/`에 두며, 요청 처리 중에는 오프라인으로 로드한다. 같은 Python 환경에 PDF 의존성이 설치된 경우에는 `VOC_POLICY_PDF_DOCLING_MODELS`로 모델 경로만 지정할 수도 있다. Docker 밖에서 스캔 PDF를 등록하거나 백엔드 테스트를 실행할 때도 `tesseract`와 `kor`, `eng` 데이터가 필요하다. 3쪽짜리 예시는 텍스트, 스캔 표, 일부 텍스트가 들어간 스캔 순서다. [PDF 등록 예시](src/backend/tests/fixtures/mixed-policy.pdf)

교육용 고객상담 운영규정은 HWPX로 등록한 뒤 같은 문서의 **개정판 등록**에서 XLSM을 선택해 비교할 수 있다. 두 파일 모두 조항 12개와 표 5개를 포함한다. [HWPX 예시](docs/samples/policies/모아길상점_고객상담_운영규정_예시.hwpx) · [XLSM 예시](docs/samples/policies/모아길상점_고객상담_운영규정_예시.xlsm)

HWP 바이너리 형식의 파서 도입은 보류했다. 한글에서 **다른 이름으로 저장 → HWPX**를 선택해 등록할 수 있다.

두 스킬은 각각의 `SKILL.md`를 Qwen의 시스템 메시지로 사용한다. 업무별 실행 코드는 [인수인계 요약](src/backend/apps/skills/handover/scripts/summarize.py)과 [규정 답변](src/backend/apps/skills/policy/scripts/answer.py)에 있다. Ollama가 실행되는 호스트에서 모델을 준비한다.

```sh
ollama pull qwen2.5:1.5b
ollama create voc-ticket-summary:qwen2.5-1.5b-v2 -f src/ml/ticket-summary/Modelfile
```

기존 한 줄 요약 API는 `voc-ticket-summary:qwen2.5-1.5b-v2`를 사용한다.

인수인계 요약, 사내 규정 답변, Discord 고객 문의 감정순화는 준비된 Runpod Gemma를 우선 사용한다. 워커가 꺼져 있거나 응답을 사용할 수 없으면 로컬 Qwen이 처리한다. [Runpod 설정 방법](src/infra/local-release/README.md#상담-스킬의-runpod-연결)

Mac에서 직접 실행한 Django는 기본적으로 `http://127.0.0.1:11434`에 연결한다. Docker Desktop의 Compose 및 Mac 시연 배포에서는 `http://host.docker.internal:11434`를 쓴다. 다른 구성에서는 웹 서비스의 `VOC_OLLAMA_URL`로 주소를 설정한다.

### 개발 환경

저장소 루트에서 가상환경을 만들고 실행한다. `DATABASE_URL`은 업무 스키마가 초기화된 PostgreSQL 접속 문자열이다. 로컬 예시는 macOS·Linux 셸 기준이다.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r src/backend/requirements.txt
export DATABASE_URL='postgresql://<user>:<password>@<host>:5432/<dbname>'
export DJANGO_SECRET_KEY="$(python -c 'from secrets import token_urlsafe; print(token_urlsafe(64))')"
python src/backend/manage.py collectstatic --noinput
python -m uvicorn config.asgi:application --app-dir src/backend --host 127.0.0.1 --port 8000
```

웹 화면은 동일 출처에서 Django CSRF 토큰을 포함한 폼을 전송한다. JSON 클라이언트는 먼저 `GET /login/`으로 받은 CSRF 쿠키를 보관하고, 로그인·로그아웃 POST에 현재 쿠키값을 `X-CSRFToken` 헤더로 보낸다. 로그인 성공 시 CSRF 토큰이 교체된다. 세션은 8시간 동안 유효하며 로그아웃하면 폐기된다.

### Task 9 설정

사이드바의 **설정**에서 하위 메뉴를 펼친다. **개인 설정**에서 계정 관리, 신속답변과 화면 설정을 연다. 기존 `/settings/` 주소는 계정 관리로 이동한다. 회사 관리자는 직원별 업무 권한, 메신저 수신 채널과 자동 배정 정책을 관리한다. `init-db-topics`가 `settings_schema.sql`을 적용한다. 이미 PostgreSQL과 Kafka가 실행 중인 환경에서는 아래 명령으로 스키마를 적용하고 Django를 갱신한다.

```bash
docker compose build init-db-topics ticket-desk
docker compose run --rm --no-deps init-db-topics
docker compose up -d --no-deps --no-build ticket-desk
```

기존 회사 계정의 역할은 슈퍼어드민 `super_admin`, 엔지니어 관리자 `engineer_admin`, 엔지니어 `engineer`, 상담사 관리자 `admin`, 상담사 `agent`로 구분한다. 인사 관리에서 슈퍼어드민은 같은 회사의 네 하위 역할을, 엔지니어 관리자는 엔지니어를 관리한다. 상담사 관리자에게는 상담사 등록이 허용된다. 상담사 관리자의 분석 대시보드 접근은 기존 `analytics.read` 권한을 함께 확인한다. 계정 삭제는 로그인을 중지하고 세션을 폐기해 업무 이력을 보존한다.

슈퍼어드민으로 저장해 둔 자동 재학습 예약은 엔지니어 계정으로 다시 저장해야 다음 예약부터 실행된다.

PostgreSQL 직접 접속용 `engineer`는 웹 계정과 별개다. DB 관리자가 대상 VoC DB에 [engineer_role.sql](src/collector/engineer_role.sql)을 적용한 뒤 `psql`의 `\password engineer`로 초기 비밀번호를 설정한다. SQL은 `public.ticket` 직접 권한을 제거하고, 다른 역할이나 `PUBLIC`을 통해 권한이 남아 있다면 적용을 중단한다. Grafana 접근 범위는 Grafana 계정에서 설정한다.

Task 10은 배정 트랜잭션에서 `apps.assignment.services.get_policy(cursor, company_id, staff_uuid)`를 호출해 `enabled`, `batch_size`, `refill_mode`를 읽을 수 있다. 설정을 저장하기 전에는 자동 배정 꺼짐, 1건, 전체 소진 후 재배정이 기본값이다.

| 엔드포인트 | 용도 |
| --- | --- |
| `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/logout` | 로그인·본인 확인·로그아웃 |
| `GET /api/tickets`, `GET /api/tickets/options` | 티켓 검색·복수 필터·접수 기간·정렬·페이지, 회사별 필터 선택지 |
| `GET /api/tickets/{ticket_id}` | 티켓과 고객 대화 이력 조회 |
| `GET /api/tickets/{ticket_id}/quick-replies`, `GET /api/tickets/{ticket_id}/collaboration-options` | 현재 카테고리 신속답변과 이관·검토 선택지 |
| `POST /api/tickets/{ticket_id}/messages`, `POST /api/tickets/{ticket_id}/transfer`, `POST /api/tickets/{ticket_id}/review-requests` | 고객 답변·내부 메모와 상담 협업 |
| `GET /api/ticket-requests?kind=transfer` 또는 `?kind=review` | 로그인한 직원이 받은 티켓 요청 |
| `GET /api/ticket-requests/{action_uuid}/attachment` | 수신 직원의 개별 참고 자료 다운로드 |

### 티켓 상세·답변 설정

티켓 목록에서 상세로 이동할 때 기존 티켓 UUID를 사용한다. 상담 기능에는 `ticket.read`와 설정 화면의 `ticket.handle` 권한이 모두 필요하다. 기존 Compose 설치에서는 `docker compose build init-db-topics ticket-desk` 후 초기화 서비스로 `src/collector/ticket_schema.sql`을 적용하고, 새 이미지로 `ticket-desk`를 띄운다. 검토 요청을 받는 사내 채널과 직원은 `ticket_review_channel`, `ticket_review_channel_member`에 등록한다. 수신함은 `collab_request`를 사용하고 신속답변은 설정 화면의 `quick_reply`를 사용한다.

발송 자격 증명은 배포 환경에서 `TASK3_REPLY_CONNECTIONS` JSON으로 주입한다. 키는 회사 UUID → `gmail` 또는 `discord` → 기존 Silver `connection_id`다. Gmail 사서함에는 `client_id`, `client_secret`, 발송 범위가 있는 `refresh_token`을 설정한다. Discord 연결에는 답글 권한이 있는 `bot_token`을 설정한다. 수집용 Gmail 읽기 토큰은 계속 수집에 사용한다. 회신 경로는 티켓에 연결된 Bronze·Silver에서 가져온다. 원본 첨부파일의 이름은 Bronze에서 읽는다. 파일을 열 때 Discord는 회신 봇의 채널·스레드 접근과 메시지 기록 보기 권한을 사용한다. Gmail에서 별도 첨부 ID로 수집된 파일을 열려면 웹에 등록한 사서함 OAuth 토큰에 메일 읽기 권한도 있어야 한다.

팀 Discord에서 `/문의하기`로 등록한 티켓은 담당 상담사가 상세 화면의 **전송**을 누르면 같은 비공개 스레드에 봇 답글이 올라간다. 최근 문의 메시지의 스레드·접수 원글·문의자가 원 티켓과 일치하고 Discord에서 같은 서버·접수 채널의 비공개 스레드로 확인되면 전송한다. 팀 채널의 과거 일반 채팅 티켓은 내부 메모를 사용할 수 있다. 회사·서버별 명시적 발송 설정이 없으면 웹은 수집 봇의 `discord_token` Secret을 사용한다. 이 Secret은 Compose 및 로컬 배포에서 같은 원천 회사와 접수 채널의 폼 답변에만 사용한다. 답변하려면 봇이 해당 스레드에 접근할 수 있고 스레드 메시지 전송 및 기록 보기 권한이 있어야 한다.

JSON 메시지 요청에는 `message_type` (`reply` 또는 `memo`), `body`, 동작마다 생성한 UUID인 `request_key`를 보낸다. 재호출에는 같은 키를 쓴다. 응답의 `message.delivery_status`가 `sent`면 답변완료, `failed`면 기존 상태 유지, `unknown` 또는 `sending`이면 중복 발송 방지를 위해 채널에서 전송 여부를 확인할 때까지 추가 발송을 막는다. CSV 이관을 적재할 때는 `ticket.csv_import_kind='migration'`과 원문 메시지를 연결하면 답변 처리 결과가 `internal_only`로 저장된다. 홈페이지 CSV 샘플은 별도 값인 `homepage_sample`로 구분한다. 두 CSV 유형의 티켓 번호는 기존 수집 티켓과 같은 회사별 카운터에서 할당된다.

### Task 8 팔로업

공통 사이드바에서 `/follow-up/`을 연다. Django가 팔로업 화면을 렌더링하고 `collectstatic`으로 CSS와 JavaScript를 수집한다.

`init-db-topics`가 `followup_schema.sql`을 적용한다. 기존 Docker 환경에서는 위의 빌드·초기화 명령을 다시 실행한다. API 변경 요청에는 로그인 세션과 `X-CSRFToken`이 필요하다.

| 엔드포인트 | 용도 |
| --- | --- |
| `GET /api/follow-up/tracks` | 내 추적 티켓 조회 |
| `POST /api/follow-up/tracks/{ticket_id}`, `DELETE /api/follow-up/tracks/{ticket_id}` | 내 추적 등록·해제 |
| `POST /api/tickets/{ticket_id}/memos` | 티켓 메모 등록. `body`를 전달한다. |
| `GET /api/follow-up/notifications` | 추적 이후 다른 상담사의 메모와 고객 후속 문의 목록 및 알림 건수 조회 |
| `GET /api/follow-up/contacts` | `state=scheduled\|completed`, `source=ticket\|chat`, `q`로 연락 기록 조회. 기본 상태는 `scheduled`이다. |
| `POST /api/follow-up/contacts` | `ticket_id` 또는 `chat_id`, `assignee_id`, `reason`, `scheduled_at`으로 연락 등록 |
| `GET /api/follow-up/contacts/{contact_id}` | 단일 연락 기록과 원본 링크 조회 |
| `POST /api/follow-up/contacts/{contact_id}/complete` | `contacted_at`과 `result`로 완료 처리. 실제 처리자는 로그인한 직원으로 기록한다. |

연락 시각은 ISO 8601 값을 사용한다. 연락 기록은 등록자와 지정 담당자가 조회할 수 있으며, 티켓·채팅 조회 권한을 각각 적용한다. 채팅 원본 링크는 1:1 상담과 메시지를 반환하는 `GET /api/chats/{chat_id}`로 연결된다. 종료된 Gmail 스레드의 후속 문의 알림 조건은 팀 합의가 필요하며, 현재는 원본 티켓이 답변완료 상태면 해당 고객 알림을 제외한다.

### 모델 추론 및 티켓 배정

M5의 `linux/arm64` CPU용 이미지, Stable·Canary 모델 설정과 `/v1/predict` 호출 규격은 [모델 서버 실행 가이드](src/ml/serving/README.md)에 있습니다. 추론 서버는 티켓 DB에 접근하지 않습니다.

기존 설치에서는 `init-db-topics`로 `ticket_schema.sql`을 다시 적용하고 `ticket-desk`를 갱신합니다. 관리자가 `/settings/assignment/category-routes/`에서 회사의 카테고리별 담당 부서를 등록합니다. 직원별 자동 배정은 기존 `/settings/assignment/`의 활성화 여부, 배정 건수, 보충 시점을 사용합니다. 상담 담당자는 티켓 상세의 카테고리 변경 화면에서 분류를 수정할 수 있습니다.

분류 워커는 카테고리 응답의 업무 코드를 먼저 `category_id`로 변환합니다. 카테고리 결과는 `POST /api/internal/ticket-assignments/category-result`에 `company_id`, `event_id`, `preprocess_version`, `body_version`, `category_id`를 보내 적용합니다. 판단을 보류하면 `category_id`에 JSON `null`을 보냅니다. 분류 결과 저장과 배정을 한 트랜잭션으로 처리하므로 카테고리 열을 별도로 갱신하는 처리는 이 호출로 교체합니다. 감성 결과는 워커가 기존 계약대로 저장합니다.

정상 응답의 `outcome`은 `applied` 또는 `review_required`입니다. 같은 작업 버전과 카테고리를 재전송하면 `already_applied`를 반환합니다. 이전 버전이나 수동 수정된 카테고리에는 각각 `stale_result`, `manual_preserved`를 반환합니다. 같은 작업 버전에 이미 적용한 값과 다른 카테고리가 들어오면 `409`를 반환합니다. 워커가 `running`이나 `failed` 상태를 따로 기록할 때는 현재 작업 버전과 `is_category_manual=false` 조건을 지킵니다.

`ticket-desk`와 분류 워커에 같은 `VOC_ASSIGNMENT_WORKER_TOKEN`을 주입하고, 워커는 `Authorization: Bearer <token>` 헤더로 호출합니다. Compose 내부 주소는 `http://ticket-desk:8000`입니다. 별도 서비스 이름을 쓰는 환경은 그 이름을 `DJANGO_ALLOWED_HOSTS`에 포함합니다.

### 테스트

앞서 만든 가상환경에서 아래 명령을 실행한다. `DATABASE_URL`을 데이터베이스를 생성할 수 있는 **테스트 전용** 접속 문자열로 먼저 설정한다. 티켓 테스트는 임시 데이터베이스를 생성해 삭제하고, 로그인 조회 테스트는 임시 스키마를 만들어 정리한다.

```bash
export VOC_TICKET_TEST_ADMIN_DSN="$DATABASE_URL"
export VOC_TEST_DATABASE_URL="$DATABASE_URL"
export VOC_TASK9_TEST_DSN="$DATABASE_URL"
python src/backend/manage.py test tests apps.workspace
```

## Docker 상시 VOC 수집

일반 Discord 문의와 VOC 라벨 메일을 계속 수집해 PostgreSQL Bronze와 Silver에 적재한다. [실행·검증 가이드](src/collector/README.md)

상담사가 티켓에서 고객의 원래 Gmail 대화에 답장하려면 [Gmail 회신 계정 등록 및 왕복 검증](docs/gmail-ticket-replies.md)을 따른다. 수집용 토큰은 그대로 유지한다.

## Discord·Gmail 채널 수신 테스트

[실제 메시지 수신과 공통 분류 입력 검증](src/infra/channel_probe/README.md)
