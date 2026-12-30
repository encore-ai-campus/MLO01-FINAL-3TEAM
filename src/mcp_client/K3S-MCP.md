# Ticketz #419 채널별 수집 Client

## 적용 경계

로컬 K3s의 합성 데이터로 검증한 작업이다. 운영 전환은 별도 승인 대상이다. 기존 Discord Bot은 명령, 비공개 스레드, 초대, 삭제 감사, 접수 원본을 계속 담당한다. 별도 상담 Agent 워커와 상담사 발신 경로는 이 전환에서 제외한다.

### Gmail 주기 및 상태 확인 (#451)

DIRECT Gmail은 조회 완료 후 기본 600초를 기다린다. 소스의 poll_seconds가 우선하며
없으면 MCP_GMAIL_SECONDS를 사용한다. 재연결 시 인증 갱신은 즉시 처리하고 그 외 연결 실패는
최소 한 주기를 기다린다. 최근·과거 보정은 기본 1,800초다. readiness는 첫 성공 이후
두 주기 + 30초 이내의 성공을 요구하며 동기화 실패나 연결 해제 시 바로 해제한다.
상시 연결에서 소스별 도구 목록과 라벨 ID를 최대 한 시간 공유하며 재접속 또는 오류 시 폐기한다.
검색 한 번 안에서 중복된 스레드만 건너뛴다. ID만으로 새 답장을 판별할 수 없어 다음 검색은 다시 읽는다.
운영 확인 시 기존 gmail replicas=0, mcp-client-gmail replicas=1, sync_complete와
reconciled의 lane, tool_requests를 구분한다. 요청 횟수는 Google 일일 차감량과 다르다.

### 독립 이미지 빌드

저장소 루트에서 새 임시 경로를 지정한다. build.py는 허용한 파일만 복사하고 별도 디렉터리에서 collector.patch와 overlay를 적용한다. 원본 소스와 기존 이미지에는 변경이 없다. 원본 수정으로 패치가 맞지 않으면 빌드를 중단하고 변경분을 재검토한다. 테스트 모듈과 실험용 설정은 Dockerfile.dockerignore로 제한한다.

```sh
ctx="$(mktemp -d)/mcp"
python3 src/mcp_client/build.py "$ctx"
docker build -t ticketz419:mcp "$ctx"
```

### Discord 문의 폼 자동 배포 (#465)

`/문의하기`는 `voc-live/discord-forms-gateway`의 `discord` 컨테이너가 처리한다. 이 배포 경로는 같은 이미지를 사용하는 `mcp-client-discord`, Gmail, Notion과 기존 `runtime/discord`를 변경하지 않는다.

1. `.github/workflows/mcp-client.yml`은 PR에서 실제 amd64 이미지를 빌드하고 외부 통신 없이 문의 폼, 후속 첨부, 회신을 검사한다. PR에는 이미지 게시와 GitOps 쓰기 권한을 주지 않는다.
2. `develop`에 푸시될 때마다 패치와 overlay를 반영한 빌드 입력, Dockerfile, 빌드 스크립트와 워크플로를 마지막 GitOps 기록과 비교한다. 입력이 같으면 게시와 배포를 생략한다. 이렇게 하면 후속 병합으로 앞선 CI가 취소돼도 변경을 다시 감지한다.
3. 변경이 있으면 병합 PR과 같은 커밋의 Develop CI 성공을 확인하고 테스트한 이미지를 비공개 GHCR에 게시한다. 레지스트리와 업로드 결과의 digest, amd64, 커밋 라벨이 일치해야 한다.
4. 별도 작업이 `gitops-web-production`의 `mcp/discord-forms-gateway/deployment.json`만 갱신한다. develop 실행을 직렬화하고 최신 커밋과 기존 파일 버전을 다시 검사한다. 이미지와 배포 근거 외에는 관리하지 않는다. Argo CD가 기존 Deployment에 동기화한다. 현재 전략은 `Recreate`라 재시작 도중 접수가 잠시 중단될 수 있다.

#### 최초 한 번만 운영 연결

첫 GitOps 게시 후 승인된 운영 컨텍스트에서 저장소 루트를 기준으로 실행한다. 기존 Gateway, 이미지 풀 권한 및 Argo CD가 필요하다. GitHub Actions에 클러스터 자격 증명을 넣지 않는다. Argo CD 앱별 관리 리소스 목록과 추적 라벨(사용자 지정 키 포함), tracking-id를 확인해 다른 앱이 같은 Deployment를 관리하면 중단한다. 이미 연결했다면 이 절차를 반복하지 않는다.

