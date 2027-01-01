# develop 병합 후 서비스 배포

모든 develop push에서 동일 SHA의 병합 PR과 Develop local release 성공을 확인한다.
PR에서는 읽기 전용으로 테스트와 이미지 빌드만 한다. 운영 게시에는 승인 환경이나
수동 실행이 필요 없다. 이전 배포에서 입력이 같은 이미지는 레지스트리의 소유권,
비공개 여부, 플랫폼, revision, digest를 재검증하고 재사용한다.
웹과 동일한 SHA의 웹 이미지가 확인되고 전체 이미지가 준비되어야
gitops-web-production 브랜치의 runtime 아래 파일을 한 커밋으로 게시한다.
웹 자체의 배포와 각 Application의 동기화는 독립적이다. 동시에 교체된다는 보장은 없다.
실패 시 Runtime GitOps 로그를 확인하고 최신 develop 실행만 재시도한다.

## 런타임 이미지 재사용

PR에서는 11종 이미지를 전부 빌드해서 검사한다. 병합 후 게시할 때는 이미지마다
빌드 입력과 실제 빌드 함수의 지문을 비교한다. 배포 설정이나 게시 처리만 바뀌면
이미지를 재사용하고 매니페스트는 새로 생성한다. 따라서 설정 변경으로 Pod가
교체될 수 있다. 공유 인코더 변경은 게이트웨이와 임베딩 API 두 이미지에 반영된다.

첫 전환 때는 이전 이미지 커밋의 기존 지문을 재현하고 새 방식으로도 입력을 대조한다.
둘 다 일치하면 원래 커밋과 digest를 유지하고 `runtime/images.json`의 `source`를
`v2:` 형식으로 갱신한다. 게시 작업에서 이전 커밋 이력이 필요한 이유다.
Dockerfile의 COPY 대상이나 빌드 문맥을 변경할 때는 `build_inputs`와 입력 검사를 함께 갱신한다.

| 키 | 실행 단위 |
|---|---|
| discord, gmail, db-worker | 수집 공통 이미지. 기존 인자와 폴링 설정 유지 |
| jobmanager, taskmanager | 동일한 Flink 이미지와 검증된 JAR |
| assign, embed, policy | 웹 이미지의 동일 amd64 digest |
| ticket-embeddings | 전용 게이트웨이. /app 대신 /opt/vip-gateway 사용 |
| embedding-api | Intel 임베딩 서버. 기존 checkpoint 유지 |
| classification, inference | 분류 워커와 KLUE 추론 서버 전체 이미지 |
| feature-store, metrics | 피처 API와 지표 수집기 |
| grafana, prometheus | 대시보드, HTML, 대시보드 프로비저닝, production 수집 설정과 경보 7개 |

## 최초 연결

이 PR은 운영 클러스터에 접근하지 않는다. 첫 게시 후 한 번만 다음 순서로 연결한다.
이후 develop 병합마다 별도 승인 없이 동기화한다.

1. runtime/images.json과 각 runtime/<키>/deployment.json을 같은 GitOps 커밋에서 가져온다.
   기존 Application, Deployment, ConfigMap을 접근이 제한된 운영 저장소에 백업한다.
   각 네임스페이스에 vip-web-registry의 읽기 권한과 노드의 amd64 이미지 pull을 확인한다.
   새 패키지에 접근할 수 없으면 전환을 중단한다. 게이트웨이는 vip-web에 중복 등록하지 않는다.
2. 기존 vip-db-worker, vip-worker-assign, vip-worker-classification, vip-worker-inference의
   자동 동기화를 잠시 중지한다. 동일 이름의 Application 경로만 전환한다.
   이전 모듈 게시 경로는 폐기했다. 복구 시 전환 전 커밋에서 기존 파일을 복원한다.
3. 저장소 루트에서 아래와 같이 서비스별 매니페스트를 생성한다. KEY, NS, DEPLOYMENT는
   runtime_delivery.SERVICES의 값, SNAPSHOT은 GitOps 체크아웃 경로다.

