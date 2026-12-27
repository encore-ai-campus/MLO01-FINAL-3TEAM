# 규정 문서 원본 컬럼 변경

대상은 `knowledge.document_version.original_docx` 한 열이다. `original_file`로 이름만 바꾼다. 기존 파일 바이트와 해시, 버전 키, 문서 사용 범위, 청크와 벡터는 그대로 둔다. 신규 설치와 기존 DB 모두 `src/collector/knowledge_schema.sql`을 사용한다. 두 열이 동시에 있거나 둘 다 없는 DB에서는 초기화를 중단한다.

## 적용 전 확인

- 이름을 바꾸는 순간 구 버전의 원본 조회와 저장 SQL은 실패한다. 신버전은 매번 컬럼을 확인하므로 기존 DB에도 배포할 수 있다. 구버전 Pod가 남아 있을 때는 컬럼명을 변경하지 않는다. 운영 초기화 SQL의 자동 실행 여부도 미리 확인한다.
- 기존 원본 저장 및 조회 요청과 PDF 대기·진행 작업을 비운 뒤 관련 웹과 워커의 처리를 잠시 멈추고, DB 복구 지점과 배포 버전을 기록한다. 무중단 전환이 필요하면 별도 호환 배포를 먼저 설계한다.
- 신규 설치에는 전체 초기화 스키마를 사용한다. 이미 최신 스키마인 운영 DB는 문서 종류·카테고리 등 다른 초기화 구문을 반복하지 않도록 해당 파일의 `DO $original_file$` 블록만 적용할 수 있다. 짧은 lock_timeout을 설정한 트랜잭션에서 실행한다.
- 변경 전후 버전 수와 전체 원본 바이트 수를 비교한다. 새 앱과 PDF 워커에서 기존 원본 다운로드, 신규 업로드, 미게시 및 타 회사 자료 차단을 확인한다. 실패 시 관련 처리를 정지하고 `rollback_original_file.sql`과 구버전 앱을 함께 복원한다.

## 격리 테스트

로컬 전용 빈 PostgreSQL 16과 Django, psycopg2-binary를 사용한다. 테스트는 127.0.0.1의 전용 `vip_column_test` DB만 사용하고 기존 회사나 지식 스키마가 있으면 거부한다. 회사와 직원은 외래 키를 확인할 최소 스키마로 구성한다. 입력은 변경 전 SQL이다.

```sh
git show 8ba899f:src/collector/knowledge_schema.sql | PYTHONPATH=src/backend python tools/policy-benchmark/test_original_file.py
```

실제 Django 저장 및 원본 조회 함수까지 검사한다. 브라우저 화면과 운영 인증 경로는 별도 통합 테스트 범위다.
