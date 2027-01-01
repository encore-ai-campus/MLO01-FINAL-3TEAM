# Discord에서 PR·CI·배포 결과 확인하기

| 메시지 | 전송 시점 | 기본 표시 내용 |
|---|---|---|
| PR 생성·병합 | `develop` 대상 PR이 열리거나 병합됐을 때 | PR 번호·제목·브랜치·작성자 또는 병합자·PR 링크 |
| CI 실패·취소 등 | 개발 검증이 성공 이외의 상태로 끝났을 때 | 브랜치, 커밋, 실행 회차, 실패한 작업과 실행 링크 |
| 운영 배포 준비 실패 | develop 푸시의 GHCR 작업이 실패하거나 시간 초과 등으로 중단됐을 때 | 사전 검사·이미지 게시·GitOps 반영 단계, 커밋, 실행 회차와 링크 |
| 운영 서버 배포 실패 | Argo CD 작업 실패·오류, Degraded, 비교·설정·동기화 오류 | 상태별 점검 항목과 GitOps 링크 |
| 운영 서버 배포 지연 | 동일 작업이 처음 관측된 후 15분 동안 동기화·복제본 준비가 끝나지 않았을 때 | 리비전과 점검 항목, 검증 가능한 경우 실행 링크 |
| 운영 서버 배포 복구 | 실패 또는 지연 알림 이후 웹과 순화 워커의 정상 배포를 확인했을 때 | 완료 알림과 같은 상세 정보 |
| 운영 서버 배포 완료 | Argo CD와 웹·순화 워커 배포가 모두 정상일 때 | 서비스별 준비 수, PR, 커밋, 한국 시간, 배포 소요 시간, 이미지, GitOps 리비전과 실행 링크 |

PR 생성·병합 알림은 유지한다. PR 및 develop 검증 성공과 이미지 게시만으로는 성공 메시지를 전송하지 않는다. 운영 완료 알림은 웹과 순화 워커 공동 배포에만 해당한다. 별도 학습·추론 이미지 게시와 구형 Mac 배포기는 대상에서 제외한다.

## 설정

1. 팀 내부 Discord 서버 설정의 **연동 → 웹후크**에서 CI/CD 전용 텍스트 채널을 선택하고 URL을 복사한다. 기본 웹후크 URL을 그대로 사용한다. 주소에는 쓰기 권한이 있는 토큰이 들어 있으므로 채팅·커밋·이슈에 붙여넣지 않는다. [Discord 공식 안내](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)
2. 저장소의 **Settings → Secrets and variables → Actions**에서 `DISCORD_CICD_WEBHOOK_URL`을 Repository secret으로 등록한다. [GitHub 공식 안내](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)
3. 알림 워크플로가 기본 브랜치 `main`에 병합되면 **Actions → Discord notifications → Run workflow**에서 `main`을 선택해 연결을 확인한다. 같은 워크플로가 `develop`에도 병합된 뒤에는 `develop`을 선택해도 된다. 두 경우 모두 테스트 메시지 한 건만 보내며 CI나 배포는 시작하지 않는다. GitHub의 *Settings → Webhooks*에 URL을 추가할 필요는 없다.

## PR 알림 적용과 검증

