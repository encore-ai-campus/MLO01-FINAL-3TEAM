# develop 병합 후 Mac 시연 서버 배포

GitHub의 표준 Ubuntu 러너가 PR과 병합된 develop 커밋을 각각 테스트한다. 로그인한 Mac 사용자의 launchd 에이전트는 5분마다 GitHub에 HTTPS로 접속한다. 현재 develop SHA, 같은 SHA의 성공한 push 워크플로, 해당 SHA를 develop에 병합한 PR을 대조한다. Mac과 데이터베이스 접속 정보는 GitHub 작업에 전달하지 않는다.

## 최초 설치

기존 Docker Desktop 시연 환경에서 실행한다. Django Compose 프로필, 로컬 모델 가중치, 수집기 계정, MLflow·Argo Workflows 연결 및 고정 평가셋이 준비돼 있어야 한다.

GitHub에서 배포기 전용 fine-grained personal access token을 발급한다. 이 저장소는 공개되어 있으므로 **Public repositories (read-only)**를 선택하고 추가 권한은 비워 둔다. Mac 터미널에서 아래 명령으로 등록한다. 발급 화면에서 선택한 권한이 토큰 자체의 권한이다. [GitHub 토큰 발급 안내](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)

```sh
python3 src/infra/local-release/install.py /Users/2eelogan/project/mlo-01-final-team3/.local/live-ticket-check --configure-token
```

설치 명령은 입력을 숨기고 develop, Actions 실행, 병합 PR을 모두 읽을 수 있는지 확인한 후 `~/.local/share/voc-develop-cd/github-read-token`에 소유자 전용 권한으로 저장한다. 만료 전에는 `python3 ~/.local/share/voc-develop-cd/watch.py --configure-token`으로 토큰을 교체한다. 정기 조회는 이 파일을 매번 읽고, 인증 오류가 발생하면 다음 점검 주기까지 배포를 보류한다.

이미 토큰을 등록한 Mac에서 배포기를 재설치할 때는 다음 명령을 사용한다.

```sh
python3 src/infra/local-release/install.py /Users/2eelogan/project/mlo-01-final-team3/.local/live-ticket-check
```

설치 시 실행 중인 Django 이미지의 Git SHA를 최초 비교 기준으로 저장한다. Mac에 로그인한 상태에서 Docker Desktop이 실행되고 LAN 주소가 192.168.0.16이어야 한다. 절전 중에 병합된 변경은 다시 깨어난 뒤 최신 성공한 develop으로 따라간다.

## 상담 스킬의 Runpod 연결

웹의 인수인계 요약, 규정 질의와 Discord 문의 순화는 RunPod 콘솔의 **Active Workers** 설정을 따른다. 웹과 순화 프로세스는 각각 RunPod GraphQL API에서 대상 ID가 일치하는 엔드포인트의 `workersMin`을 읽는다. 조회가 끝나면 4초 후에 다시 확인한다. 설정 변경에 서버 재시작은 필요 없다.

로컬 배포 프로필의 `web.json` 옆에 소유자만 읽을 수 있는 `runpod-skills.env` 파일을 두면 다음 배포부터 웹과 Discord 감정순화 워커에 적용된다. 저장소의 기본 Compose를 직접 쓰는 환경에서는 `.local/runpod-skills.env`를 사용한다. 이 파일에는 아래 Runpod 설정만 넣는다.

```dotenv
VOC_RUNPOD_ENDPOINT_ID=<endpoint-id>
RUNPOD_API_KEY=<endpoint-scoped-key>
RUNPOD_READ_API_KEY=<read-only-key>
VOC_RUNPOD_MODEL=google/gemma-4-e4b-it
VOC_RUNPOD_TRANSPORT=openai
```

**배포 전 권한 확인** — 추론 키에 해당 엔드포인트 실행 권한이 필요하다. 설정 조회에는 GraphQL에서 해당 엔드포인트를 조회할 수 있는 별도 읽기 키가 필요하다. 조회 키가 없거나 ID가 중복되거나 응답에 오류가 포함되면 로컬 모델을 사용한다. Docker secret 경로는 각각 `/run/secrets/runpod_api_key`, `/run/secrets/runpod_read_api_key`다. 환경 파일에 새 키를 추가하면 웹과 순화 컨테이너를 재생성해야 한다. 이미 적용된 키의 권한 변경은 다음 조회 때 반영된다.

