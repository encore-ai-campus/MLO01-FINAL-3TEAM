# 운영 워커 GitOps 전환

대상은 현재 마운트된 Python 모듈 다섯 개다. 이미지, 모델, 환경 변수, 폴링 간격, 복제 수와 Secret은 기존 운영 설정을 유지한다. 의존성 또는 마운트 밖 파일까지 변경하면 호환 이미지 배포를 먼저 계획한다.

| 대상 | 네임스페이스 | Deployment | 실행 파일 |
|---|---|---|---|
| assign | voc-live | assign | services.py |
| classification | voc-live-ml | voc-live-classification-worker | worker.py |
| inference | voc-live-ml | voc-live-classification-klue-v1 | server.py, category_gemma.py, gpu_route.py |

## 승격 조건

develop PR 병합 후 동일 SHA의 Develop local release 성공과 최신 develop 여부를 검사한다. GitOps 브랜치 gitops-web-production의 workers 아래 세 경로를 한 커밋으로 갱신한다. 웹 및 DB 워커 변경과 경합하면 최신 트리를 다시 읽고 재시도한다. 동일 파일은 커밋을 만들지 않는다. Pod 템플릿에는 소스와 파일별 해시만 넣어 관련 없는 변경으로 재시작하지 않는다. 세 앱의 실제 동기화 시각은 다를 수 있다.

Argo CD가 Deployment만 감시하는 환경에 맞춰 Downward API와 읽기 전용 subPath를 사용한다. 모듈은 공개 저장소의 허용된 소스만 사용한다. Deployment와 Pod를 읽는 계정에서 코드가 보이므로 비밀값이나 런타임 설정을 소스에 넣지 않는다. GitOps 브랜치 쓰기는 배포 권한에 해당한다.

## 최초 전환

병합만으로 클러스터에 Application이 생기지 않는다. 운영 승인 후 정확한 develop 병합 SHA에서 아래 단계를 대상별로 진행한다. 최신 DB 큐 적체와 가용 자원을 확인한다. assign은 Recreate이므로 잠시 배정이 대기한다. 나머지 두 대상은 추가 Pod를 하나씩 배치할 수 있어야 한다.

1. GitHub Actions의 Worker module GitOps 성공과 workers/<대상>/deployment.json 생성을 확인한다. 운영 kubectl 컨텍스트와 Argo CD의 대상 네임스페이스 조회 범위를 확인한다.
2. 아래 명령으로 기존 실행 파일과 마운트를 검증한다. 최초 도입은 현재 실행 중인 파일과 동일한 리비전에서 진행한다. 차이가 있으면 원인을 먼저 검토한다. 이전 ConfigMap 이름과 마운트, Pod 전략을 기록하고 원본 ConfigMap을 복구용으로 보존한다.
3. 생성한 bootstrap은 지정한 Deployment의 get·patch만 허용하는 Role과 RoleBinding, 전용 AppProject와 Application이다. 설치 즉시 자동 동기화가 시작된다. 다른 관리자가 같은 필드를 소유하거나 검증에서 충돌이 나면 설치를 중지한다. 기존 사양에서 관리해야 할 필드를 먼저 분리한다.

```bash
set -eu
target=assign  # 다음 대상은 classification, inference 순서
dir=src/infra/registry
python3 "$dir/verify_workers.py" "$target" --before
python3 "$dir/worker_delivery.py" render "$target" > "$target-desired.json"
python3 "$dir/worker_delivery.py" bootstrap "$target" > "$target-bootstrap.json"
kubectl create --dry-run=server -f "$target-bootstrap.json"
kubectl apply --server-side --dry-run=server --validate=false --field-manager=argocd-controller -f "$target-desired.json"
```

기존 ConfigMap 마운트 이름만 충돌하면 아래 절차로 먼저 이관한다. 다른 필드까지 충돌하면 중단한다. 생성기는 API 조회와 로컬 패치 파일 작성만 수행한다. 운영자는 forward와 rollback을 검토하고, 검증한 GitOps 파일과 동일한 리비전인지 확인한다. generation 또는 마운트가 달라지면 다시 검토한다.

```bash
python3 "$dir/worker_transition.py" "$target"
deployment=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["metadata"]["name"])' "$target-desired.json")
ns=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["metadata"]["namespace"])' "$target-desired.json")
kubectl -n "$ns" patch deployment "$deployment" --type=json --patch-file "$target-forward.json" --dry-run=server
# 승인된 최초 전환에서만 실행한다.
kubectl -n "$ns" patch deployment "$deployment" --type=json --patch-file "$target-forward.json"
kubectl -n "$ns" rollout status deployment/"$deployment" --timeout=5m
python3 "$dir/verify_workers.py" "$target"
kubectl apply --server-side --dry-run=server --validate=false --field-manager=argocd-controller -f "$target-desired.json"
```

충돌이 해소되고 적용 범위를 검토한 뒤에만 다음 명령을 실행한다.

```bash
kubectl create -f "$target-bootstrap.json"
kubectl -n argocd get application "vip-worker-$target"
# Synced 및 Healthy가 되고 교체가 끝나면 모든 Pod의 SHA-256을 대조한다.
python3 "$dir/verify_workers.py" "$target"
```

검증 도구의 pods/exec는 운영자 권한으로만 사용한다. Argo CD에 추가 권한을 부여하지 않는다. 실제 티켓 생성이나 GPU 호출은 수행하지 않는다.

## 복구

해당 Application의 자동 동기화를 중지한다. 최초 도입 중이면 생성해 둔 rollback JSON을 같은 kubectl patch 명령에 지정해 기존 ConfigMap으로 복원한다. 파일 내용 또는 배열 위치가 바뀌어 test가 실패하면 현재 상태를 재검토한다. 이후 릴리스 장애는 해당 workers 경로만 직전 검증본으로 되돌리고 다른 앱의 변경은 유지한다. develop에도 수정 또는 되돌리기 PR을 반영한다. 롤아웃, 파일 해시, 적체와 준비 상태를 확인한 후 자동 동기화를 다시 활성화한다.