병합 전에 연결할 경우 현재 운영 이미지와 동일한 digest만 초기 GitOps 파일에 기록한다. 게시 로그에서 해당 digest와 커밋을 대조하고 당시 빌드 입력으로 fingerprint를 계산한다. 별도 빌드 스크립트 도입 전에는 해당 스크립트의 입력 길이가 0이다. 초기 연결 후 기존 Pod UID와 이미지가 유지되고 GitOps와 일치하는지 확인한다. 이후 첫 자동 배포는 병합된 develop의 검증된 이미지로 진행된다.

```bash
set -euo pipefail
kubectl config current-context
git fetch origin gitops-web-production
work=$(mktemp -d)
tool=src/infra/registry/forms_gateway.py
path=mcp/discord-forms-gateway/deployment.json
git show "origin/gitops-web-production:$path" > "$work/deployment.json"
python3 "$tool" bootstrap > "$work/argo.json"
kubectl apply --dry-run=server --server-side -f "$work/argo.json" -o name
kubectl -n voc-live get deployment discord-forms-gateway -o json |
  GATEWAY_MANIFEST="$work/deployment.json" python3 "$tool" handoff > "$work/handoff.json"
cat "$work/handoff.json"
apply_gateway=(kubectl apply --server-side --field-manager=argocd-controller
  --force-conflicts --validate=false -f "$work/handoff.json" -o name)
"${apply_gateway[@]}" --dry-run=server
```

기존 이미지와 새 digest를 기록하고 Actions의 게시 결과와 대조한다. 기존 `kubectl-create`가 관리하던 이미지 필드를 넘기기 위해 검증한 최소 명세에만 `--force-conflicts`를 사용한다. 대상이나 리소스 버전이 바뀌면 중단하고 다시 확인한다. 아래 명령부터 운영에 반영된다. 새 Pod가 정상화된 뒤 자동 동기화를 등록한다.

```bash
"${apply_gateway[@]}"
kubectl -n voc-live rollout status deployment/discord-forms-gateway --timeout=5m
kubectl apply --server-side -f "$work/argo.json" -o name
```

#### 배포 확인과 복구

```bash
kubectl -n argocd get application vip-discord-forms-gateway
kubectl -n voc-live rollout status deployment/discord-forms-gateway --timeout=5m
kubectl -n voc-live get deployment discord-forms-gateway \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="discord")].image}{"\n"}'
```

- `Synced`, `Healthy`, 게시된 digest 일치를 확인한다. 테스트 채널에서 새로 연 `/문의하기` 폼에는 제목과 본문이 필수이고 첨부 입력이 없어야 한다. 기존 스레드의 후속 첨부와 답변은 유지한다.
- 중지하려면 GitHub Actions 저장소 변수 `VIP_FORMS_GATEWAY_PAUSED=true`를 설정하고 이미 실행 중인 승격 작업을 취소한다. 이미 게시된 GitOps 변경은 Argo CD가 계속 동기화할 수 있다.
- 최초 인계에 실패해 앱 등록 전이라면 위에서 기록한 이전 전체 이미지 주소로 `kubectl -n voc-live set image deployment/discord-forms-gateway discord="$PREVIOUS_IMAGE"`를 실행하고 롤아웃을 확인한다.
- 앱 등록 후에는 해당 앱의 자동 동기화를 일시 중지하고 진행 중인 동기화가 없는지 확인한다. GitOps 브랜치에서 위 파일만 마지막 정상 커밋의 내용으로 복원해 검토 후 반영하고, 해당 리비전을 수동 동기화한다. 공유 브랜치를 초기화하거나 최초 파일을 삭제하지 않는다.
- 정상 GitOps 이력이 아직 없는 첫 배포라면 동기화를 중지한 상태에서 위 `set image` 명령으로 이전 이미지로 복원한다. `kubectl -n voc-live rollout status deployment/discord-forms-gateway --timeout=5m`과 이미지 조회로 복구를 확인한다. 문제가 있는 GitOps 버전을 다시 동기화하지 않는다.
- 원인을 수정한 뒤 중지 변수를 해제하고 최신 develop 워크플로 전체를 다시 실행한다. GitOps의 수정된 버전을 검토하고 수동 동기화로 정상 동작을 확인할 때까지 앱의 자동 동기화를 중지해 둔다. 이후 자동 동기화를 재개한다.

