# #311 후속 변경 · 고객사 홈페이지 1:1 문의 분리

## 변경 요약

고객사 모의 Client 3개가 저장하는 Gmail·Discord·Notion 각 50건을 유지하고
자체 홈페이지에서 내부 접수한 합성 문의 3건을 같은 SQLite에 추가했습니다.
통합 MCP 서버 1개가 시작 설정에 따라 기존 외부 채널 또는 홈페이지 문의만 제공합니다.
외부 채널은 Ticketz DIRECT로 읽는다고 가정하며 CUSTOMER_MCP 시연에는 홈페이지 문의만 사용합니다.

## 완료 기준과 로컬 검증 결과

- [x] 기존 SQLite 150건의 원본과 검수 정보가 적재 전후 동일합니다. 홈페이지 3건 추가 후 재실행 시 추가 0건입니다.
- [x] `127.0.0.1:8787/mcp`에서 모드별 테스트 세션 1개로 기본 150건과 홈페이지 3건을 각각 SQLite와 대조했습니다. 검수 라벨은 응답에 없습니다.
- [x] 홈페이지 모드에서 두 Tool 모두 외부 3채널과 미등록 채널을 거부합니다. 기본 모드에서도 홈페이지가 차단됩니다.
- [x] 채널 간 커서 혼용과 잘못된 커서를 거부하고 마지막 커서에서 0건을 반환합니다. 임시 DB에서 서버 재시작 후 `website:3`부터 새 문의 `website-004`만 반환했습니다.
- [x] 기존 채널별 URL 404와 독립 REST 샘플의 API 키 인증 및 페이지 처리를 포함해 자동 테스트 13개가 통과했습니다.

실제 외부 채널, Ticketz DIRECT, #283의 Custom MCP Client 및 PostgreSQL 적재는 검증하지 않았습니다.
실행 절차는 [README](README.md)를 참고하세요.

Refs #311

## #283 인수인계

1. `src/collector/mcp_profiles.py`의 `mock_settings`와 `provider_endpoint`는 모의 공급자를 모두 `DIRECT_MOCKS`로 검사합니다. CUSTOMER_MCP 모의 경로에만 `website` 허용 규칙을 추가하고 DIRECT의 세 공급자 제한은 유지합니다.
2. `ticketz-sources.json`의 홈페이지 소스에 `connection_type=CUSTOMER_MCP`, `provider=website`, `mock=true`, `endpoint=http://127.0.0.1:8787/mcp`를 지정합니다. 홈페이지 전용 연결과 스트림을 사용해 기존 채널 체크포인트를 재사용하지 않습니다. 외부 3채널 DIRECT와 동일 원본의 CUSTOMER_MCP 설정을 동시에 활성화하지 않습니다.
3. 서버는 `MOCK_VOC_MODE=website`로 실행합니다. `collect_voc`에 `channel=website`를 전달하고 첫 조회는 커서를 생략하거나 `website:0`부터 시작합니다. `items`의 `source_id → id`, `body → body`, `collected_at → occurred_at` 매핑을 사용합니다. 원본에 발신자 정보는 없으므로 모의 환경의 발신자 처리도 확인합니다.
4. #283에서 별도 검증할 항목은 최초 3건 적재, 체크포인트 `website:3` 저장 후 재수집 0건, 신규 1건만 적재, 외부 채널과 큐 중복 없음입니다.