```bash
python3 src/infra/registry/runtime_delivery.py "$KEY" > app.json
kubectl -n "$NS" get deployment "$DEPLOYMENT" -o json |
  python3 src/infra/registry/runtime_transition.py "$KEY" "$SNAPSHOT/runtime/$KEY/deployment.json" > patch.json
kubectl -n "$NS" patch deployment "$DEPLOYMENT" --type=json --patch-file patch.json --dry-run=server -o name
```

4. Grafana와 Prometheus 설정도 이미지로 전달한다. 기존 데이터소스와 비밀값은 관리하지 않는다.
   운영 대시보드와 Git 차이를 확인한다. Prometheus 로컬 Compose 설정과 운영용 production 설정을 구분한다.
   SSA에서 기존 다른 필드가 삭제되지 않는지 확인하고 필요한 필드를 별도 baseline 관리자로 보존한다.
   추론은 기존 로컬 KLUE 이미지가 스케줄 가능한 노드에 있어야 한다. initContainer가 모델과 도메인 파일만
   emptyDir로 복사한다. 이 이미지의 GC를 방지한다. Flink는 체크포인트를 확인한 뒤 처리 중지 구간에
   두 구성 요소를 함께 전환한다. 변경 전후 큐, 재처리, 체크포인트 진전을 점검한다.
5. dry-run 결과와 동등한 패치를 적용하고 rollout 완료 후 app.json을 적용한다.
   이전 소스 마운트가 제거되고 다른 볼륨과 환경 설정이 보존됐는지 확인한다.
   Argo CD에서 Synced/Healthy, 전체 Pod의 실제 imageID와 원하는 digest 일치,
   수집·분류·배정·임베딩·로컬 대체 추론 및 모니터링을 확인한다.
   이후 배포 시에는 새 digest로 자동 교체된다.

## Agent 최초 설치

신규 3개 Deployment는 기존 리소스 전환 대신 [설치 및 중지 절차](../../workers/agent/DEPLOYMENT.md)를 따른다. 이후 공통 이미지 digest는 동일한 Runtime GitOps 경로에서 관리한다.

## 복구와 경계

문제가 있는 앱의 자동 동기화를 중지하고 이전 GitOps 커밋의 해당 파일과 이미지 증빙을 복원한다.
최초 전환이면 백업한 Pod template, ConfigMap, Application 경로를 함께 복원한 뒤 상태를 확인한다.
실패 원인을 develop에서 수정하고 최신 실행 결과 확인 후 동기화를 재개한다.
데이터베이스 DDL, 모델 가중치 승격, AWS GPU 인스턴스 수명 주기, 외부 비밀값은 이 워크플로에서 변경하지 않는다.

## 이미지 전환 후 잔여 리소스 정리

Runtime GitOps가 16개 매니페스트와 이미지 목록을 한 번에 게시한다. DB 워커와 배정·분류·추론의
이전 파일 4개는 전환 당시의 Git blob과 일치할 때만 같은 커밋에서 제거한다. 변경된 파일이 있으면
게시를 중단한다. 이미 삭제된 경로는 건너뛴다. 복구 기준은 gitops-web-production의 c525ca9다.

클러스터 정리 도구는 조회와 계획 생성만 수행한다. 먼저 병합 SHA의 CI와 이미지 게시 성공,
17개 Application의 동기화, 대상 Pod의 imageID를 확인한다. 변경되지 않은 이미지의 revision은
이전 값일 수 있다. 운영에서 사용하는 kubectl 컨텍스트와 현재 GitOps 체크아웃을 확인한다.

```bash
umask 077
python3 src/infra/registry/runtime_cleanup.py > inventory.json
python3 src/infra/registry/runtime_cleanup.py --patch "$KEY" \
  --snapshot "$SNAPSHOT/runtime/$KEY/deployment.json" > cleanup.json
kubectl -n "$NS" patch deployment "$DEPLOYMENT" --type=json --patch-file cleanup.json --dry-run=server -o name
```