v4.4 클러스터에서 이 버전의 이미지로 전환할 때는 기존 runpod.py 파일 마운트를 함께 제거하고 조회 키와 호출 키의 Secret 참조를 유지한다. 아래 명령은 배포한 웹 컨테이너에서 설정값만 조회한다. `http_403`이면 키의 설정 읽기 권한을 확인한다. 응답 전체에는 민감한 설정이 포함될 수 있으므로 기록하지 않는다.

```sh
docker exec voc-live-ticket-web python manage.py shell -v 0 -c 'from apps.skills import runpod; runpod.readiness.refresh(); print(runpod.readiness.status)'
```

- **0**이면 Max Workers가 1이거나 직전 작업의 워커가 남아 있어도 Qwen을 사용한다. 설정 확인은 추론이나 모델 목록 작업을 제출하지 않는다.
- **1 이상**이면 매 추론 직전에 최소 워커 수를 재확인하고 Gemma를 호출한다. `openai`는 채팅 완료 API를 직접 호출한다. 기본값 `queue`는 추론만 `lowPriority`로 제출한다. 두 방식 모두 추론 제한은 12초다. 설정 조회와 요청 제출은 별개이므로 전환 직전에 이미 승인된 요청은 처리될 수 있다.
- **조회 실패** 시 권한 거부나 잘못된 응답은 즉시 로컬로 전환한다. 일시적인 연결 장애가 생기면 마지막 활성 상태를 최대 12초 유지한다. 이때 요청 직전 조회는 최대 2초씩 두 번 시도한다. 활성 상태를 재확인하지 못하면 Qwen으로 처리한다. 추론 자체는 중복 제출하지 않는다.

웹 로그의 `Runpod Active Workers config=`에서 설정 상태를, `provider=runpod` 또는 `provider=ollama`에서 실제 호출 경로를 확인한다. 한 요청에서 Gemma가 실패해도 다음 요청은 다시 Gemma를 시도할 수 있다. 순화 워커는 `Discord softening saved`의 `route`와 `model`을 확인한다.

Discord 순화용 Canary는 별도의 OpenAI 호환 생성 API다. 운영 프로필 옆 `softening-canary.env` 또는 기본 Compose의 `.local/softening-canary.env`에 `VOC_SOFTENING_CANARY_URL`(승인된 HTTPS 채팅 완료 URL), `VOC_SOFTENING_CANARY_MODEL`(응답 모델 ID), 필요한 경우 `VOC_SOFTENING_CANARY_API_KEY`를 설정한다. RunPod 미구성 시 또는 활성 상태에서 Gemma 추론·원문 검증이 실패할 때 Canary를 거쳐 Qwen으로 대체한다. RunPod를 구성하고 Active Workers가 0이거나 설정을 확인하지 못하면 곧바로 Qwen으로 처리한다.

## Discord 결과 알림

기존 배포기가 설치된 Mac에서 아래 명령을 한 번 실행한다. URL은 입력 시 숨겨지며, 같은 URL을 GitHub Actions Secret과 Mac의 소유자 전용 파일에 등록한다. 기존 GitHub 조회 토큰의 권한은 그대로 유지된다. 실행 중인 서비스와 LaunchAgent를 재시작하지 않으며 다음 점검부터 알림이 적용된다.

```sh
python3 src/infra/local-release/install.py --configure-discord --also-github
```

Mac에만 설정할 때는 `--also-github`를 생략한다. 배포기는 실제 릴리스 검증 및 배포 커밋 기록이 끝난 후 성공을 알린다. 검증을 통과한 커밋의 배포 시도가 실패하면 같은 SHA에 대해 실패를 한 번 알리고 이후 성공도 별도로 알린다. CI 대기, 활성 학습·기존 작업 종료 대기, 변경 없음은 알리지 않는다. Discord 오류가 발생하면 `discord-events`에 보관하고 다음 점검에서 재시도한다. Discord가 수신한 직후 Mac이 종료되면 같은 메시지가 다시 전달될 수 있다. Mac이 꺼져 있거나 배포기를 실행할 수 없을 때는 Mac 자체가 알림을 보낼 수 없다.