[GitHub 공지](https://github.blog/changelog/2026-12-02-github-actions-will-block-pull-request-target-by-default-in-affected-public-repo/)에 따라 2026년 12월 2일부터 별도 허용 정책이 없는 공개 저장소에서는 `pull_request_target`이 차단된다. 실행 결과가 `startup_failure`이고 작업이 0개라면 웹후크 호출 전에 중단된 것이다. 이 구성은 저장소나 조직의 실행 정책을 변경하지 않는다.

1. **기본 브랜치 `main`의 알림 파일을 먼저 반영한다.** [발송 워크플로](../.github/workflows/discord-events.yml)는 `workflow_run`에서 기본 브랜치의 알림 코드만 읽는다. 기존 `develop`의 작업이 완료돼도 기본 브랜치에 구버전이 남아 있으면 새 이벤트를 처리하지 못한다.
2. **`develop`에 동일한 변경을 반영한다.** [PR 신호 워크플로](../.github/workflows/discord-pr-signal.yml)는 `develop` 대상 PR 생성과 `develop` 푸시만 받는다. 저장소 권한·시크릿·체크아웃·아티팩트 없이 실행한다. 신호가 처음 성공하면 발송기는 GitHub API의 커밋별 PR 목록을 조회한다. PR 생성은 열린 상태와 출발 저장소·브랜치·커밋을, 병합은 대상 저장소·브랜치와 병합 커밋을 확인한다. 대상이 하나로 확정된 경우에만 알린다.
3. 다음 실제 `develop` 대상 PR에서 **Discord PR signal → Discord notifications** 실행과 PR 번호가 일치하는 생성·병합 메시지 각 한 건을 확인한다. 새 커밋 추가, 병합하지 않고 닫기, PR과 무관한 직접 푸시 및 신호 재실행은 PR 알림을 보내지 않는다. 뒤늦게 끝난 생성 신호의 PR이 이미 닫혔거나 다른 커밋으로 갱신됐어도 전송을 생략한다. 포크 승인 대기나 병합 충돌로 신호가 실행되지 않으면 생성 알림도 전송되지 않는다.

로컬에서는 `ruby .github/discord-notifications/test_notify.rb`로 신호 필터와 발송 형식을 검증한다. 이 명령은 실제 Discord에 전송하지 않는다. 수동 연결 확인은 별도의 테스트 메시지를 한 건 발송하므로 PR 이벤트 대조와 구분한다.

## 운영 배포 확인기 설치

1. `develop`에 승격 코드와 알림 코드를 병합한다. 두 Deployment를 함께 관리하는 VIP_SOFTENING_AUTO_PROMOTE 설정이 켜져 있어야 한다. 운영 관리자만 `voc-live`에 `vip-discord-webhook` Secret의 `url` 키를 CI/CD 전용 웹후크로 등록한다. GitHub Actions Secret이 클러스터에 자동 전달되지는 않는다. 고객 접수용 Discord 자격 증명을 사용하지 않는다.
2. 기존 배포가 정상일 때 운영 클러스터 컨텍스트를 확인한 후 저장소 루트에서 다음 명령을 실행한다. 알림 프로세스에는 두 Deployment와 한 Application의 조회 권한, 전용 수신 기록 ConfigMap 조회·패치 권한과 아래 PreSync 진단 조회 권한을 부여한다. 먼저 DB 배포 전용 네임스페이스 `vip-db-release`가 있어야 한다. Kubernetes API와 Discord HTTPS 연결이 필요하다.

```sh
kubectl -n voc-live create configmap vip-discord-code \
  --from-file=.github/discord-notifications/notify.rb \
  --from-file=.github/discord-notifications/production.rb \
  --from-file=.github/discord-notifications/events.yaml \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f src/infra/web-delivery/discord.yaml
kubectl -n voc-live rollout status deployment/vip-discord
kubectl -n voc-live get configmap vip-discord-receipt -o jsonpath='{.data.revision}'
```

3. 30초 주기로 확인한다. 최초 정상 리비전은 알림 없이 기록하므로 위 조회에 값이 나오는지 확인한다. 그 뒤 **기본 브랜치 main에도** 알림 코드 변경을 반영해 기존 CI 성공 알림을 끈다. 운영 알림 코드를 갱신할 때는 ConfigMap을 위와 같이 갱신한 후 `kubectl -n voc-live rollout restart deployment/vip-discord`를 실행한다. 중단할 때는 알림 Deployment만 0개로 줄인다.
4. 완료 시각은 Argo CD 작업 종료와 두 Deployment의 새 복제본 준비 시각 중 가장 늦은 값이다. 소요 시간은 Argo CD 동기화 시작부터 계산한다. GitHub 실행 링크는 제목에 있다. Discord 표시 폭에 따라 두 열이 한 열로 바뀔 수 있다.
5. 성공은 GitOps 리비전별로 한 번, 장애는 리비전과 동기화 시작 시각별로 기록한다. 같은 시도의 지연이 실패로 바뀌면 한 번 더 알린다. 새로운 정상 리비전 또는 같은 리비전의 재시도가 복구되면 완료 메시지를 복구 메시지로 대체한다. 전송 실패 시 다음 주기에 재시도한다. Discord 수신 후 기록 쓰기에 실패하면 중복될 수 있고, 확인기 중단 중 여러 배포가 끝나면 마지막 정상 상태만 확인한다. 장애 시에는 기존 CI 실패 알림과 Argo CD 상태를 확인한다. 별도 검증은 `ruby .github/discord-notifications/test_notify.rb`로 실행하며 실제 메시지를 보내지 않는다.

## 실패 알림 적용과 검증

- GitHub 쪽은 기본 브랜치 `main`에 워크플로와 같은 버전의 `notify.rb`, `events.yaml`을 함께 반영한다. GHCR 준비 단계에서는 `develop` 푸시의 실패·시간 초과·시작 실패·조치 필요만 전송한다. 취소·건너뜀·PR 검증 및 성공은 대상에서 제외한다. 실패한 작업 이름을 조회할 수 없으면 실행 링크와 공통 단계명을 제공한다.
- 운영 확인기는 위 명령으로 코드 ConfigMap을 갱신하고 Deployment를 재시작한다. 기존 `vip-discord-receipt`를 유지하고 `discord.yaml`로 RBAC를 갱신한다. `revision`은 마지막 성공 값이고, 장애 추적용 `pending`, `since`, `alert` 키만 추가로 쓰며 정상 확인 시 비운다. 이미 배포된 확인기가 있다면 수신 기록을 삭제하거나 초기화하지 않는다.
- Argo CD가 커밋을 확인하기 전 비교 오류가 발생하면 GitOps 브랜치로 연결한다. 실패한 작업에 이전 버전의 PR 번호가 잘못 붙지 않도록 실행 정보는 동기화 이후 두 배포에서 일치할 때만 사용한다.
- 로컬 테스트는 웹후크를 호출하지 않는다. 적용 후 별도 테스트 환경에서 동기화 실패, 같은 상태의 반복 조회, 정상 재시도를 순서대로 확인한다. 확인기 자체가 중지됐거나 Kubernetes API를 읽지 못하는 동안에는 이 경로로 경보를 보낼 수 없다.

## 웹 PreSync 권한 오류

`vip-web`의 `vip-schema-web` PreSync가 재시도 후 최종 실패하면 기존 운영 배포 실패 카드의 점검 단계에 **Argo CD PreSync**가 표시된다. 배포 계정의 객체 권한 검사에서 차단됐다면 아래와 같이 버전과 대상, 필요한 권한을 표시한다.

> DB 사전 검사 차단 · V0010 public.permission · INSERT (code,name) / V0011 voc.agent_step · OWNER

- GitOps 리비전과 작업 시작 시각이 같은 실패는 한 번만 보낸다. 재시도 도중에는 권한 실패 알림을 보내지 않는다.
- 검사기는 Kubernetes 종료 메시지에 버전과 객체 이름, 필요한 권한만 기록한다. 확인기는 해당 동기화 시간대의 실패 Job UID에 속한 마지막 Pod의 `preflight` 결과를 검증한다. Discord에는 형식과 허용 목록을 통과한 항목만 표시하며 확인 사항은 최대 280자다. 접속 정보, SQL 본문, 함수 인자, 원본 오류나 로그는 보내지 않는다.
- `vip-db-release`의 `vip-schema-web` Job 조회와 이 네임스페이스의 Pod 목록 조회 권한이 필요하다. 조회 요청은 Job UID로 필터링한다. RBAC의 Pod 목록 권한 자체는 네임스페이스 전체에 적용되므로 DB 배포 전용으로 유지한다. 로그와 Secret 조회 권한은 부여하지 않는다.
- 병합 후 새 웹 이미지와 함께 위 설치 명령으로 코드 ConfigMap과 `discord.yaml`을 갱신하고 기존 확인기를 재시작한다. 이 단계는 GitOps 웹 승격과 별도다. 이전 이미지, 조회 권한 부족, 종료 메시지 누락, 권한 검사 외의 실패에는 일반 실패 안내가 유지된다. 웹 스키마를 기다리는 워커는 중복 경보를 보내지 않는다.
- 로컬 검증은 `ruby .github/discord-notifications/test_notify.rb`와 `PYTHONPATH=src/backend python -m unittest discover -s src/infra/web-delivery -p test_db_preflight_notice.py`로 실행한다. 운영 DB와 웹후크는 사용하지 않는다.

## 메시지 편집

[events.yaml](../.github/discord-notifications/events.yaml)의 이벤트별 `fields` 목록에서 항목을 빼거나 순서를 바꾸면 된다. 전송 가능한 항목은 구현에 명시된 메타데이터로 제한한다. PR 본문·댓글·원시 로그·서버 주소는 보내지 않으며 Discord 멘션도 비활성화한다.

[discord-events.yml](../.github/workflows/discord-events.yml)은 `Develop local release`와 `GHCR web pilot`의 완료 이벤트를 구독한다. GitHub가 이 이벤트를 전달하려면 알림 워크플로 파일이 저장소 기본 브랜치인 `main`에 있어야 한다. PR 실행의 `head_branch`는 기능 브랜치일 수 있으므로 PR의 `base.ref`를 확인한다. 완료 이벤트에 PR이 생략돼 있으면 GitHub에서 커밋과 연결된 PR을 조회해 출발 저장소·브랜치와 대상을 대조한다. 대상을 확정할 수 없는 실행은 보내지 않는다. GitHub용 알림 설정은 `main`에, 배포 확인기 설정은 `develop`과 운영 클러스터에 반영한다. [GitHub 이벤트 명세](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)