- review가 true인 항목은 참조가 확인되지 않은 검토 후보다. 외부 프로그램의 API 직접 조회,
  별도 컨트롤러, 복구 계획을 추가 확인한다. Discord 알림 상태와 Grafana 데이터소스는 제외한다.
- patch는 이전 소스 볼륨과 관련 주석이 남은 대상에만 생성한다. 빈 배열이면 건너뛴다.
  Pod 템플릿을 변경하면 재시작되므로 백업 후 서비스별로 적용하고 준비 상태를 확인한다.
  특히 Flink는 큐와 체크포인트를 확인한 후 두 구성 요소를 함께 관리한다.
- 마운트가 남아 있거나 Deployment, Pod, 이전 ReplicaSet 등에서 참조하는 ConfigMap은 보존한다.
  롤백 이력을 강제로 지우지 않는다. 정리 후 인벤토리를 재조회한다.
- 삭제 직전에 대상 ConfigMap을 접근이 제한된 저장소에 백업하고 UID와 resourceVersion을 다시 비교한다.
  개별 Kubernetes DELETE 요청의 DeleteOptions.preconditions에 인벤토리의 preconditions를 그대로 넣는다.
  값이 달라지거나 참조가 생기면 중단한다. 복구할 때는 ConfigMap을 먼저 복원한 후 Pod 템플릿을 복원한다.

## 임베딩 게이트웨이 교체

게이트웨이는 평상시 복제본 수를 유지하며 배포 중에만 하나를 추가한다. 새 Pod의
`/healthz`가 모델 리비전과 벡터 차원을 확인해야 TCP 준비 검사가 시작된다.
10초간 Ready 상태가 유지되면 기존 Pod를 종료한다. 기존 Pod는 엔드포인트
변경이 전파되도록 10초 대기하고, SIGTERM 수신 후에는 새 HTTP 요청 수락을 멈추고
처리 중인 요청을 기다린다. 전체 종료 유예 시간은 60초다. 두 Pod가 겹치는 동안
티켓 색인기는 기존 PostgreSQL 세션 잠금으로 하나만 동작한다.

- 배포 전 게이트웨이 고정 노드에 복제본 1개분의 요청량이 남아 있는지 확인한다.
  서버 측 적용 시 전략과 종료 유예 시간의 소유권이 GitOps로 이전된다.
- 배포 중 준비된 서비스 엔드포인트의 최솟값, 요청 오류와 P95를 함께 기록한다.
  모델 준비 실패 시 기존 Pod를 유지하고 모델 버전과 추론 API 응답을 확인한다.
- 첫 배포에서 교체되는 이전 이미지는 종료 대기를 지원하지 않는다. 이후 배포부터
  요청 종료 처리까지 검증한다. 이미지 롤백 시에도 순차 교체 설정을 유지한다.
- 추론 API는 고정 노드의 체크포인트와 추가 CPU·메모리 요청량을 확보할 때까지
  기존 교체 방식을 유지한다. 추론 API가 내려가면 게이트웨이만으로는 추론을 계속할 수 없다.

## 임베딩 API 순차 교체

