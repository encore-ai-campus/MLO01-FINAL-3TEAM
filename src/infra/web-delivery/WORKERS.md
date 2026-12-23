# Web 2개와 PDF·관리 워커 각 1개로 전환

## 배치 원칙

| Deployment | 개수 | CPU·메모리 요청 | 배치와 역할 |
| --- | ---: | --- | --- |
| web | 2 | 각 250m, 384Mi | 서로 다른 두 노드에 한 개씩 배치한다. 기존 web Service와 Ingress를 유지한다. |
| pdf-worker | 1 | 500m, 1536Mi | 원래 웹 노드의 Docling 이미지와 PostgreSQL 큐를 재사용한다. 최대 2 CPU와 4Gi를 사용한다. |
| management-worker | 1 | 50m, 128Mi | 웹 노드 중 예약 여유가 큰 노드를 선택한다. 최대 500m, 384Mi로 제한한다. |

전용 DB 노드는 제외한다. 웹은 두 대상 노드에 걸쳐 필수 Pod anti-affinity를 적용한다. 따라서 한 노드가 내려가면 다른 노드에서 한 개만 서비스할 수 있다. 노드가 복구되기 전까지 두 번째 Pod는 대기한다. 배포 중 단일 워커의 중복 실행을 피하기 위해 워커 두 종류는 각각 Recreate 전략을 쓴다.

## 사전 확인

- 이 PR을 병합해 새 이미지가 기존 단일 웹에 배포되고 Argo CD가 Synced/Healthy인 상태에서 시작한다. 최초 전환 동안 다른 이미지 승격을 일시 정지한다. `VIP_SPLIT_WORKERS_AUTO_PROMOTE`는 아직 켜지 않는다.
- 새 이미지에 들어 있는 `python manage.py help run_platform_worker`를 확인한다. 기존 PDF 작업이 끝난 뒤 신규 PDF 발행을 잠시 멈춘다. 미처리 항목은 기존 테이블에 남는다. DB 마이그레이션은 없다.
- 두 웹 노드 모두 기존 웹의 tokenizer 호스트 경로에 동일한 tokenizer.json을 읽기 전용으로 준비한다. 원본과 두 사본의 SHA-256을 `src/infra/runpod-inference/weights.sha256`의 models/embedding/tokenizer.json과 대조한다. 다른 버전은 덮어쓰지 않는다. 기존 웹 노드에는 PDF 전용 이미지가 남아 있어야 한다.
- 내부 DB, 추론 서버, 외부 회신 및 레지스트리 접근을 두 웹 노드에서 확인한다. 워커는 기존 웹의 비밀정보 중 역할별 허용 목록만 참조한다. 관리 워커는 Canary API, 토큰, Argo 애플리케이션 또는 RunPod 설정이 있을 때만 해당 점검을 시작한다. AWS GPU 전용이며 Canary 설정도 없을 때에는 대기한다. RunPod 전환 시 관리 워커에도 기존 웹과 동등한 최소 HTTPS 송신 규칙을 별도로 확인한다. 웹은 프로세스마다 필요한 시점에 RunPod 가용성을 재확인한다.
- 새 배포에는 기존 웹 이미지의 digest를 사용한다. web Pod에는 `VOC_SPLIT_WEB_WORKERS=1`을 지정해 웹 기동 시 백그라운드 처리를 시작하지 않는다. 기존 단일 프로세스 환경은 값을 지정하지 않는다.

## 최초 적용

이 디렉터리에서 실행한다. WEB_A와 WEB_B는 실제 웹 노드 이름, MANAGER는 둘 중 한 노드 이름이다. 출력 파일에는 운영 설정이 있으므로 저장소 밖 로컬 보호 경로에서만 취급한다. 출력 내용을 Actions 로그, Git, 발행한 이슈에 붙이지 않는다.

```bash
set -euo pipefail
umask 077
private=$(mktemp -d)
plan="$private/plan"
kubectl -n voc-live exec deploy/web -- python manage.py help run_platform_worker
kubectl -n voc-live get deploy web -o json | python3 -B split_workers.py \
  --web-nodes "$WEB_A" "$WEB_B" --manager-node "$MANAGER" --output "$plan"
for role in pdf management; do
  kubectl create --dry-run=server -f "$plan/$role.json" -o name
done
kubectl -n voc-live patch deploy web --type=json --patch-file="$plan/web-patch.json" --dry-run=server -o name
```

API 검증 후 아래 순서로 전환한다. 웹의 resourceVersion이 바뀌면 원본부터 다시 확인한다. 이전 Pod가 모두 종료되기 전에는 새 관리 워커를 시작하지 않는다.

```bash
kubectl -n voc-live patch deploy web --type=json --patch-file="$plan/web-patch.json"
kubectl -n voc-live rollout status deploy/web --timeout=420s
kubectl -n voc-live get pod -l app=web -o wide
kubectl -n voc-live exec -i deploy/web -- python - < verify.py
for role in pdf management; do
  kubectl create -f "$plan/$role.json"
  kubectl -n voc-live rollout status "deploy/$role-worker" --timeout=300s
done
```

1. web Service의 준비된 엔드포인트 두 개가 각각 다른 노드의 웹인지 확인한다. 로그인과 티켓 조회, 샘플 PDF 등록 한 건의 완료와 초안 한 건, 관리 워커의 활성 기능을 확인한다. PDF 워커는 종료 요청 뒤 진행 중인 한 건을 마무리하며 파서 제한 900초보다 긴 960초의 종료 유예를 사용한다.
2. 기존 클러스터에서는 `kubectl apply -f worker-delivery.yaml`로 두 Deployment의 get·patch만 부여한다. 새 클러스터에서 core.rb의 같은 옵션을 사용했다면 추가 역할은 생략한다.
3. `VIP_SPLIT_WORKERS_AUTO_PROMOTE=true`와 기존 승격 설정을 켜고 다음 검증된 릴리스부터 세 Deployment의 digest 일치와 Argo CD 동기화를 확인한다. 이 변수는 기존 리소스의 이미지 갱신만 담당한다. 최초 생성은 위 단계에서 수행한다. 기존 순화·임베딩 승격 변수는 유지한다.
4. 전환 후 기존 web 전용 pdf.yaml, registry.yaml을 다시 적용하지 않는다. PDF 점검 명령은 deploy/pdf-worker에서 실행한다.

## 복구

이미지 승격을 멈춘다. 이미 GitOps가 워커를 관리하면 마지막 정상 이미지로 세 역할을 함께 복구한다. 분리 자체를 되돌리려면 GitOps에서 두 워커 항목만 먼저 제외하고 동기화한 다음 자동 승격 변수를 끈다. prune은 꺼진 상태로 유지한다. 워커 중 생성된 대상만 0개로 줄이고 PDF 처리가 끝나 Pod가 모두 종료됐는지 확인한다. 최초 전환과 같은 이미지일 때 아래 복원 패치를 사용한다. 이미지가 바뀐 경우 현재 Deployment와 대조한 뒤 원래 웹 구성과 정상 이미지로 복원한다.

```bash
kubectl -n voc-live patch deploy web --type=json --patch-file="$plan/web-restore.json"
kubectl -n voc-live rollout status deploy/web --timeout=420s
kubectl -n voc-live exec -i deploy/web -- python - < verify.py
```

기존 웹의 큐 소비와 로그인 상태를 확인한 뒤 기존 승격을 재개한다. 전환 완료 후 운영 설정이 포함된 작업 파일은 조직의 보관 정책에 따라 정리한다.