### GitOps 생성

src에서 다음 명령으로 채널 하나의 파일을 생성한다. IMAGE_DIGEST는 검증된 vip-mcp-client 이미지의 sha256 digest다. DB_PEER에는 대상 PostgreSQL Pod의 podSelector 또는 승인된 DB 주소의 ipBlock을 JSON으로 지정한다.

```sh
python infra/registry/mcp_delivery.py discord "$IMAGE_DIGEST" v1 "$DB_PEER" ./out
```

- discord, gmail, notion을 따로 생성한다. 기본 replicas는 0이다. 승인된 채널만 --activate로 1을 생성한다. 이미지와 설정 버전을 함께 기록한다.
- bootstrap 아래의 NetworkPolicy 및 Argo CD 권한과 Application은 운영 담당자가 관리한다. Application은 mcp/mcp-client-채널/deployment.json만 본다. 기존 runtime 경로에 파일을 덮어쓰지 않는다. 최초 Deployment 생성과 ConfigMap, 인증정보, PVC는 사전 준비 대상이다.
- 이미지 게시는 자동 전환을 유발하지 않는다. 별도 승인 후 선택한 채널의 deployment.json만 gitops-web-production의 같은 상대 경로에 반영한다. 기존 runtime/images.json과 runtime 하위 파일은 변경하지 않는다. 복귀할 때는 이전 digest와 새 세대 설정을 사용한다.
- Deployment는 채널별 Recreate, ServiceAccount 토큰 미사용, 기본 인바운드 차단이다. CPU·메모리는 시작값이다. DNS, DB, Discord 내부 18767 또는 외부 HTTPS를 허용한다. 외부 HTTPS는 도메인별 제한이 필요하면 별도 egress 제어를 적용한다.
- Discord Bot 라벨 app=discord를 확인하고 discord_service()의 ClusterIP와 정책을 검토한다. 기존 NetworkPolicy가 허용하는 경로와 Bot의 다른 수신 포트를 함께 점검한다. 비허용 Pod가 접속할 수 있거나 필요한 기존 통신이 막히면 전환하지 않는다.

### #374 노드 배치와 전환 검증

세 Client의 Deployment는 `kubernetes.io/hostname=vip-k3s-02`에 가중치 100을 주는
`preferredDuringSchedulingIgnoredDuringExecution`을 사용한다. 가중치는 배치 점수에 반영되며
실제 배치는 다른 점수와 자원, taint, 볼륨 제약에 따라 달라진다. 기존 Bot과 DB Worker는 변경하지 않는다.
2번 노드가 복구돼도 이미 실행 중인 Pod는 자동 이동하지 않는다.

1. 격리 K3s에서 세 채널의 비활성 설정과 활성 설정을 생성한다. 초기 replicas 0, 활성 시 1,
   Recreate, nodeName·강제 선택 조건 없음, 채널별 Secret 분리를 확인한다.
2. 두 노드가 모두 적합한 상태, 2번 노드를 신규 배치에서 제외한 상태, 제한을 해제한 상태에서
   각각 시험 Pod를 새로 생성하고 노드명과 Ready 상태를 기록한다. 운영 노드에서는 이 시험을 하지 않는다.
3. Gmail·Notion의 OAuth PVC가 단일 노드에 고정돼 있으면 다른 노드에서 재기동하지 못할 수 있다.
   승인된 저장소로 재마운트, 테스트 토큰 갱신 및 재시작 후 읽기까지 확인한 뒤 전환한다.
4. 합성 데이터가 티켓까지 처리된 후 lab runner에서 `python -m collector.k3s_lab.handoff transfer`를
   실행한다. 기존 Gmail 인계 시험의 다음 배치까지 처리한 뒤 같은 모듈의 `verify`를 실행한다.
   전환 전 세 채널의 event_id별 Bronze 원본, Silver 발신자·대화, 고객사·채널·티켓 ID를
   해시로 비교한다. 새 이벤트는 허용하되 기존 이벤트 누락, 목적지 변경, 미완료 적재가 있으면 실패한다.
   새 이벤트 수와 파일 원문은 아래 verify_archive 절차로 따로 대조한다.