- 적용 대상은 기존 모델 체크포인트와 GPU 경로가 있는 노드의 단일 복제본이다. 두 Pod가 같은 리비전의 모델 디렉토리를 읽기 전용으로 사용한다. 노드 장애에는 별도 복제본이 필요하다.
- 운영 배포 전 이미지 다이제스트와 모델 리비전, 노드의 **예약 가능량**을 확인한다. 신규 Pod에 CPU 2개와 메모리 3GiB가 필요하다. 4개 연산 스레드, CPU 상한 미설정, 메모리 상한 8GiB는 유지한다. 요청량은 스케줄링과 경합 시 CPU 배분에 영향을 준다. CPU 단독 운전 부하와 실제 메모리 여유도 확인한다.
- 기존 요청량이 4 CPU와 4GiB인 환경에서 두 Pod의 자리 확보가 안 되면 기존 다이제스트로 먼저 검증한 크기의 임시 복제본을 사용하거나 노드 용량을 늘린다. 두 Pod를 함께 실행할 수 있을 때만 진행한다. 새 Pod가 대기할 때 기존 Pod를 먼저 삭제하지 않는다.
- 신규 Pod가 기존 HTTP 시작·준비 검사를 통과하고 10초 동안 가용해야 교체한다. 종료 전 10초간 엔드포인트 전파를 기다린다. 새 서버는 종료 신호를 받으면 새 요청을 받지 않고 처리 중인 요청을 기다린다. 종료 유예 시간은 총 60초다.
- 교체 중 EndpointSlice의 준비 수와 실제 질의 성공률을 함께 확인한다. 리비전 불일치, 반복 오류나 메모리 압박이 발생하면 이전 다이제스트와 검증된 요청량으로 순차 복귀하고 교체를 중지한다. 복귀 시에도 동시에 배치할 자원을 확인한다.

## DB 이력과 이전 리비전 재시도

웹과 플랫폼 워커는 [Argo CD의 재시도 설정](https://argo-cd.readthedocs.io/en/stable/user-guide/auto_sync/#automatic-retry-refresh-on-new-revisions)에서
`retry.refresh`를 활성화한다. 재시도 시 최신 GitOps 리비전을 확인한다. 진행 중인 Job은
강제로 종료하지 않는다. 새 리비전이 아직 없으면 기존 재시도 횟수와 간격을 따른다.

| DB 이력과 이미지 비교 | 처리 |
|---|---|
| 이력 없음 또는 DB가 이미지의 앞부분과 일치 | 웹은 누락분을 적용한다. 워커는 5초 간격으로 최대 24회 확인한다. |
| 버전과 체크섬 일치 | 구조와 서비스 권한까지 확인한 뒤 배포한다. |
| DB가 이미 앞섬 | 종료 코드 42로 중단한다. 최신 이미지와 GitOps 목표를 확인한다. |
| 파일 순서 또는 체크섬 충돌 | 종료 코드 42로 중단한다. 적용 이력과 저장소 원본을 대조하고 변경된 파일을 복구한다. |

종료 코드 42에만 Job의 `podFailurePolicy`로 `FailJob`을 적용한다. 같은 Job에서 동일한
이미지의 Pod를 재생성하지 않는다. 권한 누락과 일시적인 연결 오류는 기존 재시도를 유지한다.
워커는 이력 검사를 건너뛰지 않는다. Feature Store와 별도 배포 앱은 변경하지 않는다.

### 기존 Application에 적용

대상 클러스터의 kubectl 컨텍스트를 확인한다. 기존 앱은 GitOps 배포 파일 갱신만으로
Application 자체가 갱신되지 않는다. 저장소 루트에서 아래 순서로 실행한다.

```sh
python3 src/infra/registry/retry_refresh.py
python3 src/infra/registry/retry_refresh.py --apply
python3 src/infra/registry/retry_refresh.py
```

첫 실행은 서버 측 dry-run이다. 두 번째는 같은 검사를 수행하고 설치된 대상 앱에만
`spec.syncPolicy.retry.refresh=true`를 기록한다. 마지막 실행에서 대상별 `already enabled`를
확인한다. 변경 도중 리소스 버전이 달라지면 다시 대조한 뒤 재실행한다. 원복할 때는
이번에 변경한 앱의 해당 필드만 기존 값으로 되돌린다. 자동 동기화, selfHeal, 재시도
횟수와 backoff는 유지한다. [DB 복구 절차](../web-delivery/DB_RELEASE.md)와
[PreSync 권한 오류 알림](../../../docs/discord-notifications.md#웹-presync-권한-오류)도 확인한다.
