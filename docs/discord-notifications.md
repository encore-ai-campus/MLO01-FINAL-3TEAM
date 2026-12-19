# Discord에서 PR·CI·배포 결과 확인하기

| 메시지 | 전송 시점 | 기본 표시 내용 |
|---|---|---|
| PR 생성·병합 | `develop` 대상 PR이 열리거나 병합됐을 때 | PR 번호·제목·브랜치·작성자 또는 병합자·PR 링크 |
| CI 실패·취소 등 | 개발 검증이 성공 이외의 상태로 끝났을 때 | 브랜치, 커밋, 실행 회차, 실패한 작업과 실행 링크 |
| 운영 서버 배포 완료 | Argo CD와 웹·순화 워커 배포가 모두 정상일 때 | 서비스별 준비 수, PR, 커밋, 한국 시간, 배포 소요 시간, 이미지, GitOps 리비전과 실행 링크 |

PR 생성·병합 알림은 유지한다. PR 및 develop 검증 성공과 이미지 게시만으로는 성공 메시지를 전송하지 않는다. 운영 완료 알림은 웹과 순화 워커 공동 배포에만 해당한다. 별도 학습·추론 이미지 게시와 구형 Mac 배포기는 대상에서 제외한다.

## 설정

1. 팀 내부 Discord 서버 설정의 **연동 → 웹후크**에서 CI/CD 전용 텍스트 채널을 선택하고 URL을 복사한다. 기본 웹후크 URL을 그대로 사용한다. 주소에는 쓰기 권한이 있는 토큰이 들어 있으므로 채팅·커밋·이슈에 붙여넣지 않는다. [Discord 공식 안내](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)
2. 저장소의 **Settings → Secrets and variables → Actions**에서 `DISCORD_CICD_WEBHOOK_URL`을 Repository secret으로 등록한다. [GitHub 공식 안내](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)
3. 알림 워크플로가 기본 브랜치 `main`에 병합되면 **Actions → Discord notifications → Run workflow**에서 `main`을 선택해 연결을 확인한다. 같은 워크플로가 `develop`에도 병합된 뒤에는 `develop`을 선택해도 된다. 두 경우 모두 테스트 메시지 한 건만 보내며 CI나 배포는 시작하지 않는다. GitHub의 *Settings → Webhooks*에 URL을 추가할 필요는 없다.
## 운영 배포 확인기 설치

1. `develop`에 승격 코드와 알림 코드를 병합한다. 두 Deployment를 함께 관리하는 VIP_SOFTENING_AUTO_PROMOTE 설정이 켜져 있어야 한다. 운영 관리자만 `voc-live`에 `vip-discord-webhook` Secret의 `url` 키를 CI/CD 전용 웹후크로 등록한다. GitHub Actions Secret이 클러스터에 자동 전달되지는 않는다. 고객 접수용 Discord 자격 증명을 사용하지 않는다.
2. 기존 배포가 정상일 때 운영 클러스터 컨텍스트를 확인한 후 저장소 루트에서 다음 명령을 실행한다. 알림 프로세스에는 두 Deployment와 한 Application의 조회 권한, 전용 수신 기록 ConfigMap 조회·패치 권한만 부여한다. Kubernetes API와 Discord HTTPS 연결이 필요하다.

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
5. 동일 GitOps 리비전은 다시 보내지 않는다. 전송 실패 시 다음 주기에 재시도한다. Discord 수신 후 기록 쓰기에 실패하면 중복될 수 있고, 확인기 중단 중 여러 배포가 끝나면 마지막 정상 상태만 확인한다. 장애 시에는 기존 CI 실패 알림과 Argo CD 상태를 확인한다. 별도 검증은 `ruby .github/discord-notifications/test_notify.rb`로 실행하며 실제 메시지를 보내지 않는다.

## 메시지 편집

[events.yaml](../.github/discord-notifications/events.yaml)의 이벤트별 `fields` 목록에서 항목을 빼거나 순서를 바꾸면 된다. 전송 가능한 항목은 구현에 명시된 메타데이터로 제한한다. PR 본문·댓글·원시 로그·서버 주소는 보내지 않으며 Discord 멘션도 비활성화한다.

[discord-events.yml](../.github/workflows/discord-events.yml)은 최상위 CI인 `Develop local release`의 완료 이벤트만 구독한다. GitHub가 이 이벤트를 전달하려면 알림 워크플로 파일이 저장소 기본 브랜치인 `main`에 있어야 한다. PR 실행의 `head_branch`는 기능 브랜치일 수 있으므로 PR의 `base.ref`를 확인한다. 완료 이벤트에 PR이 생략돼 있으면 GitHub에서 커밋과 연결된 PR을 조회해 출발 저장소·브랜치와 대상을 대조한다. 대상을 확정할 수 없는 실행은 보내지 않는다. GitHub용 알림 설정은 `main`에, 배포 확인기 설정은 `develop`과 운영 클러스터에 반영한다. [GitHub 이벤트 명세](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)
