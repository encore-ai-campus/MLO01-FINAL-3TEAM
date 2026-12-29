# PostgreSQL 배포 절차

## 적용 범위

기존 웹과 PDF의 기동 검사는 각 프로세스에서 계속 실행한다. 별도로 platform CI가
`src/collector/schema-order.txt`와 모니터링 SQL로 PostgreSQL 16 기준 DB를 만들고
`src/backend/config/db_release`의 구조 해시와 대조한다. 새 collector SQL을 실행 목록에서
누락해도 실패한다. 테스트 파일과 별도 운영자 권한 설치 SQL은 제외한다.

- 플랫폼은 public, voc, knowledge, voc_monitor의 테이블과 뷰, 컬럼 타입·기본값·필수 여부,
  제약조건의 정의와 검증 여부, 인덱스, 트리거, 함수, vector 확장 존재 여부를 확인한다.
  테이블 컬럼 순서와 통계는 비교하지 않는다. 뷰 출력 순서나 함수 본문의 변경은 감지한다.
- 설정 테이블 4종의 호환 위치와 vector의 설치 스키마를 정규화한다. 운영에서는 같은
  테이블에서 정의가 같은 제약과 인덱스의 과거 이름을 허용한다. 추가 객체는 보존하되 관리 테이블의 추가 제약조건은 배포를 차단한다.
  CI는 추가 객체와 이름 차이도 차단한다. 기존 서비스의 개별 권한, 데이터 정합성,
  외부 저장소, PostgreSQL 확장 내부 객체는 별도 검증 대상이다.
- Feature Store PostgreSQL과 선택적 Django 운영자 DB는 각자 별도 CI 데이터베이스를 사용한다.
  Feature Store의 배포 훅은 읽기 전용이다. 운영자 DB는 콘솔을 켜기 전에 별도 환경에서
  `python -m config.db_release.runner check operators`로 확인한다. 이 두 DB의 DDL은
  각 서비스의 기존 초기화 및 Django 마이그레이션 경로에 남긴다.

## 도입 전 점검

이 PR은 기본적으로 운영 변경을 꺼 둔다. 현재 운영에 누락된 기존 Agent·MCP 구성과
모니터링 차이를 정리하기 전 활성화하면 배포가 차단된다. 기존 SQL 묶음에는 권한·데이터·
제약 변경도 포함되어 있어 신규 DB 초기화 스크립트를 운영에 자동 재실행하지 않는다.
[Agent 설치 절차](../../workers/agent/DEPLOYMENT.md)를 따르고 기존 제약 이름 및
데이터 호환성을 점검한다. 운영과 같은 복제본에서 먼저 전환을 연습한다.

1. 운영 담당자는 백업·복구 가능 여부를 확인한 후 별도 권한으로 `db-release.yaml`을 적용한다.
   이 파일은 전용 네임스페이스, Argo 컨트롤러의 Job 권한, 기본 통신 차단을 설정한다.
   기존 앱 네임스페이스에는 Job 생성 권한을 추가하지 않는다. 클러스터 환경에 맞게
   app=vip-schema Pod에서 DNS와 해당 DB의 TCP 포트로만 나가는 정책을 별도 허용한다.
2. vip-db-release에 읽기 전용 GHCR Secret `vip-web-registry`와 아래 Secret을 준비한다.
   각 Secret의 `dsn` 키는 대상 DB명·전용 계정과 TLS 설정을 갖춘 libpq 접속 문자열이다.
   사설 CA가 필요하면 같은 Secret에 CA를 추가하고 `/run/db/` 아래의 경로를 참조한다.
   GitHub Actions에는 DB 정보를 주지 않는다.
   - `vip-db-platform`은 전용 마이그레이션 계정이다. DBA가 신뢰할 수 있는 새 전용
     스키마 vip_release를 미리 만들고 그 안에 테이블을 생성할 권한을 부여한다.
     대상 테이블의 DDL 권한만 필요할 때 부여한다. V0001은 voc 스키마 CREATE가 필요하다.
     슈퍼유저와 권한을 공유하지 않는다. 서비스별 DML 권한과 기본 권한은 DBA가 검토한다.
   - `vip-db-platform-reader`는 플랫폼 카탈로그와 vip_release.history 조회만 허용한다.
     테이블 생성 이전에 마이그레이션 계정 소유의 vip_release 기본 SELECT 권한과
     스키마 USAGE를 준비한다. 테이블이 이미 있으면 해당 테이블 권한도 확인한다.
   - `vip-db-feature-store`는 별도 Feature Store DB의 카탈로그 조회 계정이다.