2026-12-29 격리 시험에서는 K3s v1.33.6+k3s1 두 노드에서 세 Deployment 모두 서버 측 dry-run을
통과했다. 배치 시험에는 동일한 자원 요청과 배치 규칙을 유지한 pause 컨테이너를 사용했다.
세 Pod 모두 2번 → 1번 → 2번으로 재배치됐다. OAuth PVC와 실계정은 이 시험에서 제외했다.
별도 PostgreSQL 시험에서 기존 Discord·Gmail 5건의 이력을 유지하고 Notion 합성 페이지 1건을 추가했다.
이후 페이지 수정과 재조회로 추가 발행된 이벤트는 0건이었다.

## 승인 계약

Host(#391·#410 연동)는 고객사·채널·연결·스트림별 허용 Tool과 인자, 필드 경로, 인증 참조, 이력 범위, 승인자와 버전을 관리한다. 수집 Agent는 마스킹한 예시에서 후보와 근거만 제안한다. 실제 커서나 인증값은 전달하지 않는다. 관리 화면(#403)은 채널 중지를 요청하고 Host가 쓰기 소유자를 stopped로 전환한다. 변경 불가능한 버전별 설정을 사용한다. 동적 설정과 동시 적용하지 않는다.

mcp-client-채널-버전 ConfigMap에는 mcp-sources.json 배열과 policy.json을 둔다. policy 키는 company/connection/stream이다.

```json
{"encore/team-discord-forms/inquiries":{"enabled":true,"version":"v1","history":"include","generation":3}}
```

mcp-client-채널-db Secret의 url에 해당 채널 전용 DB 계정을 지정한다. OAuth 파일은 갱신과 재시작을 위해 채널별 암호화된 쓰기 가능 PVC를 /oauth/gmail 또는 /oauth/notion에 마운트한다. 운영 토큰을 Git에 저장하지 않는다.

- Discord는 양쪽에 DISCORD_MCP_NAMESPACE를 지정하고 전용 CA와 서버·클라이언트 인증서를 각각 /tls/ca.crt, /tls/tls.crt, /tls/tls.key에 둔다. Client Secret 이름은 mcp-client-discord-tls다. endpoint는 https://discord-forms-mcp.voc-live.svc:18767/mcp 형식이다. 환경변수를 생략하면 기존 루프백을 유지한다. Bot 토큰은 Client에 주지 않는다.
- Gmail은 기존 company, 소문자 gmail_legacy_mailbox, gmail_label VOC, 동일 OAuth 주체, 원본 Message ID와 Thread ID를 대조한다. historyId를 MCP 초 단위 커서에 복사하지 않는다. 경계 중첩 조회와 과거 구간 재대조를 모두 사용한다. include는 과거 미수집 메일까지 승인한 경우에만 사용한다.
- Notion은 고객사별 OAuth, 승인된 View URL과 수정 시각 등 필드 매핑을 검토한다. 동일 데이터베이스의 다른 View도 중복 소유하지 않는다. include는 과거 문의 포함, baseline은 전체 조회 완료 시점까지의 페이지를 스냅샷으로만 보존한다. 이후 수정은 집계하고 재등장한 ID를 다시 발행하지 않는다. 기준 스냅샷 도중 신규 페이지가 포함될 수 있어 경계 대조가 필요하다.

## 인계와 복귀

1. 기존 #423 배포 절차는 유지한다. 전환 승인 후 관리자가 src/infra/registry/capture_transfer.sql로 voc.capture_owner와 트리거를 별도로 설치한다. 수집 계정에는 소유권 테이블 SELECT만 허용한다. #407 열과 인덱스, #408 감사 및 #417 후속 문의 트리거 권한과 소유권 인계 트리거의 활성 상태는 capture_owner.preflight에서 점검한다. 테스트용 권한을 운영에 그대로 복사하지 않는다.
2. 기존 수집기가 쓰는 원본은 legacy 1세대로 등록하고 기존 이미지의 쓰기 종료와 재기동 방지를 확인한다. 기존 이미지는 세대 검사를 지원하지 않는다. CAPTURE_LEGACY_GENERATION=1과 DISCORD_FORM_SERVER=1은 호환 코드가 포함된 이미지에서만 의미가 있다. Discord는 별도 승인된 Bot의 내부 mTLS 서버 준비 전까지 전환하지 않는다. 별도 검사 Pod에서 python -m collector.mcp_preflight --discord-read로 인증 및 읽기 전용 Tool을 확인한다. 다른 채널은 --discord-read를 생략한다. 검사 결과의 source_key와 approved_config를 승인 자료와 대조한다.
3. 기존 조회를 멈추고 처리 중 작업과 대기열을 비운다. 원본별 커서, 미처리 ID, 중복 건수, 마지막 수집 시각을 기록한다. 관리 역할은 source_key와 이전 세대를 조건으로 writer를 stopped로 바꾸고 세대를 1 올린다. 영향 행이 1개인지 확인한다. 진행 중 DB 트랜잭션은 공유 잠금으로 보호한다. 소유권 행을 삭제하거나 세대를 재사용하지 않는다.
4. 다음 세대로 mcp와 승인된 해시를 함께 설정한다. 위 예시에서는 3세대다. Bot은 DISCORD_FORM_MCP=1로 접수 원본을 먼저 저장한다. 기존 Bot을 중복 기동하지 않는다. Recreate 중 접수 공백이 허용되지 않으면 전환을 보류한다. 준비 검사만으로 쓰기가 열리지 않는다. 권한 누락 또는 관리자 중지 시 수집 루프를 중단한다.
5. 누락·중복, 발신자 불일치, 티켓 분리, 미처리 증가, 인증 실패가 있으면 다음 채널 전환을 중단한다. 원본 ID와 event_id로 Tool 응답, 큐, Bronze 원문과 파일, Silver, 티켓 메시지를 대조한다.
6. 복귀 전 Discord pending_root와 reply_target을 비우거나 원래 ID를 보존한 복구 계획을 검증한다. 신규 조회 중단 후 stopped 4세대, 신규 replicas 0, 쓰기 종료 확인, legacy 5세대 순으로 진행한다. 기존 수집기의 세대도 갱신한다. Gmail historyId 만료 시 VOC 전체를 대조한다. Notion은 stopped를 유지하고 스냅샷과 티켓을 지우지 않는다. 이전 이미지로 돌아갈 때도 세대 번호를 올린다.

## 로컬 검증

k3s_lab/setup.py는 일회용 lab419 네임스페이스의 runner에서만 실행한다. 합성 전용 PostgreSQL과 DB Worker, Flink PostgresQueueJob을 먼저 준비한다. voc_queue에 schema-order.txt를 적용하고 실험용 queue_experiment_requests 뷰를 standardize_queue_requests에 연결한다. 테스트용 자격 증명과 발급한 하루짜리 인증서는 해당 클러스터 밖에서 사용하지 않는다.

runner에서 python -m collector.k3s_lab.setup으로 /tmp/lab419.json을 한 번 생성한다. 로컬 K3s에만 적용한다. MCP 이미지 태그는 ticketz419:mcp다. DB Worker는 기존 Dockerfile로 빌드한 ticketz419:legacy를 사용한다. 단일 노드 로컬 실험에서만 overlay/k3s_lab/archive.yaml로 원본 저장 볼륨을 준비한다. Discord는 별도 Pod의 인증된 내부 MCP Server에 접속한다. Gmail·Notion은 OAuth와 공급자 주소를 테스트용으로 대체하고 각각 루프백 MCP Server에 tools/call을 보낸다. python -m collector.k3s_lab.verify로 이벤트, 발신자, 동일 티켓 연결을 확인한다. 상담사 발송을 모사한 DB 기록을 만든 뒤 테스트 Bot의 /tmp/after-reply 파일을 생성하면 세 번째 Discord 문의가 들어온다.

실측값은 합성 부하에서 얻은 관찰값이다. 동기화 로그의 elapsed_ms는 Tool 호출과 수집 처리 시간이며 고객 발신부터 티켓 생성까지의 지연과 구분한다. 장애 중에는 마지막 성공 시각, 큐 적체, 복구 이후 원본 ID 집합을 함께 본다.

### 2026-12-29 로컬 검증 기록

기준은 develop 68d29ea와 #419 작업 파일이다. Docker Desktop의 단일 K3s v1.33.6+k3s1 노드, PostgreSQL 16, 기존 DB Worker와 Flink PostgresQueueJob을 사용했다. 팀 서버에는 접근하지 않았다.

| 확인 대상 | 결과 |
|---|---|
| 수집·승인·이력·장애 회귀 | 85개 통과 |
| GitOps 생성·기존 runtime·Agent 회귀 | 10개 통과 |
| PostgreSQL 시나리오 | test_ticket_projection, test_discord_form_intake, test_agent_intake 통과. 마지막 테스트는 접수 fixture를 먼저 커밋한 별도 테스트 DB에서 실행 |
| 합성 입력 | Discord 3건, Gmail 1건, Notion 1건. 서로 다른 event_id 5개, Bronze와 원본 JSON 파일 5개 일치, Silver 및 고객 티켓 메시지 5건, 티켓 3개. 잔여 큐와 실패 0건 |
| Discord | 첨부만 있는 10000, 10001 및 상담사 답변 모사 후 10002가 같은 티켓에 연결. 미처리 및 recontact_pending_at 확인. 허용 Client의 mTLS 읽기 검사 성공, 비허용 runner의 TCP 접속 거부 |
| 복구 | Notion 감사 권한 회수 중 Gmail 동기화 지속. 권한 복원 후 Notion 동기화 재개. Discord Client 재기동 후 기존 이벤트 중복 없음 |
| 동기화 시간 P95 | 재배포 전 로그의 성공 주기 기준 Discord 접수 283ms(11회), Gmail 751ms(75회), Notion 297ms(76회). 빈 조회 포함 |
| CPU 및 메모리 | 최종 Client 컨테이너 단일 표본 Discord 306m·79Mi, Gmail 214m·88Mi, Notion 229m·95Mi. 공급자 모사 컨테이너 제외 |
| DB 연결 | 활동 스냅샷에서 전용 Client 역할 0개, DB Worker·Flink 공용 테스트 역할 2개. 단기 연결의 최대 동시 수는 미측정 |

초기 Flink 실험 뷰 누락과 Discord 후속 문의 트리거 권한 누락을 수정했다. 초기 3건의 capture부터 Silver 완료까지 61.705~79.795초가 걸렸다. 이후 Discord 후속 2건은 1.334초와 1.379초였다. K3s 일시 정지 중 Flink heartbeat 제한을 초과했고 재기동 후 처리가 복구됐다. 이 표본으로 운영 용량이나 정상 상태 종단 P95를 판단하지 않는다. 실제 OAuth, 기존 수집기와 비교한 부하 시험, 운영 Bot 교체 공백과 팀 네트워크 정책은 검증 범위 밖이다.

### 추가 부하 검증과 PR 점검

별도 로컬 K3s v1.33.6+k3s1 노드에 CPU 4개, 메모리 6GiB 한도를 설정했다. 최초 검증용 4건을 제외하고 세 채널에 각각 180건씩 총 540건을 투입했다. 각 회차의 원본 ID 집합, outbox 건수, Silver 완료 시각과 발신자 존재 여부, 티켓 메시지 연결을 검사했다. 모든 회차에서 누락과 중복은 0건이었다. 전체 파일 내용 및 발신자 값의 일치 검사는 앞의 소규모 시험에서 수행했다.

아래 P95는 합성 입력을 공개한 DB 시각부터 수집기가 이벤트를 만든 시각까지의 초 단위 지연이다. 적체는 이벤트가 생성된 뒤 Silver와 티켓 연결이 완료되지 않은 건수의 관측 최댓값이다. DB 연결은 전용 Client 세 계정의 합계를 약 0.2초마다 표본 추출했다. 짧은 연결이 빠질 수 있다.

| 실험 | 투입 | Discord P95 | Gmail P95 | Notion P95 | 최대 적체 | DB 연결 최대 표본 | 장애 해제 후 전체 완료 |
|---|---:|---:|---:|---:|---:|---:|---|
| 정상 동시 투입 | 180 | 2.623 | 3.190 | 1.733 | 158 | 1 | 투입 후 7.56초 |
| Discord 429 | 90 | 35.836 | 0.365 | 2.148 | 30 | 2 | 22.88초 |
| Discord 응답 3초 지연 | 90 | 6.014 | 2.544 | 4.161 | 48 | 1 | 해제 전 처리 완료 |
| Notion 큐 INSERT 권한 회수 | 90 | 1.773 | 2.717 | 19.775 | 44 | 1 | 7.45초 |
| Notion 재인증 요구 모사 | 90 | 2.809 | 2.414 | 56.010 | 60 | 2 | Pod 재기동 포함 42.44초 |

정상 시험 중 kubectl top의 Client 표본은 Discord 249m·108Mi, Gmail 269m·80Mi, Notion 330m·79Mi였다. 정상 입력부터 Silver 완료까지의 P95는 각각 6.880초, 7.445초, 5.346초였다. 인증 장애는 NotionReauthorizationRequired를 주입했다. 인증 복구 후 300초 재시도 대기를 기다리지 않고 해당 Deployment만 재기동했다. 이 결과는 자동 인증 복구 시간을 의미하지 않는다. 429와 인증·DB 장애 중 나머지 두 채널은 각 30건씩 완료했다.

재현 시 runner에서 python -m collector.k3s_lab.load 명령에 누적 건수와 모드를 차례대로 준다. 순서는 60 normal, 90 429, 120 delay, 150 database, 180 auth다. auth는 fault cleared 출력 후 테스트 Notion Deployment만 재시작한다. 실험용 fixture는 vendor와 Bot의 합성 데이터 크기를 lab_load에서 읽는다.

### Gmail 롤백 및 재인계 최종 검증

develop 68d29ea에서 위 장애 실험과 독립된 새 DB를 사용해 최초 4건과 3회에 걸친 채널별 60건씩 총 544건을 대조했다. 기존 서버나 실제 계정에 접속하지 않았다.

| 구간 | Gmail 신규 입력 | 수집 시각 P95 | 확인 결과 |
|---|---:|---:|---|
| MCP 1세대 | 60 | 3.833초 | 실제 루프백 MCP 호출, Silver 완료 P95 6.322초 |
| 기존 수집기 3세대 | 60 | 1.338초 | 기존 1건을 겹쳐 조회한 뒤 60건만 저장, historyId 9000에서 9060으로 진행 |
| MCP 5세대 | 60 | 1.403초 | 재조회 시 추가 발행 0건, 새 입력의 Silver 완료 P95 4.629초 |

기존 수집기는 합성 HTTP 응답을 사용한 save_gmail_page 직접 호출이다. MCP 경로는 4초 폴링 대기와 루프백 통신을 포함한다. 측정 구간과 입력 시점이 달라 이 수치로 성능 우열을 단정할 수 없다. 두 인계 사이에는 각각 stopped 세대를 거쳤다. 3세대의 지연 쓰기가 거부됐고 5세대에서 기존 historyId는 9060을 유지하면서 MCP 커서만 전진했다. 최초 1건을 포함한 Gmail 181건의 Message ID, Thread ID, 발신자, 수집 경로와 티켓 연결을 확인했다.

세 채널의 event_id 544개를 원본 식별자로 다시 계산했다. 원본 JSON 파일과 Bronze 544건이 일치했고 Silver와 티켓 메시지 연결도 544건이었다. 티켓은 363개였으며 Discord 182건은 같은 티켓이었다. 중복·누락·미발행·실패는 0건이다.

재현하려면 새 로컬 실험 DB에서 초기 4건의 처리가 끝난 뒤 runner에서 다음 순서로 실행한다.

1. python -m collector.k3s_lab.load 60 normal
2. python -m collector.k3s_lab.handoff transfer
3. 기존 mcp-client-gmail-v1의 policy.json에서 해당 원본의 generation만 5로 바꾼 mcp-client-gmail-v5 ConfigMap을 새로 생성한다. 테스트 Gmail Deployment의 config 볼륨 참조만 교체한다. Ready 및 첫 동기화 추가 저장 0건을 확인한다.
4. python -m collector.k3s_lab.load 180 normal
5. python -m collector.k3s_lab.handoff verify

### 전용 이미지 분리 후 검증

develop 18ff72c와 동일한 기존 수집기, DB Worker 및 배포 코드로 검사했다. MCP 변경분은 임시 경로에서 적용해 ticketz419:mcp로 빌드했다. DB Worker는 ticketz419:legacy를 사용했다. 기존 수집기에서 세대 검사를 자동으로 제공하지 않는다. 인계 시험의 기존 쓰기는 세대 검사가 포함된 호환 코드와 합성 응답으로 모사했다.

- 로컬 K3s에서 수집·매핑·소유권 105개와 배포·PreSync 22개를 통과했다. #423 플랫폼 계약에 기존 객체 누락과 변경이 없었다. 추가 객체는 실험 DB와 인계용 테이블 등이다.
- Pod 임시 파일시스템으로 시작한 첫 실험은 DB Worker 교체 전 3건의 파일을 보존하지 못했다. 실험 전용 archive.yaml로 /data를 연결하고 새 DB로 재실행했다. 운영 스토리지는 변경하지 않았다.
- 최초 4건, 인계 전후 3회 각 180건, 장애 시험 4회 각 90건을 합쳐 904건을 대조했다. Gmail 181건에서 양쪽 커서와 티켓을 확인한 뒤 추가 장애 시험을 시작했다. Discord 첨부 전용 문의가 같은 티켓에 연결됐다.
- 누적 180건까지 앞의 인계 순서를 사용한 뒤 load에 210 429, 240 delay, 270 database, 300 auth를 차례로 지정했다. 429 해제 후 23.29초, DB 권한 복구 후 9.80초에 해당 회차가 완료됐다. Discord 응답 지연 중에도 90건이 모두 완료됐다. Notion 인증 오류 해제 후 해당 Deployment를 재시작해 41.41초에 완료했다. 실제 OAuth 계정의 자동 복구 시험은 제외했다.
- 인증 장애 시험 중 기존 Python 상태 검사에서 제한 시간 4초를 초과해 Discord와 Gmail 컨테이너가 각각 한 번 재시작됐다. 상태 파일의 30초 만료 기준을 유지하면서 SDK와 DB 모듈을 로드하지 않도록 검사 명령을 변경했다.
- 상태 검사 변경 후 누적 330 normal로 90건을 추가했다. 전체 처리 시간은 3.73초였다. 360 auth로 다시 90건을 투입했다. 인증 오류 해제와 Notion 재시작 후 42.77초에 시험이 완료됐다. Discord와 Gmail은 각각 30건을 처리했고 두 컨테이너의 재시작 횟수는 0이었다.
- 세 Deployment와 NetworkPolicy는 로컬 K3s 서버 측 dry-run을 통과했다. 세 채널의 mcp_preflight와 합성 Discord 내부 mTLS 읽기를 확인했다. GitHub Actions 실행과 GHCR 게시, 운영 GitOps 반영은 수행하지 않았다.
- DB Worker 재생성 전후 각각 verify_archive.py를 DB Worker의 python - 1084에 표준입력으로 전달했다. event_id와 원본 파일, Bronze, Silver, 티켓 메시지가 1,084건 모두 일치했다. Discord 362건은 한 티켓에 연결됐고 Gmail과 Notion은 각각 361건이었다. 세 Deployment가 각각 Ready 1개인 상태를 확인하고 실험 클러스터를 중지했다.

## Gmail 신규 문의만 전환하는 경우

- 계정 전환 시 기록한 수신 시작 시각을 Unix 밀리초 정수 `gmail_since_ms`로 고정하고 policy의 `history`를 `since`로 지정한다. 실시간, 중첩, 복구 조회 모두 VOC 라벨과 internalDate 경계를 검사한다. 기존 historyId는 복사하지 않는다.
- 제목과 본문, 대화 ID는 Gmail MCP에서 읽는다. 신규 이벤트만 동일 계정의 gmail.readonly 권한으로 Gmail API metadata를 조회해 Message-ID, Reply-To, In-Reply-To, References를 보완한다. ID나 스레드가 다르면 저장하지 않는다. 발송 권한은 웹에만 둔다.
- Gmail 배포에는 `mcp-client-gmail-oauth-key` Secret의 key와 전용 PVC를 분리한다. 임의의 Fernet 키를 한 번 생성하고 Pod 교체 시 유지한다. 키 파일을 MCP_GMAIL_KEY_FILE로 마운트한 상태에서 collector.mcp_auth._save로 초기 인증 파일을 기록한다. 기존 평문 파일을 그대로 마운트하지 않는다. 갱신 시 임시 파일에도 암호문만 쓴다. 키 분실 시 재인증이 필요하다.
- 로컬 경로 PV를 사용하면 최초 배치 노드 장애 시 다른 노드로 자동 이동하지 않는다. 기존 수집기를 중단하기 전 같은 볼륨으로 Pod를 재생성하고 토큰 갱신, 계정과 VOC 조회, 전용 DB 역할의 preflight를 확인한다.
