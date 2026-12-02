# Discord에서 PR·CI·배포 결과 확인하기

| 메시지 | 전송 시점 | 기본 표시 내용 |
|---|---|---|
| PR 생성·병합 | `develop` 대상 PR이 열리거나 병합됐을 때 | PR 번호·제목·브랜치·작성자 또는 병합자·PR 링크 |
| CI | `develop` 대상 PR 검증 또는 `develop` push 검증이 끝났을 때 | 워크플로·결과·브랜치·커밋·실행 링크. 확인할 수 있으면 PR 번호와 최대 5개 실패 작업명도 표시 |
| 시연 서버 배포 | Mac 배포기가 실제 배포·검증 결과를 기록했을 때 | 성공 또는 실패·배포 브랜치·커밋 링크 |

`feature/* → develop`의 PR 검증과 병합 후 `develop` push 검증은 각각 알린다. `main` 대상 PR, 기능 브랜치 push, 독립 실행한 모델·분류 워크플로와 진행 중 상태는 알림 범위에서 제외한다. 취소·시간 초과도 해당 실행 회차의 최종 결과로 구분한다. GitHub 러너가 멈추거나 사용 한도가 소진되면 GitHub 알림 자체도 실행되지 않을 수 있다.

## 설정

1. 팀 내부 Discord 서버 설정의 **연동 → 웹후크**에서 CI/CD 전용 텍스트 채널을 선택하고 URL을 복사한다. 기본 웹후크 URL을 그대로 사용한다. 주소에는 쓰기 권한이 있는 토큰이 들어 있으므로 채팅·커밋·이슈에 붙여넣지 않는다. [Discord 공식 안내](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks)
2. 저장소의 **Settings → Secrets and variables → Actions**에서 `DISCORD_CICD_WEBHOOK_URL`을 Repository secret으로 등록한다. [GitHub 공식 안내](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)
3. 알림 워크플로가 기본 브랜치 `main`에 병합되면 **Actions → Discord notifications → Run workflow**에서 `main`을 선택해 연결을 확인한다. 같은 워크플로가 `develop`에도 병합된 뒤에는 `develop`을 선택해도 된다. 두 경우 모두 테스트 메시지 한 건만 보내며 CI나 배포는 시작하지 않는다. GitHub의 *Settings → Webhooks*에 URL을 추가할 필요는 없다.
4. 실제 배포 알림은 develop의 Mac 배포기에서 별도로 활성화한다. Mac에서 현재 로그인한 GitHub CLI를 사용하면 같은 URL을 **한 번** 입력해 두 곳에 설정할 수 있다. 이 방법으로 진행할 때는 2단계를 생략한다. develop 코드에서 아래 명령을 실행한다.

```sh
python3 src/infra/local-release/install.py --configure-discord --also-github
```

CI 알림만 필요하면 1~3단계로 충분하다. Mac에만 등록할 때는 `--also-github`를 생략한다. URL을 교체할 때도 같은 명령을 사용한다. 기존에 같은 채널로 보내는 원시 GitHub 웹후크를 사용 중이라면, 새 알림을 확인한 뒤 중복되는 이벤트의 구독을 해제한다.

## 메시지 편집

[events.yaml](../.github/discord-notifications/events.yaml)의 이벤트별 `fields` 목록에서 항목을 빼거나 순서를 바꾸면 된다. 전송 가능한 항목은 구현에 명시된 메타데이터로 제한한다. PR 본문·댓글·원시 로그·서버 주소는 보내지 않으며 Discord 멘션도 비활성화한다.

[discord-events.yml](../.github/workflows/discord-events.yml)은 최상위 CI인 `Develop local release`의 완료 이벤트만 구독한다. GitHub가 이 이벤트를 전달하려면 알림 워크플로 파일이 저장소 기본 브랜치인 `main`에 있어야 한다. PR 실행의 `head_branch`는 기능 브랜치일 수 있으므로 PR의 `base.ref`를 확인한다. 완료 이벤트에 PR이 생략돼 있으면 GitHub에서 커밋과 연결된 PR을 조회해 출발 저장소·브랜치와 대상을 대조한다. 대상을 확정할 수 없는 실행은 보내지 않는다. GitHub용 알림 설정은 `main`에, 배포기와 Mac용 설정은 `develop`에 반영한다. [GitHub 이벤트 명세](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)