[채널 생성, YAML 필드 설정 및 연결 확인](../../../docs/discord-notifications.md)

## 배포 범위

- Django 웹과 배정 워커는 검증한 커밋으로 빌드한 이미지를 사용한다. 기존 Compose의 MLflow 주소, Argo 서비스 계정 토큰 마운트, DB·업무 채널 설정을 보존한다.
- 재학습 예약 실행기는 같은 웹 이미지와 연결 설정을 사용한다. 웹과 예약 실행기에는 평가셋과 시작 모델 버킷에 대한 읽기 권한이 필요하다. 기존 웹 환경에서 제공하거나 `web.json` 옆 `training-read.env`에 MinIO 주소(`MLFLOW_S3_ENDPOINT_URL`), 읽기 전용 자격 증명과 브라우저에서 열 수 있는 `VOC_GRAFANA_URL`을 설정한다. 로컬 자격 증명 파일은 해당 사용자만 읽을 수 있도록 보관한다. 학습 도메인은 Argo의 `voc-training-domains` 설정을 읽기 전용으로 연결한다. 새 회사의 자동 예약 기본값은 꺼짐이다.
- 실모델 분류 앱은 동일 커밋의 Helm 차트를 Argo CD가 동기화한다. 기존 회사, 모델 가중치와 DB Secret을 사용한다. 추론 또는 워커 소스 변경 시 해당 이미지를 빌드해 k3d 노드에 넣는다. 라우팅 정책은 `values-klue.json`에서 관리한다.
- 학습 소스나 WorkflowTemplate이 변경되면 CPU 학습 이미지를 교체하고 템플릿을 적용한다. Feast의 로컬 SQL 작업은 `voc_training_scratch` 스키마를 쓴다. 진행 중인 학습이 있으면 다음 확인 주기에 배포한다. 병합 자체가 학습이나 후보 모델 승격을 시작하지 않는다.
- 수집·Flink·모니터링 소스 변경 시 해당 Compose 서비스를 갱신한다. 기존 데이터 볼륨과 자격 증명을 쓴다. 호환되는 버전의 DB 변경은 트랜잭션으로 반영한다. 데이터 삭제나 비호환 마이그레이션은 별도 전환 절차가 필요하다.
- Django 설정, LAN 로그인 응답, 티켓 DB, 시작 모델·고정 평가셋 조회, 인증된 Argo 목록, 수집기, 실행 중인 Flink 잡, Prometheus, Grafana, Argo CD 동기화 및 학습 서비스 준비 상태를 검사한다. 실패한 배포는 성공 SHA로 기록하지 않는다. 앱과 웹은 직전 설정으로 복구하고 다음 주기에 다시 확인한다.

## 유사 티켓과 규정 검색

배포하면 모델 서버(`ticket-embeddings`), 티켓 임베딩 워커(`embedding-worker`), 규정 임베딩 워커(`embedding-policy-worker`), 내부 Qdrant가 시작된다. 기존 티켓과 규정 조항은 PostgreSQL 대기열에 등록된다. 운영 체크포인트가 로드되면 모델 서버의 경로와 고정 리비전을 `web.json` 옆의 `embedding.env`에 설정하고, 같은 체크포인트의 `tokenizer.json`을 `embedding-tokenizer/`에 둔다. 설정을 바꾼 후 해당 폴더에서 아래 명령으로 웹과 두 워커가 새 값을 읽게 한다. 배포 검증에서 두 워커의 기동, 내부 색인 접근과 PostgreSQL 구간 벡터 컬럼을 점검한다. [모델 API 계약·설정·색인 복구](../../contracts/qwen-dense-embeddings.md)

```sh
docker compose -f web.json up -d --no-deps --force-recreate web embedding-worker embedding-policy-worker
```

## 감성 Canary 적용 순서

