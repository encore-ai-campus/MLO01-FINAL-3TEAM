# 가상 고객사 VoC 테스트 서버 (#311)

고객사 내부에서 Notion, Discord, Gmail 수집 Client가 각각 담당 채널의 더미 VoC를 읽습니다.
`customer-clients.json`에 채널별 메시지 세 건씩을 정의합니다. 외부 계정이나 API 키 없이 수집을 모의합니다.

Ticketz 역할의 테스트 Client는 통합 FastMCP 서버 한 곳에 접속합니다. 서버는 요청의
`channel` 값으로 고객사 내부 Client를 선택합니다. 모의 REST 채널은 별도 경로를 사용합니다.
실제 Ticketz Adapter와 PostgreSQL Queue 적재는 #283에서 다룹니다.

## 로컬 실행

Python 3.11 이상에서 아래 명령을 실행합니다. Windows PowerShell 기준입니다.

```powershell
cd tools/mock-customer-voc
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:MOCK_VOC_API_KEY = 'local-voc-demo-key'
.\.venv\Scripts\python.exe -m uvicorn server:create_app --factory --host 127.0.0.1 --port 8787
```

## MCP 조회

MCP Inspector 또는 Ticketz 테스트 Client에서 아래 설정으로 한 번 연결합니다.

```json
{"transport": "streamable-http", "url": "http://127.0.0.1:8787/mcp"}
```

같은 Client 세션에서 아래 순서로 호출합니다. 서버는 요청별로 처리하며 Client가 채널별 커서를 보관합니다.

| 도구 | 입력 | 기대 결과 |
| --- | --- | --- |
| `get_cursor` | `{"channel":"discord"}` | 처음 위치 `discord:0`, 마지막 위치 `discord:3`, 총 3건 |
| `collect_voc` | `{"channel":"discord"}` | 원본 001·002, 다음 커서 `discord:2` |
| `collect_voc` | `{"channel":"gmail"}` | 지메일 001·002 |
| `collect_voc` | `{"channel":"notion"}` | 노션 001·002 |
| `collect_voc` | `{"channel":"discord","cursor":"discord:2"}` | 디스코드 003, `has_more=false` |

두 도구 모두 `channel`이 필수입니다. 기존 채널별 주소는 404를 반환합니다.
`limit`은 1~100이며 기본값은 2입니다.

- `has_more`가 `false`이면 마지막 페이지입니다. 이때도 `next_cursor`를 저장할 수 있습니다. 그 커서를 재사용하면 빈 페이지와 같은 커서가 반환됩니다.
- 커서는 채널에 종속됩니다. 같은 커서와 페이지 크기로 다시 조회하면 같은 원본 ID가 반환됩니다.

## 모의 REST 조회

`GET /rest/voc`는 같은 페이지 형식을 사용하고, `X-API-Key` 헤더에 서버 실행 시 설정한 키를 받습니다.
키가 없거나 다르면 `401`, 커서 또는 페이지 크기가 유효하지 않으면 `400`을 반환합니다.

```powershell
curl.exe -fsS -H "X-API-Key: local-voc-demo-key" "http://127.0.0.1:8787/rest/voc?limit=2"
```

MCP와 REST의 각 레코드는 `source_id`, `channel`, `collected_at`(UTC), `body`를 제공합니다.

## 통합 테스트

별도로 서버를 켜지 않은 상태에서도 실행할 수 있습니다. 테스트가 빈 로컬 포트에서 서버를 시작하고 종료합니다.

```powershell
.\.venv\Scripts\python.exe -m unittest -v
```
