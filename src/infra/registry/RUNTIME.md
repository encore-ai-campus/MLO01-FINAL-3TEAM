# develop 병합 후 서비스 배포

모든 develop push에서 동일 SHA의 병합 PR과 Develop local release 성공을 확인한다.
PR에서는 읽기 전용으로 테스트와 이미지 빌드만 한다. 운영 게시에는 승인 환경이나
수동 실행이 필요 없다. 이전 배포에서 입력이 같은 이미지는 레지스트리의 소유권,
비공개 여부, 플랫폼, revision, digest를 재검증하고 재사용한다.
웹과 동일한 SHA의 웹 이미지가 확인되고 전체 이미지가 준비되어야
gitops-web-production 브랜치의 runtime 아래 파일을 한 커밋으로 게시한다.
웹 자체의 배포와 각 Application의 동기화는 독립적이다. 동시에 교체된다는 보장은 없다.
실패 시 Runtime GitOps 로그를 확인하고 최신 develop 실행만 재시도한다.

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
   기존 모듈 배포는 전환 전까지 유지된다. 이전 경로에 대한 추가 Application을 만들지 않는다.
3. 저장소 루트에서 아래와 같이 서비스별 매니페스트를 생성한다. KEY, NS, DEPLOYMENT는
   runtime_delivery.SERVICES의 값, SNAPSHOT은 GitOps 체크아웃 경로다.

```bash
python3 src/infra/registry/runtime_delivery.py "$KEY" > app.json
kubectl -n "$NS" get deployment "$DEPLOYMENT" -o json |
  python3 src/infra/registry/runtime_transition.py "$KEY" "$SNAPSHOT/runtime/$KEY/deployment.json" > patch.json
kubectl -n "$NS" patch deployment "$DEPLOYMENT" --type=json --patch-file patch.json --dry-run=server -o name
```

4. Grafana와 Prometheus에는 app.json만 생성한다. 기존 데이터소스와 비밀값은 관리하지 않는다.
   운영 대시보드와 Git 차이를 확인한다. Prometheus 로컬 Compose 설정과 운영용 production 설정을 구분한다.
   SSA에서 기존 다른 필드가 삭제되지 않는지 확인하고 필요한 필드를 별도 baseline 관리자로 보존한다.
   추론은 기존 로컬 KLUE 이미지가 스케줄 가능한 노드에 있어야 한다. initContainer가 모델과 도메인 파일만
   emptyDir로 복사한다. 이 이미지의 GC를 방지한다. Flink는 체크포인트를 확인한 뒤 처리 중지 구간에
   두 구성 요소를 함께 전환한다. 변경 전후 큐, 재처리, 체크포인트 진전을 점검한다.
5. dry-run 결과와 동등한 패치를 적용하고 rollout 완료 후 app.json을 적용한다.
   이전 소스 마운트가 제거되고 다른 볼륨과 환경 설정이 보존됐는지 확인한다.
   Argo CD에서 Synced/Healthy, 전체 Pod의 실제 imageID와 원하는 digest 일치,
   수집·분류·배정·임베딩·로컬 대체 추론 및 모니터링을 확인한다.
   이후 배포 시에는 새 digest 또는 설정 체크섬으로 자동 교체된다.

## 복구와 경계

문제가 있는 앱의 자동 동기화를 중지하고 이전 GitOps 커밋의 해당 파일과 이미지 증빙을 복원한다.
최초 전환이면 백업한 Pod template, ConfigMap, Application 경로를 함께 복원한 뒤 상태를 확인한다.
실패 원인을 develop에서 수정하고 최신 실행 결과 확인 후 동기화를 재개한다.
데이터베이스 DDL, 모델 가중치 승격, AWS GPU 인스턴스 수명 주기, 외부 비밀값은 이 워크플로에서 변경하지 않는다.
