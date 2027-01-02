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
  CI는 추가 객체와 이름 차이도 차단한다. 아래 명세 밖의 서비스 권한, 데이터 정합성,
  외부 저장소, PostgreSQL 확장 내부 객체는 별도 검증 대상이다.
- Feature Store PostgreSQL과 선택적 Django 운영자 DB는 각자 별도 CI 데이터베이스를 사용한다.
  Feature Store의 배포 훅은 읽기 전용이다. 운영자 DB는 콘솔을 켜기 전에 별도 환경에서
  `python -m config.db_release.runner check operators`로 확인한다. 이 두 DB의 DDL은
  각 서비스의 기존 초기화 및 Django 마이그레이션 경로에 남긴다.

## PR 업그레이드 검사

`Develop local release`의 platform 작업은 신규 설치 검사와 별도로 `vip_upgrade_ci`에
PR 대상 커밋의 SQL과 플랫폼 구조를 복원한다. develop push에서는 직전 커밋을 사용한다.
이전 버전의 파일명과 체크섬으로 이력을 채운 뒤 현재 PreSync 실행기로 새 버전만 적용한다.
기존 버전 수정·삭제, 구조 변경에 필요한 버전 누락, 신규 설치와 업그레이드 결과의 차이가
있으면 CI가 실패한다. 워커의 읽기 검사와 재실행까지 통과해야 한다.
기준 커밋을 읽지 못하면 검사를 중단한다. 이 검사는 플랫폼 PostgreSQL 구조를 대상으로 한다.
운영 데이터와 실제 로그인 인증은 별도 대상이며 Feature Store와 운영자 DB는 기존 검사를 유지한다.
격리 DB에서만 CI용 역할을 생성한다. 업그레이드 후 `verify_service_acl.py`가 세션 사용자를
바꿔 웹·수집기·분류 워커 쿼리, 읽기 전용 배포 훅, 소유자 준비 SQL과 롤백을 검사한다.

## 도입 전 점검

신규 환경에서는 구조와 권한을 맞춘 다음 배포 변수를 켠다. 기존 환경은 운영 DB의
변경 이력과 제약조건을 먼저 점검한다. 기존 초기화 SQL 전체를 운영에서 다시 실행하지 않는다.

1. 백업과 복구 절차를 확인하고 관리자가 `db-release.yaml`을 별도로 적용한다.
   클러스터 전역 Job 권한은 list와 watch로 제한한다. Job 생성·수정·삭제는
   `vip-db-release`에서만 허용한다. 완료된 훅의 finalizer 제거에는 update가 필요하다.
   신규 설치 시 `core.rb`는 Deployment와 Job을 추적한다. 기존 설치에서는
   `argocd-cm`의 `resource.inclusions`에 batch/Job이 포함됐는지 확인하고
   누락 시 기존 항목을 유지한 채 추가한다.

   전용 네임스페이스는 기본 통신 차단 상태다. 아래 명령은 등록된 서비스 IP로
   DNS와 두 DB에 필요한 정책을 출력한다. 플랫폼은 주 DB, Feature Store는
   오프라인 PostgreSQL만 허용한다. 대상 레이블을 확인하고 검토한 결과를
   관리자가 적용한다. Service IP가 바뀌면 다시 생성한다.

   ```bash
   python3 src/infra/web-delivery/db_network.py \
     --dns-ip "$(kubectl -n kube-system get svc kube-dns -o jsonpath='{.spec.clusterIP}')" \
     --platform-ip "$(kubectl -n database get svc vip-voc -o jsonpath='{.spec.clusterIP}')"
   ```

