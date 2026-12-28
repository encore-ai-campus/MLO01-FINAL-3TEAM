# 가상 고객사 VoC 시연 · 외부 채널 150건과 홈페이지 3건 (#311)

고객사 내부 Gmail·Discord·Notion 모의 Client가 각자 `samples.tsv`에서 담당 채널의 문의 50건을 읽어
SQLite에 저장합니다. 외부 채널 서버나 계정은 필요 없습니다. 통합 FastMCP 서버 한 개가 저장소를 읽습니다.
홈페이지 1:1 문의는 `collector.py`의 `WEBSITE_INQUIRIES`에서 내부 접수분으로 직접 적재합니다.
SQLite에는 총 153건이 있고 서버 시작 시 아래 한 가지 범위만 공개합니다.

| MOCK_VOC_MODE | MCP에서 조회할 수 있는 데이터 | 시연 목적 |
| --- | --- | --- |
| `legacy` (기본) | Gmail·Discord·Notion 각 50건 | 기존 고객사 MCP 조회 회귀 검증 |
| `website` | 홈페이지 3건 | CUSTOMER_MCP 전용 테스트 세션으로 내부 접수분만 조회 |

Ticketz의 DIRECT는 세 외부 채널에서 직접 읽는다고 가정합니다. 이 시연에서는 DIRECT를 실행하지 않습니다.
DIRECT와 함께 사용할 고객사 설정은 `website`입니다. 같은 외부 문의를 두 경로로 보내지 않습니다.
별도 외부 서버(8788), 홈페이지 화면, 로그인, Agent, 구독은 사용하지 않습니다.

## Windows PowerShell 실행

저장소 루트에서 Python 3.11 이상으로 실행합니다. 두 번째 실행부터는 가상환경 설치를 생략할 수 있습니다.

```powershell
python -m venv tools/mock-customer-voc/.venv
$py = '.\tools\mock-customer-voc\.venv\Scripts\python.exe'
& $py -m pip install -r tools/mock-customer-voc/requirements.txt
& $py tools/mock-customer-voc/collector.py
$env:MOCK_VOC_API_KEY = 'local-voc-demo-key'
```

### 기존 150건 조회

첫 번째 창에서 서버를 시작합니다. API 키는 모의 REST용으로 두 모드 모두 시작할 때 필요합니다.

```powershell
$env:MOCK_VOC_MODE = 'legacy'
& $py -m uvicorn server:create_app --factory --app-dir tools/mock-customer-voc --host 127.0.0.1 --port 8787
```

기본 DB는 이 폴더의 `customer.sqlite3`입니다. Git에는 원본 시나리오와 적재 코드를 포함합니다.
동일한 데이터를 다시 적재하면 추가 0건입니다. 기존 ID의 시각 또는 본문이 다르면 전체 변경이 롤백됩니다.
별도 DB가 필요하면 적재·서버·검증 창에 같은 절대 경로를 `MOCK_CUSTOMER_DB`로 지정하세요.

두 번째 창에서 저장소 루트 기준으로 아래 명령을 실행합니다. 검증기가 한 MCP ClientSession에서
채널별 10건씩 5페이지를 읽고 SQLite 원본과 ID·채널·UTC 시각·본문을 대조합니다.

```powershell
& .\tools\mock-customer-voc\.venv\Scripts\python.exe tools/mock-customer-voc/verify_demo.py --mode legacy
```

1. 고객사 Client 3개 → SQLite 150건 → 통합 MCP 1개 → 테스트 Client 1개 흐름을 표시합니다.
2. Inspector에서 Streamable HTTP로 `http://127.0.0.1:8787/mcp`에 연결합니다.
   `get_cursor`에 `{"channel":"gmail"}`을 넣어 total_count 50을 확인합니다.
3. `collect_voc`에 `{"channel":"gmail","cursor":"gmail:18","limit":1}`을 넣으면
   분실 카드 정지 요청 `gmail-019`와 다음 커서 `gmail:19`가 나옵니다.
   아래 SQL로 같은 ID의 검수 사유를 확인합니다.
4. 검증 결과 화면에서 채널별 50건 일치, 마지막 커서 재조회 0건을 보여줍니다.

```sql
SELECT source_id, body, domain, category, is_urgent, reason
FROM voc JOIN sample_review USING (channel, source_id)
WHERE source_id = 'gmail-019';
```

### 홈페이지 1:1 문의만 조회

첫 번째 창에서 기존 서버를 Ctrl+C로 종료한 후 같은 창에서 다시 시작합니다.

```powershell
$env:MOCK_VOC_MODE = 'website'
& $py -m uvicorn server:create_app --factory --app-dir tools/mock-customer-voc --host 127.0.0.1 --port 8787
```

두 번째 창에서 아래 명령으로 확인합니다. `--mode`는 검증 대상만 선택하며 서버 설정은 바꾸지 않습니다.