감성 카나리가 판정 대기로 일시 정지된 동안에도 웹과 수집기 변경을 배포할 수 있다. 배포기는 Argo CD가 관찰한 분류기 커밋과 새 커밋의 차트·워커·서빙 소스, 실제 Helm 설정을 대조한다. 현재 리소스가 동기화됐고 정리 대기인 이전 모델 외에 차이가 없으면 카나리 커밋과 트래픽 비율을 유지한다. 이 경우 웹 커밋과 분류기 커밋이 다를 수 있다. 성공 전에는 분류 워커와 트래픽을 받는 서비스의 엔드포인트, 실제 감성·카테고리 추론을 확인한다.

같은 카나리가 일시 정지된 채 분류 워커가 갱신되는 경우, 배포기는 목표 커밋·Helm 설정·워커 이미지가 적용됐는지 확인한다. Argo의 유일한 미완료 동기화 작업이 기존 감성 Rollout이고, 남은 차이가 차트의 `PruneLast=true` 이전 모델 Service 또는 Deployment뿐이면 활성 트래픽 경로의 준비 상태를 확인한 뒤 웹 배포를 계속한다. 이때 Argo는 `OutOfSync / Suspended`로 표시될 수 있다. 정리 작업과 트래픽 조정은 계속 Argo가 관리한다.

새 커밋을 비교한 Argo CD가 이전 커밋의 자동 동기화에서 기존 감성 Rollout만 기다리고 있으면, 배포기가 그 동기화 작업을 종료하고 새 워커의 준비 상태를 확인한다. 이 복구는 두 커밋의 조상 관계, 같은 Rollout의 UID·세대, 새 커밋에서 해당 Rollout이 이미 동기화된 상태임을 확인한 뒤 실행한다. 후보 이미지나 정책이 바뀌어 Rollout 자체가 `OutOfSync`이면 기존 평가를 계속 유지한다.

격리 검증 후 팀 k3s 접근, KLUE v1·v2 이미지, Agent와 내부 Prometheus 수신기를 확인한다.
기존 모니터링 Compose의 `VOC_MONITOR_BRIDGE_IP`와 `VOC_MONITOR_NODE_CIDR`을 수집기 환경 파일에 넣는다.
배포기에서 Helm을 사용할 수 있어야 한다.

`src/infra/helm/voc-classification/values-klue.json`의 `sentimentRollout` 설정을 순서대로 배포한다.

1. `enabled: true`를 적용한다. 배포기가 컨트롤러와 CRD, Agent와 조회 경로를 준비한다. 감성 Rollout의 KLUE v1 Stable이 100%인지 확인한다.
2. `trafficEnabled: true`를 적용한다. 호환 워커가 새 감성 요청을 Traefik으로 보낸다. 기존 감성 작업은 저장된 주소에서 처리를 마친다.
3. `model: canary`를 적용한다. 배포기가 기존 실문의 감성 작업의 완료를 확인한 뒤 KLUE v2 템플릿을 동기화한다.

배포기는 대상 Git SHA, 준비된 워커, 필수 서비스의 준비를 확인한다.
`voc-live-classification-sentiment` Rollout과 `AnalysisRun`에서 모델 판정을 확인한다.
단계마다 설정한 시간만큼 트래픽을 보낸 뒤 해당 구간을 검사한다. 기본은 330초마다 3회다. 모든 검사를 통과하면 다음 단계로 이동한다. 표본 부족, 지표 누락·조회 오류, 기준 위반 또는 Stable 오류율 5% 초과 시 기존 Stable로 복귀한다.
HTTP 오류율과 두 p95 외에 모델 컨테이너의 구간 평균 CPU와 최고 메모리 사용률을 검사한다. 기본 상한은 컨테이너 한도 대비 각각 80%, 85%다.

`AnalysisRun`의 `[1]`은 통과다. `[2]`는 표본 부족, `[3]`~`[7]`은 오류율·두 p95·CPU·메모리 기준 초과, `[8]`은 지표 미수집이다. 음수는 Stable 오류율에 음수 부호를 붙인 값이다.
Grafana의 카나리 배포 화면에서 HTTP·연산 지표와 실측 비율을 확인한다.