2. vip-db-release에 읽기 전용 GHCR Secret `vip-web-registry`와 아래 Secret을 준비한다.
   각 Secret의 `dsn` 키는 대상 DB명·전용 계정과 TLS 설정을 갖춘 libpq 접속 문자열이다.
   사설 CA가 필요하면 같은 Secret에 CA를 추가하고 `/run/db/` 아래의 경로를 참조한다.
   GitHub Actions에는 DB 정보를 주지 않는다.
   - `vip-db-platform`은 전용 마이그레이션 계정이다. DBA가 신뢰할 수 있는 새 전용
     스키마 vip_release를 미리 만들고 최초 이력 테이블 생성에 필요한 CREATE를 부여한다.
     준비된 이력 테이블은 스키마 USAGE와 version·checksum 두 컬럼의 SELECT가 필요하다.
     새 버전 기록 시 두 컬럼에 INSERT가 필요하다. V0001은 voc 스키마 CREATE가 필요하다.
     슈퍼유저와 권한을 공유하지 않는다. 서비스별 DML 권한과 기본 권한은 DBA가 검토한다.
     운영 백업을 복원한 뒤에는 아래 [배포 계정 소유자 권한 복구](#배포-계정-소유자-권한-복구)를 수행한다.
   - `vip-db-platform-reader`는 플랫폼 카탈로그와 vip_release.history 조회만 허용한다.
     테이블 생성 이전에 마이그레이션 계정 소유의 vip_release 기본 SELECT 권한과
     스키마 USAGE를 준비한다. 테이블이 이미 있으면 해당 테이블 권한도 확인한다.
   - `vip-db-feature-store`는 별도 Feature Store DB의 카탈로그 조회 계정이다.
3. 신규 웹 AppProject는 `application.yaml`, 워커는 `runtime_delivery.py`로 생성한다.
   기존 AppProject는 각각의 현재 설정을 읽어 보완용 JSON Patch를 생성한다.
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
5. 훅만 추가된 경우 앱이 Synced여도 훅이 실행되지 않을 수 있다. 동기화 결과에서
   PreSync Job의 리비전과 Succeeded를 확인하고 필요하면 전체 앱 동기화를 사용한다. [Argo CD 동기화 단계](https://argo-cd.readthedocs.io/en/stable/user-guide/sync-waves/)의
   훅이 실행되지 않는 선택 동기화는 사용하지 않는다. 웹의 PreSync만 쓰기 계정을 사용한다.
   별도 워커 앱의 PreSync는 동일한 웹 digest로 최대 약 2분 동안 이력 일치를 기다린 뒤
   구조를 다시 검사한다. Feature Store는 별도로 구조를 확인한다. 실패한 Job은 재시도 전까지
   보존한다. Argo 상태, 해당 Job 로그, 워커 준비 상태와 실제 티켓 목록을 차례대로 확인한다.

## PreSync 권한 사전 검사

웹 PreSync의 `apply platform`은 마이그레이션 잠금을 획득하고 기존 이력과 체크섬을
대조한 뒤, 미적용 버전 전체의 권한을 먼저 검사한다. 검사 실패 시 이력 테이블을
새로 만들거나 업무 테이블을 변경하지 않는다. 이미 반영된 버전의 DDL 권한은 요구하지 않는다. 서비스 권한은 매번 확인한다.
기본 워커의 `wait`와 Feature Store의 `check`는 이전과 같이 읽기 전용이다.

배포 전에 같은 이미지와 같은 배포용 계정을 사용하는 환경에서 아래 명령으로 권한만 확인할 수 있다.
기존 웹 PreSync에서 사용하는 `/run/db/dsn` 마운트를 그대로 사용한다. 접속 문자열을 인자나
CI 로그에 넣지 않는다. 별도 사전 검사는 읽기 전용이고 잠금을 획득하지 않으므로 실제 적용 시 다시 검사한다.

```bash
python -m config.db_release.runner preflight platform
```

예를 들어 `V0006__assignment_rules_v1.json public.company requires OWNER`가 나오면
현재 배포 계정이 그 테이블 소유자로서 작업할 수 없다는 뜻이다. 애플리케이션에서
데이터를 조회하거나 수정할 권한이 있어도 ALTER TABLE에는 소유자 권한이 필요하다.
V0006은 company, team, staff_assignment_policy의 소유자 권한과
permission의 INSERT(code,name), SELECT(code)를 검사한다. SELECT(code)는
중복 코드를 건너뛰는 ON CONFLICT 구문에 필요하다. 정책 테이블은 SQL과 같은 순서로
public, voc를 확인한다.

- 이력 계정과 업무 테이블 소유자가 다르면 DBA가 해당 버전의 대상과 체크섬을 먼저 검토한다.
  필요한 경우 승인된 소유자 작업 경로에서 같은 잠금과 이력 검사를 거친 뒤 해당 버전만 적용한다.
  기존 소유자로 실행한 DDL, 이력 기록과 전체 구조 확인은 한 트랜잭션으로 처리한다.
  오류가 나면 모두 롤백한다. 이후 원래 배포 계정으로 preflight를 재확인하고 동일 리비전을 동기화한다.
- 이 검사는 역할 전환이나 소유권 이전, 권한 부여를 수행하지 않는다. 운영 배포 계정은
  DBA가 설정한 `voc` 소유자 권한을 상속한다. 다른 소유자의 객체는 별도로 검토한다.
- 새 작업 종류나 고정 SQL을 추가할 때에는 `config/db_release/privileges.py`의 대상과
  권한 조건을 함께 검토한다. 미등록 작업은 차단한다. 이 검사는 스키마 접근·생성, 테이블·뷰·함수
  소유권, 지정된 컬럼과 트리거 등 알려진 권한을 확인한다. 데이터 정합성, 함수 실행 중 권한,
  RLS, 권한의 동시 변경, 잠금 및 최종 구조 일치는 실제 실행과 별도 검증이 필요하다.
- 격리 CI는 제한된 이력 계정으로 V0006 차단을 재현한다. 이력만 조회할 수 있는 계정의 재실행,
  컬럼 단위 권한, 두 정책 테이블 위치, 소유자 적용과 기존 동시성·롤백 시나리오도 검사한다.

## V0010 전체 티켓 보기 권한 등록

V0009까지 적용한 환경에서는 PreSync가 public.permission에 ticket.read.all을 추가한다.
기존 등록값과 사용자별 권한은 유지하며 누구에게도 자동으로 부여하지 않는다.
배포 이력 기록 권한 외에 public.permission의 INSERT(code, name)과 SELECT(code)가 필요하다.
테이블 소유권은 필요 없다. 배포 전 같은 계정으로 preflight를 실행한다.
적용 후에는 조회 권한이 있는 계정으로 다음 결과가 한 행인지 확인한다.

~~~sql
SELECT code FROM public.permission WHERE code = 'ticket.read.all';
~~~

## 기존 V0004 환경의 병합 전 준비

**기존 소유자의 권한 준비가 끝나기 전에 이 검사를 배포하면 웹 PreSync가 차단될 수 있다.**
기존 DB에서 배포 계정이 아래 두 객체의 권한을 부여할 수 없고 수집기 권한이 빠져 있으면,
두 객체의 소유자가 운영 변경 승인을 받은 뒤 대상 DB를 확인하고 저장소 루트에서 한 번 실행한다.

```bash
psql -X -v ON_ERROR_STOP=1 -f src/infra/web-delivery/prepare-v0004-service-access.sql
```

위 명령은 미리 설정된 소유자 접속 환경을 사용한다. 파일은 자동 마이그레이션에 포함되지 않는다.
소유권과 수집기 계정의 접속·스키마 권한을 확인한 뒤 한 트랜잭션으로 아래 권한만 부여한다.

| 객체 | 계정 | 권한 |
| --- | --- | --- |
| `voc.notion_form_contact` 테이블 | `mcp_notion` | SELECT, INSERT, UPDATE |
| `voc.notion_gmail_thread` 뷰 | `mcp_gmail` | SELECT |

적용 후 배포 계정으로 새 이미지의 `preflight platform`을 다시 실행한다. 부족한 권한은
`owner must grant` 메시지의 대상과 계정을 확인한다. 검사 통과 후 병합하고 웹과 워커의
PreSync 결과를 각각 확인한다. 기존 권한을 일괄 회수하거나 이력 행을 직접 추가하지 않는다.

## 테이블별 변경 권한과 서비스 접근 권한

- PostgreSQL 16에서 선택 컬럼·인덱스 추가 시 배포 계정에 유효한 소유권이 없으면
  DBA가 미리 구성한 해당 테이블 소유 역할 `vip_ddl_<스키마>_<테이블>`로만 전환할 수 있다.
  이 역할은 LOGIN, 상위 역할, 다른 업무 테이블·뷰·스키마·함수 소유권이 없어야 한다.
  DBA는 이전 소유자의 서비스 권한도 검토해 보존하고, 필요한 스키마 USAGE와 인덱스 생성 시
  CREATE를 확인한다. 배포 계정에는 해당 역할의 SET만 허용하고 INHERIT와 ADMIN은 주지 않는다.
  소유권·멤버십 변경은 별도의 DBA 작업이다. 배포기는 대상 문장에만 `SET LOCAL ROLE`을
  적용하고 즉시 원래 역할로 복귀한다. 여러 객체를 다루는 고정 SQL은 기존 소유권 검사를 유지한다.
- 새 테이블을 추가할 때 `src/backend/config/db_release/services.py`의 `POLICY`에
  계정과 필요한 권한을 함께 선언한다. 빈 튜플은 테이블 전체, 컬럼 목록은 해당 컬럼만 뜻한다.
  수집기 3종은 수집 감사와 스트림의 조회·삽입·수정이 필요하다. 웹은 스트림 조회와
  enabled·revision·state 수정만 필요하다. 분류 워커는 ticket의 manually_closed_at 조회와
  sentiment 수정, ticket_message의 body_version 조회를 검사한다. 전체 업무 권한의 감사 범위는
  이 명세보다 넓으며, 이미 부여된 추가 권한을 자동 회수하지 않는다.
- `preflight`는 기존 객체의 누락 권한과 부여 가능 여부를 읽기 전용으로 확인한다.
  `apply`는 구조 검사 후 누락된 SELECT·INSERT·UPDATE만 부여하고 유효 권한을 재확인한다.
  신규 객체도 이때 확인한다. 실패하면 DDL·이력·권한을 모두 롤백한다. 버전이 같아도 누락된
  권한은 복구한다. 계정 생성, 기본 권한 변경, 스키마 권한 부여는 하지 않는다.
- `wait`는 이력과 구조가 맞아도 서비스 권한이 부족하면 웹이 복구할 때까지 제한 시간 안에서
  재검사한다. 로그인 가능 여부·CONNECT·USAGE·객체 권한은 카탈로그로 검사한다.
  네트워크, 비밀번호, 행 수준 보안, 실제 데이터 처리 결과는 별도로 확인한다.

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

   새 테이블, 선택 컬럼, 일반 인덱스를 추가할 수 있다. 선택 컬럼에는 허용 값 목록
   `choices` 또는 같은 테이블의 참조 컬럼명 `references_self`를 지정할 수 있다.
   `create_unique_nonnull_index`는 한 컬럼의 NULL이 아닌 값에만 유일성을 적용한다.
   인덱스 생성은 쓰기를 지연시킬 수 있다.
   대형 테이블, 기존 값 변환, 삭제, 권한·함수·트리거·뷰 변경은 승인된 별도 작업으로 처리한다.
   기존 버전과 새 버전이 함께 동작하도록 먼저 구조를 확장하고 제거는 후속 배포로 분리한다.
2. CI와 같은 빈 격리 DB를 구성한다. `src/backend`에서 해당 격리 DB로 DATABASE_URL을 지정하고
   `python -m config.db_release.runner export platform` 출력을 검토한 뒤 platform.json을 갱신한다.
   다른 프로필도 각각 별도 기준 DB에서 생성한다. 실제 운영 차이를 없애기 위해 운영 구조로 덮어쓰지 않는다.
3. CI의 `verify-db-ci.sh`는 일회성 PostgreSQL 서비스를 사용한다. 전체 계약 비교 후
   전용 복제본에서 감사 테이블 복구, 의도적 인덱스 누락, 체크섬 변조, 동시 실행과 재시도를 검증한다.
   변경할 때마다 직전 버전의 DB에서 신규 버전으로 올리는 사례도 추가한다.

## V0003 상담사 회신 이력

`public.ticket_message`의 DDL 권한을 가진 배포 계정으로 실행한다. 기존 행은
`delivery_route`, `provider_thread_id`, `delivery_mailbox`, `delivery_recipient`,
`delivery_started_at`, `delivery_recorded_at`, `retry_of_message_id`가
모두 NULL로 유지된다. 동일한 실패 메시지에 연결된 재시도는 한 건만 허용한다.
컬럼이 이미 있으나 경로 CHECK나 자기 참조 FK가 누락된 경우 최종 구조 검사가
배포를 차단한다. 배포 전 복제본에서 잠금 대기와 인덱스 생성 시간을 확인한다.

PostgreSQL은 뷰 생성 시점에 `voc.agent_metrics` 내부의 `m.*`를 펼친다.
기존 DB에서 쓰이지 않는 일곱 컬럼은 뷰 내부 목록에 추가되지 않는다. 배포 검사는
V0003 기준 해시일 때만 기존 V0002 뷰의 정확한 해시도 허용한다. 뷰는 재생성하지
않으며 신규 DB의 CI는 전체 구조와 최신 뷰 해시를 엄격히 대조한다.

## 장애 대응

버전 파일명과 SHA-256, 적용 시각은 vip_release.history에 저장된다. 트랜잭션 자문 잠금과
5초 잠금 제한, SQL당 30초 제한을 사용한다. 이력 불일치·SQL 오류·최종 구조 불일치가 발생하면
해당 트랜잭션 전체를 롤백하고 앱 배포를 중단한다. 기존 앱은 유지한다. 원인을 해결하고
같은 리비전을 전체 동기화한다. 이미 커밋된 스키마는 앱 롤백 시 자동 삭제하지 않는다.
이력 변조나 기존 hook 제거로 통과시키지 않는다.

## 채널 제어와 재문의 서비스 권한

신규 DB는 bootstrap 완료 후, 기존 DB는 V0007과 Notion 재문의 테이블·뷰 적용 후에
DBA가 서비스 계정과 `voc` 스키마 USAGE를 확인한다. 아래 명령은 저장소 루트에서
승인된 DB 연결과 해당 객체 소유자 권한으로 필요한 항목만 실행한다.
웹 배포 hook이나 수집기 시작 시 자동 실행하지 않는다.

```sh
dir=src/infra/web-delivery
# voc.mcp_stream 소유자
psql -X -1 -v ON_ERROR_STOP=1 -v web_role=voc -f "$dir/channel_web_grants.sql"
psql -X -1 -v ON_ERROR_STOP=1 -v discord_role=mcp_discord -v gmail_role=mcp_gmail -v notion_role=mcp_notion -f "$dir/channel_collector_grants.sql"
# voc.notion_gmail_thread 및 voc.notion_form_contact 소유자
psql -X -1 -v ON_ERROR_STOP=1 -v gmail_role=mcp_gmail -v notion_role=mcp_notion -f "$dir/channel_intake_grants.sql"
```

역할명은 해당 환경의 실제 로그인으로 대체한다. 웹은 채널 조회와 Discord 폼의
`FOR SHARE`에 SELECT 및 일부 UPDATE가 필요하다. 스위치가 쓰는 세 열만 허용한다.
수집기는 등록·상태 보고를 위해 capture_owner가 검사하는 테이블 권한을 사용한다.
Gmail은 재문의 뷰만 읽고 Notion은 폼 연락처를 저장한다.
재실행해도 스트림 상태는 바뀌지 않는다. 기존의 과도한 권한을 회수하지는 않으므로
적용 전후 실제 로그인으로 테이블·열 권한을 대조한다. 객체를 삭제 후 재생성하면 다시 확인한다.
테스트 전용 `verify_channel_access.sql`은 임시 역할을 생성하므로 격리 CI에서만 사용한다.

## Agent 테이블의 배포 권한

PostgreSQL 16에서 웹 PreSync는 전용 로그인 역할인 `vip_release_writer`로
마이그레이션을 실행한다. 워커 PreSync는 `vip_release_reader`로 이력과 구조를 확인한다.
업무 테이블에 대한 일반 DML 권한만으로는 컬럼을 추가할 수 없다.

| 객체 | 소유자 | 배포 시 필요한 권한 |
|---|---|---|
| `voc.agent_call` | `vip_ddl_voc_agent_call` | 컬럼 추가 및 뷰 원본 조회 |
| `voc.agent_run` | `vip_ddl_voc_agent_run` | 컬럼·인덱스 변경 및 뷰 원본 조회 |
| `voc_monitor` 스키마 | `voc` | USAGE, CREATE |
| `voc_monitor.agent_decisions_calls` | V0009를 실행한 계정 | 뷰 생성 및 모니터링 계정에 SELECT 부여 |

각 테이블의 소유자는 로그인할 수 없다. 기존 소유자 `voc`와 배포 계정만 두 역할의 권한을
상속한다. PostgreSQL 16의 멤버십별 `INHERIT TRUE`를 사용하므로 NOINHERIT 로그인에도
적용된다. `SET FALSE`로 소유자 역할로의 전환은 허용하지 않는다. 소유권에는 두 테이블의
모든 데이터 조회·수정·삭제와 테이블 삭제, 접근 권한 재부여가 포함된다.
`voc_monitor`의 CREATE는 이 스키마에 다른 객체를 만들 수도 있는 권한이다.
배포용 Secret과 이미지 변경 권한을 제한한다.

### 새 환경에서 Agent 전용 소유자 준비

1. 격리된 Docker에서 `bash src/infra/web-delivery/test-agent-release-owners.sh`를 실행한다.
2. DBA가 V0008 적용 이력, 기존 소유자, 워커의 테이블·컬럼 권한, RLS 및 배포 계정의
   역할 멤버십을 대조한다. `agent_release_owners.sql`은 이 조건과 일치하는 환경에서만
   실행하는 1회성 준비 작업이다. 일반 배포에 포함하지 않는다. 짧은 배타 잠금이 필요하다.
   같은 이름의 역할이 이미 있으면 중단하고 해당 역할과 멤버를 확인한다.
3. 운영과 동일한 상속 구성이 필요하면 아래 복구 절차를 수행한다. 같은 이미지와
   배포 계정으로 `preflight platform`을 실행한다. 웹의 `apply platform`이
   원본 SQL과 이력 기록을 함께 처리한다. 이미 적용된 버전의 이력을 수정하지 않는다.
4. 웹 성공 후 워커의 `wait`와 목표 복제본, 신규 컬럼의 UPDATE 및 뷰의 SELECT를 확인한다.
   다른 테이블이나 기존 뷰를 변경하는 버전은 해당 객체의 소유권을 별도로 검사한다.

상속을 철회할 때는 배포를 멈추고 DBA가 종속 객체와 후속 마이그레이션을 먼저 검토한다.
복구 시 두 테이블을 기존 소유자에게 돌린 뒤 멤버십과 추가된 스키마 권한만 회수한다.
새 뷰의 원본 조회 권한 및 워커의 컬럼 권한을 다시 검증한다. 기존 역할을 일괄 삭제하지 않는다.

## 배포 계정 소유자 권한 복구

운영에서는 `vip_release_writer`가 DB 소유자 `voc`의 권한을 상시 상속한다.
`voc`가 현재 소유하거나 앞으로 생성하는 객체의 데이터 변경, DDL, 객체 권한 부여 및
소유자 권한으로 실행되는 함수 교체까지 가능하다. 멤버십은 PostgreSQL 클러스터 전체에
적용된다. 다른 DB에서 같은 역할을 공유하는지 먼저 확인한다. 배포 계정에는 역할 전환과
멤버십 재부여 권한을 주지 않지만 이 계정과 배포 이미지는 DB 소유자 수준으로 보호해야 한다.
`postgres` 소유의 수집 전환 테이블 등은 이 상속 범위에서 제외된다.

1. 배포를 일시 중지하고 PostgreSQL 16 이상 주 서버에서 `voc` DB와 역할, 객체 소유자,
   Agent 전용 멤버십 및 이력을 먼저 복원한다. 역할과 비밀번호는 이 SQL이 생성하지 않는다.
   기존 전용 소유자 구성을 복원한 경우 일회성 `agent_release_owners.sql`을 다시 실행하지 않는다.
2. DBA가 대상 연결을 확인한 뒤 저장소 루트에서 다음 명령을 실행한다.
   정상 멤버십은 유지하고 누락된 멤버십만 추가한다. 예상하지 못한 상위 역할,
   관리자 속성, 역할 전환 권한, 대상 객체 권한 누락이 있으면 전체 작업이 롤백된다.
   실패 시 원인을 검토한 뒤 다시 실행한다. PreSync나 웹 시작 명령에 이 SQL을 넣지 않는다.

   ```sh
   psql -X -v ON_ERROR_STOP=1 -d voc -f src/infra/web-delivery/restore_release_writer.sql
   ```

3. 아래 조회 결과가 한 행이고 순서대로 `true, false, false`인지 확인한다.
   배포 계정의 현행 이미지로 `preflight platform`을 재검증한 뒤 동기화를 재개한다.

   ```sql
   SELECT inherit_option, set_option, admin_option
   FROM pg_auth_members
   WHERE roleid='voc'::regrole AND member='vip_release_writer'::regrole;
   ```

4. 새로 추가한 상속만 철회할 경우 배포를 중지하고 후속 버전의 의존성을 검토한 뒤
   해당 권한을 부여한 DBA가 `REVOKE voc FROM vip_release_writer;`를 실행한다.
   기존 Agent 역할은 유지하고 배포 계정으로 사전 검사를 다시 수행한다.

`bash src/infra/web-delivery/test-agent-release-owners.sh`는 네트워크가 없는 임시 DB에서
복구 전후의 V0009~V0011 SQL 실행, 잘못된 역할·소유자 차단, 롤백, 반복 적용,
신규 객체 변경과 읽기 계정 격리를 확인한다.

### 웹 배포의 DB 검사 순서

웹 워크플로는 develop 병합, CI와 이미지 게시 검증 후 GitOps를 갱신한다.
`VIP_DB_PRESYNC=true`가 빠지면 승격 단계에서 중단한다. GitHub의 승격 성공은
GitOps 갱신을 뜻한다. 운영 배포 성공은 Argo CD에서 해당 리비전의 동기화와
애플리케이션 상태까지 확인한다.

1. Argo CD가 `vip-db-release`에서 기존 `vip-schema-web` PreSync Job을 실행한다.
2. `preflight` 초기화 컨테이너가 읽기 전용 트랜잭션으로 마이그레이션 이력과 필요한 권한을
   확인한다. 실패하면 같은 Pod의 `migrate`는 시작하지 않는다.
3. 성공하면 `migrate`가 같은 웹 이미지와 배포 계정으로 `apply platform`을 실행한다.
   잠금을 획득한 후 권한과 이력을 다시 검사하고 변경 및 구조 검증을 하나의 트랜잭션에서 처리한다.
4. 훅이 성공해야 웹 및 분리 워커 교체를 시작한다. 독립 워커 앱의 이력 대기와
   Feature Store의 읽기 전용 검사는 유지한다. 선택 동기화는 훅을 건너뛸 수 있어 사용하지 않는다.

실패 시 GitOps에는 새 버전이 기록되어 있어도 웹은 기존 버전을 유지한다.
클러스터에서 해당 Job의 Pod를 확인하고 실패한 컨테이너의 로그만 내부에서 점검한다.
원인을 해결한 후 전체 동기화를 다시 실행한다. 배포 계정의 권한이나 Secret을 GitHub에 복사하지 않는다.

기존 담당자 승인 표시가 포함된 GitOps 문서도 새 형식으로 교체한다. 새 워크플로는
개인 계정의 상태 게시를 기다리지 않는다. 전환을 확인하면 이전 버전의 Mac 확인 프로세스와
전용 저장소 변수를 제거한다. 전환 전 버전의 워크플로는 재실행하지 않는다.

## Agent 평가 저장소 최초 배포

현재 기준은 V0011 다음의 V0012__evaluation_v1.json과 V0013__evaluation_cases.json이다. 병합 직전에 최신 develop과
대기 중인 마이그레이션 번호를 대조한다. 이미 게시된 이력은 변경하지 않는다.
번호가 겹치면 아직 배포되지 않은 새 파일만 다음 연속 번호로 옮기고 업그레이드 검사를 반복한다.

### DBA 준비

1. Operator로 결과 기록 로그인 `vip_eval_writer`와 평가 대시보드 로그인
   `vip_eval_grafana`를 준비한다. DB CONNECT만 있는 전용 계정으로 시작한다.
   기존 서비스 역할을 상속하거나 슈퍼유저, DB CREATE 또는 기존 티켓 접근 권한을 주지 않는다.
   각 계정의 인증 정보는 Runner와 Grafana에서 따로 관리한다.
2. DBA가 대상 DB와 기존 객체 및 기본 권한을 확인한 뒤 최초 1회 아래 SQL을 적용한다.
   기존 동명 스키마가 있으면 소유권과 접근 범위를 확인하고 임의로 덮어쓰지 않는다.

```sql
BEGIN;
CREATE SCHEMA evaluation;
REVOKE ALL ON SCHEMA evaluation FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA evaluation TO vip_release_writer;
GRANT USAGE ON SCHEMA evaluation TO vip_eval_writer, vip_eval_grafana;
COMMIT;
```

3. 새 버전을 포함하는 웹 이미지에 vip-db-release 네임스페이스의 vip-db-platform
   Secret 키 dsn을 /run/db/dsn으로 마운트하고 읽기 전용 검사를 수행한다.

```bash
python -m config.db_release.runner preflight platform
```

4. 권한 누락이나 체크섬 오류가 있으면 배포를 보류한다. 통과하면 웹 PreSync가
   apply platform으로 테이블 5개와 뷰 3개를 생성하고 서비스 권한을 적용한다.
   정책 조회 계정은 별도다. 워커는 vip_release_reader로 wait platform을 수행한다.
   두 평가 계정의 evaluation 객체 권한과 public.ticket 및 public.ticket_message 직접 접근은
   열 단위와 상속된 권한까지 검사한다. 허용 범위를 넘으면 PreSync가 중단된다.
   권한을 자동 회수하지 않으므로 DBA가 원인과 다른 객체의 접근 범위를 확인한다.
5. 기존 데이터가 없는 신규 설치는 schema-order.txt로 동일한 SQL을 읽는다.
   이 경우 객체 소유자와 배포 역할이 다르면 PreSync가 중단될 수 있다. 최초 초기화부터
   평가 객체는 배포 역할 소유로 준비한다. 기존 환경에서 전체 초기화 SQL을 재실행하지 않는다.

### 격리 검증

Develop local release의 PostgreSQL 16 fixture에서 verify-db-ci.sh, verify-upgrade.sh
순으로 실행한다. 기존 정책과 이력, 신규 설치 구조, 직전 버전에서의 업그레이드,
반복 적용, 권한, 롤백을 확인한다. 후속 저장소 검증은 psycopg 3이 있는 환경에서
아래 명령으로 수행한다. fixture에서만 실행하고 검증 후 컨테이너를 폐기한다.

```bash
EVALUATION_TEST_DSN=postgresql://postgres:fixture@localhost/vip_upgrade_ci \
  python -m unittest evaluation.agent.tests.test_dataset evaluation.agent.tests.test_storage
```

상세 공개 기본값은 false다. 승인된 실행만 DBA가 해당 run_id의 detail_visible을
true로 바꿀 수 있다. 철회 시 false로 되돌리고 별도 보존 정책을 따른다.
실행 원본 대신 Collector가 검수된 공개 필드만 담은 display를 제공한다.

### V0013 평가 사례 조회

평가 대시보드 갱신 전에 V0013로 evaluation.v_evaluation_cases를 생성하고 vip_eval_grafana의 SELECT 권한을 확인한다.
모든 평가 사례를 조회하며, 완료 후 상세 공개를 승인한 합성 사례에 한해 원문과 채점 사유를 표시한다.