```powershell
& .\tools\mock-customer-voc\.venv\Scripts\python.exe tools/mock-customer-voc/verify_demo.py --mode website
```

발표에서는 SQLite의 153건과 MCP의 3건을 나란히 보여줍니다. Inspector에서
`get_cursor({"channel":"website"})`로 총 3건을 확인하고 `collect_voc`에
`{"channel":"website","cursor":"website:0"}`을 넣습니다. 기본 페이지는 2건, 다음은 1건이며
`website:3`부터 다시 읽으면 0건입니다. 두 도구에 `gmail`을 넣으면 서버가 요청을 거부합니다.

```sql
SELECT channel, COUNT(*) AS total FROM voc GROUP BY channel;
```

### 공통 Tool 계약

두 도구 모두 현재 모드에 허용된 channel이 필수입니다. 등록되지 않은 채널과 다른 채널의 커서는 거부합니다.
지원하지 않는 MOCK_VOC_MODE 값으로는 서버가 시작되지 않습니다. get_cursor는 initial_cursor,
latest_cursor, total_count와 channel을 반환합니다. collect_voc의 cursor는 생략 가능하며
limit은 1~100(기본 2)입니다. 응답은 items, next_cursor, has_more로 구성됩니다.
items는 source_id, channel, collected_at, body만 포함합니다. 마지막 커서에서 조회하면 빈 배열이 반환됩니다.

## 데이터 기준과 한계

50개 상황을 채널별로 다르게 표현했습니다. 표준 분류는
[STANDARD_LABELS](../../src/backend/apps/preferences/model_domains.py)의 커머스·금융·외식배달 각 4개입니다.
[검수 양식](../../src/backend/apps/assignment/presentation/forms.py)의 긴급·일반에 맞춰
즉시 차단이 필요한 분실·미승인 거래, 안전 위험, 마감 임박 등을 긴급 예시로 정했습니다.
[검수 사유](../../src/backend/apps/assignment/services.py)와 분류 기대값은 sample_review에 따로 둡니다.
외부 채널 150건은 긴급 51건과 일반 99건입니다. 홈페이지는 배송 지연(일반), 카드 분실(긴급),
주문 품목 누락(일반) 순입니다. 모두 합성 시나리오의 기대값입니다. 모델 정확도, 실제 외부 수집,
Ticketz Adapter와 PostgreSQL Queue 적재(#283)는 검증 범위 밖입니다.

## 모의 REST

`GET /rest/voc`는 독립된 고정 샘플 3건을 같은 페이지 형식으로 반환합니다.
X-API-Key 누락·오류는 401, 잘못된 cursor·limit은 400입니다.

```powershell
curl.exe -fsS -H "X-API-Key: local-voc-demo-key" "http://127.0.0.1:8787/rest/voc?limit=2"
```

## 자동 테스트

임시 DB와 임의의 로컬 포트에서 실행합니다. 재시작 후 증분 확인용 `website-004`는 임시 DB에만 추가합니다.
이슈·PR 문안과 Ticketz 설정 인수인계는 [PR_NOTES.md](PR_NOTES.md)에 있습니다.

```powershell
& .\tools\mock-customer-voc\.venv\Scripts\python.exe -m unittest discover -s tools/mock-customer-voc -v
```

## #314 선택 구독 모드

기존 기본 실행과 requirements.txt는 MCP 1.x 모의 시연용입니다. 구독 시연에는 수집기와 같은
mcp==2.3.0 및 uvicorn이 있는 별도 실행 환경을 사용합니다. 두 버전을 한 환경에 덮어쓰지 않습니다.
기존 DB 준비, MOCK_VOC_MODE 및 MOCK_VOC_API_KEY 설정을 유지하고 서버 실행 전에
`$env:MOCK_MCP_SUBSCRIPTIONS = '1'`을 지정합니다. 기존 uvicorn 명령을 그대로 사용합니다.
단일 프로세스에서 1초마다 모의 저장소의 채널별 건수 변화를 확인해 voc://customer/<채널> 리소스
변경을 발행합니다. 추가 전용 합성 데이터 시연이며 기존 행 수정은 감지하지 않습니다.
수집기에서 --once를 빼고 subscribed, changed, sync_complete 순서로 확인합니다.

### #314 정합성 검증

`collect_voc`의 기존 응답과 숫자 커서 계약은 유지됩니다. `ids_only=true`는 한 페이지의
`channel`과 `source_id`만 반환합니다. 같은 채널에서 누락된 ID 1~100개를 `source_ids`로
전달하면 본문을 한 번에 가져옵니다. 이 단건 묶음 조회에는 커서를 전달하지 않으며 결과의
`next_cursor`를 실시간 수집에 사용하지 않습니다. 원본은 추가 전용입니다.