새 정책을 배포하기 전에 이미 보류 중인 이전 검사부터 종료하고 Stable 100%를 확인한다. 새 웹 화면과 권한이 준비된 환경에서는 `배포 중단` 버튼을 사용한다. 이전 화면을 사용 중이면 운영자가 `kubectl argo rollouts abort`로 종료하고, 정책을 동기화하기 전에 Application의 `valuesObject.sentimentRollout.model`을 `stable`로 되돌린다.

## Canary 배포 설정 화면

감성 Rollout의 Traefik 경로와 Argo CD 자동 동기화를 활성화한다. 배포 대상의 `valuesObject.worker.companyUUID`는 웹에서 로그인한 회사와 일치해야 한다. `canary-web-access.yaml`은 팀 데모 Application과 네임스페이스에 맞춘 ServiceAccount 예시다. 웹의 `배포 중단`과 복귀 사유 표시를 사용하려면 업데이트된 매니페스트를 적용한다.

웹에 `CANARY_KUBE_API_URL`, `CANARY_KUBE_CA_FILE`, `ARGO_CD_APPLICATION`을 설정한다. 연결 URL의 호스트는 Kubernetes 인증서와 일치해야 한다. 해당 ServiceAccount 토큰은 웹에만 `/run/secrets/canary_kube_token`으로 마운트하거나 `CANARY_KUBE_TOKEN`으로 전달한다. Application 네임스페이스 기본값은 `argocd`이며 `ARGO_CD_APPLICATION_NAMESPACE`로 바꿀 수 있다.

Application의 `valuesObject.modelInit.secretName`에 MLflow 읽기 Secret을 지정한다. 학습 모델을 사용하려면 `valuesObject.worker.feastSecret`도 지정한다. 릴리스 배포기가 MLflow 로더와 추론 이미지를 k3d 노드에 준비한다. 웹에는 모델 학습에서 쓰는 `MLFLOW_TRACKING_URI`를 제공한다.

Stable도 MLflow에서 시작하려면 Application의 `valuesObject.models.stable.modelUri`에 `models:/등록이름/숫자버전`을 지정한다. 이 버전이 고객 피처를 사용하면 `models.stable.customerFeatures`를 `true`로 설정한다. 감성 Rollout은 Canary 승격 후에도 승격된 버전의 URI로 Stable Pod를 시작한다.

웹 서버는 새 Registry 모델이 승격되고 Stable 트래픽 100%를 처리하면 모델 URI와 고객 피처 설정을 Stable에 기록한다. Argo CD는 카테고리용 Stable Pod와 워커를 새 모델에 맞춰 동기화한다. 이후 Git 배포도 기록된 버전을 보존한다.

화면은 같은 Application에 모델과 승격 조건을 각각 저장한다. `sentimentRollout.policy`에는 트래픽 단계, 대기 시간, HTTP 오류율, 두 p95 배수와 최소 표본을 기록한다. 화면이 저장한 값은 정기 Git 배포에서도 유지한다.

## 상태 확인

팀 Discord에서 `/문의하기`를 새로 열면 `제목`과 `문의 내용`만 표시된다. 문의유형이 다시 보이면 Discord 설정을 바꾸기 전에 실행 중인 수집기 이미지를 확인한다.

```sh
docker container inspect -f '{{.Name}} {{.Config.Image}}' encore-voc-collector-discord-1 encore-voc-collector-jobmanager-1 encore-voc-collector-taskmanager-1
```

`voc-release-prior/`로 시작하면 배포기가 보관한 이전 이미지로 실행 중이다. 다음 CI 검증을 통과한 develop 배포는 소스 변경이 없어도 해당 수집기 또는 Flink 그룹을 다시 적용하고 실행 중인 이미지 ID를 확인한다. 배포가 끝나면 기존 양식을 닫고 `/문의하기`를 다시 열어 확인한다.

```sh
python3 ~/.local/share/voc-develop-cd/watch.py --check-auth
launchctl print "gui/$(id -u)/local.voc.develop-release"
tail -n 60 ~/.local/share/voc-develop-cd/release.log
cat ~/.local/share/voc-develop-cd/deployed
curl -fsS -o /dev/null -w '%{http_code}\n' http://192.168.0.16:8000/login/
curl -fsS http://192.168.0.16:13000/api/health
python3 src/infra/local-release/release.py verify-lan
```