3. 대상 AppProject 각각의 현재 설정을 읽어 보완용 JSON Patch를 생성한다.
   기존 destination과 whitelist를 유지하며 별도 네임스페이스와 batch/Job만 추가한다.
   출력은 검토 후 관리자만 해당 프로젝트에 적용한다. Argo 컨트롤러가 기존 네임스페이스에서
   임의 Job을 생성할 권한이 없는지 확인한다. 신규 앱 설치나 프로젝트 재생성 시에도 확인한다.

   ```bash
   kubectl -n argocd get appproject vip-web -o json | python3 src/infra/registry/db_presync.py
   ```

   대상은 vip-web, vip-feature-store, vip-worker-assign, vip-worker-classification과
   `db_presync.PLATFORM`에서 web·assign·classification을 제외한 각 서비스의 vip-프로젝트다.
   설치 전인 Agent 3종은 설치 시 준비한다.
4. 격리 환경에서 아래 검증 후 저장소 변수 `VIP_DB_PRESYNC=true`를 설정한다.
   다음 develop 승격에서 기존 deployment.json에 PreSync Job을 함께 기록한다.
   첫 적용 전에는 두 승격 워크플로 모두 동일한 변수를 사용하는지 확인한다.
   기존 웹 훅을 실수로 제거하거나 웹과 런타임 설정이 다르면 승격을 거부한다.
5. 전체 앱 동기화를 사용한다. [Argo CD 동기화 단계](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-waves/)의
   훅이 실행되지 않는 선택 동기화는 사용하지 않는다. 웹의 PreSync만 쓰기 계정을 사용한다.
   별도 워커 앱의 PreSync는 동일한 웹 digest로 최대 약 2분 동안 이력 일치를 기다린 뒤
   구조를 다시 검사한다. Feature Store는 별도로 구조를 확인한다. 실패한 Job은 재시도 전까지
   보존한다. Argo 상태, 해당 Job 로그, 워커 준비 상태와 실제 티켓 목록을 차례대로 확인한다.

## 변경을 추가할 때

1. 신규 환경 생성용 SQL과 실행 순서를 갱신한다. 마이그레이션은
   `config/db_release/migrations/V0001__collection_audit.json` 예제처럼 연속 번호로 추가한다.
   이미 적용된 파일은 수정하거나 이름을 바꾸지 않는다. 타입 및 식별자는 허용 목록만 사용한다.

   ```json
   [
     {"op":"add_nullable","table":"public.ticket","name":"example_flag","type":"boolean"},
     {"op":"create_index","table":"public.ticket","name":"ticket_example","columns":["example_flag"]}
   ]
   ```

   새 테이블, 선택 컬럼 추가, 일반 인덱스 생성만 지원한다. 일반 인덱스도 쓰기를 지연시킬 수 있다.
   대형 테이블, 기존 값 변환, 삭제, 권한·함수·트리거·뷰 변경은 승인된 별도 작업으로 처리한다.
   기존 버전과 새 버전이 함께 동작하도록 먼저 구조를 확장하고 제거는 후속 배포로 분리한다.
2. CI와 같은 빈 격리 DB를 구성한다. `src/backend`에서 해당 격리 DB로 DATABASE_URL을 지정하고
   `python -m config.db_release.runner export platform` 출력을 검토한 뒤 platform.json을 갱신한다.
   다른 프로필도 각각 별도 기준 DB에서 생성한다. 실제 운영 차이를 없애기 위해 운영 구조로 덮어쓰지 않는다.
3. CI의 `verify-db-ci.sh`는 일회성 PostgreSQL 서비스를 사용한다. 전체 계약 비교 후
   전용 복제본에서 감사 테이블 복구, 의도적 인덱스 누락, 체크섬 변조, 동시 실행과 재시도를 검증한다.
   변경할 때마다 직전 버전의 DB에서 신규 버전으로 올리는 사례도 추가한다.

## 장애 대응

버전 파일명과 SHA-256, 적용 시각은 vip_release.history에 저장된다. 트랜잭션 자문 잠금과
5초 잠금 제한, SQL당 30초 제한을 사용한다. 이력 불일치·SQL 오류·최종 구조 불일치가 발생하면
해당 트랜잭션 전체를 롤백하고 앱 배포를 중단한다. 기존 앱은 유지한다. 원인을 해결하고
같은 리비전을 전체 동기화한다. 이미 커밋된 스키마는 앱 롤백 시 자동 삭제하지 않는다.
이력 변조나 기존 hook 제거로 통과시키지 않는다.
