# 가상 고객사 VoC 테스트 서버 (#287)

FastMCP 서버 인스턴스 하나와 세션 관리자 하나가 채널별 접속 주소 세 개를 공유합니다.
서버는 각 요청의 접속 경로에서 채널을 결정합니다. 같은 프로세스에서 모의 REST 경로도 제공합니다.
서버는 디스코드, 지메일, 노션, 모의 REST 채널별로 고정 샘플 세 건을 메모리에 올립니다.
`customer-clients.json`은 가상 고객사 측 Client 세 개의 연결 설정 예시입니다.
실제 채널 API 호출, 고객사 Client 실행, Ticketz 파이프라인 연동은 이 테스트 서버 범위에서 제외합니다.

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

MCP Inspector에서 `Streamable HTTP`를 선택하고 아래 주소에 각각 연결합니다.

| 채널 | 주소 |
| --- | --- |
| 디스코드 | `http://127.0.0.1:8787/discord/mcp` |
| 지메일 | `http://127.0.0.1:8787/gmail/mcp` |
| 노션 | `http://127.0.0.1:8787/notion/mcp` |

- `get_cursor`는 채널의 첫 커서, 마지막 커서, 전체 샘플 건수를 반환합니다.
- `collect_voc`는 기본 두 건씩 조회합니다. 첫 요청은 `cursor` 없이 보내고, 다음 요청에는 이전 응답의 `next_cursor`를 전달합니다.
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