웹과 Grafana는 각각 `192.168.0.16:8000`, `192.168.0.16:13000`에 게시한다. `verify-lan`은 실행 중인 컨테이너의 실제 포트 바인딩, 웹 로그인 페이지, Grafana DB 상태를 확인한다. 중복으로 게시된 localhost 포트가 있어도 검증이 실패한다. Prometheus의 상태 확인은 기존 `127.0.0.1:19090`을 사용한다.

Mac에서 즉시 확인하려면 `launchctl kickstart "gui/$(id -u)/local.voc.develop-release"`를 실행한다. 기존 작업이 끝나기 전에 재시작하는 `-k` 옵션은 사용하지 않는다. 에이전트 설치 코드를 갱신한 경우 최초 설치 명령을 다시 실행한다. 브랜치 직접 push와 PR 테스트만 성공한 커밋은 자동 배포 대상에서 제외한다. 이 경로가 신뢰하는 코드는 develop에 병합된 코드이므로 저장소의 병합 권한을 관리한다.

### GHCR web image source (opt-in)

The default remains local web builds. To switch a verified installation, set
the owner-controlled release-state file `web-image-source` to `ghcr` after
authenticating Docker to the private registry and validating a published
candidate. The next eligible develop release is deferred until its exact
successful GHCR publication is available. Do not enable it on a checkout
without this implementation. No implicit local-build fallback is performed.
Restore `local` explicitly only when an operator intends that policy.

The existing deployment read token is used solely by the read-only GitHub
publication resolver. Docker uses the separately configured registry login.
Before existing production mutations, the controller checks that all prior
web-image references are locally available and match the running containers.
It verifies the exact merged SHA and registry platform descriptors, pulls by
index digest, verifies ARM64 image metadata, and runs offline Django and
isolated login HTTP checks. It pins the seven web-image services to that
digest with no automatic Compose pull. The existing release transaction
still performs its full checks and restores the prior profile on failure.
Successful GHCR activation additionally verifies each running web-image
container against the downloaded local image ID and writes
`releases/<sha>/web-deployment.json`. Candidate and deployment evidence
are different; an image published to GHCR is not yet a deployed release.
Other images continue to follow their existing build/rollout policy.

### 운영 웹 연결 및 모델 성능 설정

- 웹 ASGI 프로세스에만 `VOC_WEB_DB_RECYCLE=1`을 지정하면 기본 PostgreSQL 연결을 재사용한다. 기본값은 꺼짐이다. 프로세스당 유휴 연결을 최대 4개 보관하며 60초 이상 유휴 상태인 연결은 다음 대여 시 폐기한다. 전체 접속 수의 상한은 아니다. 반환 시 DISCARD ALL, 재사용 시 복구 모드 여부를 확인한다. 실패한 업무 SQL은 자동 재실행하지 않는다. 운영자 전용 연결과 별도 작업자에는 적용하지 않는다. 해제 시 변수를 제거하고 웹 프로세스를 교체한다.
- 티켓·규정 검색은 회사, 질의 종류, 인코더 리비전, URL, 요청 형식과 본문에 따라 프로세스별로 벡터를 최대 128개, 90초 동안 재사용한다. 캐시 키는 임시 비밀값을 사용한 해시다. 검색 결과와 고객 원문은 캐시하지 않는다. 요청별 권한 및 색인 조회는 유지한다.
- 분류 차트에서 레지스트리 기반 감성 모델의 스레드 수는 `modelInit.sentimentThreads`로 설정한다. 기본 2개이며 1개일 때 OMP_WAIT_POLICY=PASSIVE를 설정한다. 적용 전 동일 모델 버전의 Stable과 Canary에서 같은 입력으로 지연과 라벨을 비교한다. 실험 이후 기본값 복구 시 해당 설정을 2로 되돌린다.
- 임시 ConfigMap으로 웹 파일을 마운트한 클러스터는 이 버전으로 이미지를 전환할 때 해당 코드 마운트를 함께 해제한다. 모델 설정과 Secret 참조는 보존한다. 교체 전 리비전을 기록하고 연결 재사용, 검색, 권한 경계, 실제 활성 설정과 일치하는 모델 경로를 확인한다.
