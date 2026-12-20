# 가상 고객사 VoC 150건과 통합 MCP (#311)

고객사 내부 Gmail·Discord·Notion 모의 Client가 각자 `samples.tsv`에서 담당 채널의 문의 50건을 읽어
SQLite에 저장합니다. 외부 채널 서버나 계정은 필요 없습니다. 통합 FastMCP 서버 한 개가 저장소를 읽습니다.

## Windows PowerShell 실행

저장소 루트에서 Python 3.11 이상으로 실행합니다. 두 번째 실행부터는 가상환경 설치를 생략할 수 있습니다.

```powershell
python -m venv tools/mock-customer-voc/.venv
$py = '.\tools\mock-customer-voc\.venv\Scripts\python.exe'
& $py -m pip install -r tools/mock-customer-voc/requirements.txt
& $py tools/mock-customer-voc/collector.py
$env:MOCK_VOC_API_KEY = 'local-voc-demo-key'
& $py -m uvicorn server:create_app --factory --app-dir tools/mock-customer-voc --host 127.0.0.1 --port 8787
```

기본 DB는 이 폴더의 `customer.sqlite3`입니다. Git에는 원본 시나리오와 적재 코드를 포함합니다.
동일한 데이터를 다시 적재하면 추가 0건입니다. 기존 ID의 시각 또는 본문이 다르면 전체 변경이 롤백됩니다.
별도 DB가 필요하면 적재·서버·검증 창에 같은 절대 경로를 `MOCK_CUSTOMER_DB`로 지정하세요.

## 발표 시연

두 번째 창에서 저장소 루트 기준으로 아래 명령을 실행합니다. 검증기가 한 MCP ClientSession에서
채널별 10건씩 5페이지를 읽고 SQLite 원본과 ID·채널·UTC 시각·본문을 대조합니다.

```powershell
& .\tools\mock-customer-voc\.venv\Scripts\python.exe tools/mock-customer-voc/verify_demo.py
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

두 도구 모두 channel(gmail, discord, notion)이 필수입니다. get_cursor는 initial_cursor,
latest_cursor, total_count와 channel을 반환합니다. collect_voc의 cursor는 생략 가능하며
limit은 1~100(기본 2)입니다. 응답은 items, next_cursor, has_more로 구성됩니다.
items는 source_id, channel, collected_at, body만 포함합니다. 마지막 커서에서 조회하면 빈 배열이 반환됩니다.

## 데이터 기준과 한계

50개 상황을 채널별로 다르게 표현했습니다. 표준 분류는
[STANDARD_LABELS](../../src/backend/apps/preferences/model_domains.py)의 커머스·금융·외식배달 각 4개입니다.
[검수 양식](../../src/backend/apps/assignment/presentation/forms.py)의 긴급·일반에 맞춰
즉시 차단이 필요한 분실·미승인 거래, 안전 위험, 마감 임박 등을 긴급 예시로 정했습니다.
[검수 사유](../../src/backend/apps/assignment/services.py)와 분류 기대값은 sample_review에 따로 둡니다.
긴급 51건과 일반 99건은 합성 시나리오의 기대값입니다. 모델 정확도, 실제 외부 수집,
Ticketz Adapter와 PostgreSQL Queue 적재(#283)는 검증 범위 밖입니다.

## 모의 REST

`GET /rest/voc`는 독립된 고정 샘플 3건을 같은 페이지 형식으로 반환합니다.
X-API-Key 누락·오류는 401, 잘못된 cursor·limit은 400입니다.

```powershell
curl.exe -fsS -H "X-API-Key: local-voc-demo-key" "http://127.0.0.1:8787/rest/voc?limit=2"
```

## 자동 테스트

임시 DB와 임의의 로컬 포트에서 실행합니다.

```powershell
& .\tools\mock-customer-voc\.venv\Scripts\python.exe -m unittest discover -s tools/mock-customer-voc -v
```
