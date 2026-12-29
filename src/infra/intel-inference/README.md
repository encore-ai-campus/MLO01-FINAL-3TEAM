# Intel 추론 이관

Mac에 분류 워커와 Argo 컨트롤러를 두고 원격 AMD64 클러스터에서 Stable·Canary 추론을 실행한다. 감성 신규 요청의 사이트 배분율과 Intel 내부 모델 배분율은 별도 설정이다. 카테고리 분류는 기존 경로를 사용한다.

## 기존 설치에 원격 클러스터 연결

1. 원격 네임스페이스에 두 모델 Deployment, 모델용 Service, 아티팩트 Secret, AMD64 이미지가 있어야 한다. 이 차트는 노드에 미리 적재한 이미지를 사용한다. 기존 서비스 selector와 새 차트가 선택하는 Pod의 레이블을 확인한다.
2. Intel의 네임스페이스 읽기 전용 서비스 계정에 `model-manager.yaml`을 적용한다. 추가 쓰기 범위는 기존 모델 Deployment 두 개의 patch다. 컨트롤러 캐시를 위해 pods, services, endpoints, deployments, replicasets, endpointslices의 get/list/watch가 필요하다.
3. Mac에 `src/infra/argocd/intel-inference-project.yaml`을 적용한다. 기존 `argocd-cm`에는 `intel-cache-rbac.yaml`의 단일 키만 병합한다. 이 옵션은 Argo 인스턴스 전체에 적용된다. 컨트롤러에서 API 프록시가 도달 가능한지, 고정 CA와 인증서 SAN이 일치하는지 확인한다.
4. `install_renewal.py --state-dir <비공개 디렉터리> --ca-base64 <CA 파일> --ssh-destination <SSH 별칭> --ssh-port <포트> --tls-server-name <인증서 SAN>`을 Mac에서 실행한다. 설치별 파일은 Git 외부에 둔다. 만료 1시간인 토큰을 20분 간격으로 갱신한다.
5. `src/infra/helm/intel-inference/values.yaml`을 외부 파일에 복사해 이미지와 모델 버전, 기존 Secret 이름을 채운다. `candidate.py render --values <파일> --revision <검토한 커밋 SHA 또는 develop>`의 출력을 Mac Argo에 적용한다. 먼저 Intel API 서버 드라이런에서 두 Deployment의 spec을 비교한다. Argo는 이 두 리소스만 관리하며 자동 prune은 꺼져 있다.

## 모델 선택 및 트래픽

- 웹에서 승인한 MLflow 후보는 Mac 분류 Application에 기록된다. `candidate.py sync`는 차이를 조회한다. `sync --apply`는 원격 Application의 후보 URI와 피처 계약만 갱신하며 동시에 발생한 변경은 리소스 버전으로 감지한다. 서로 다른 모델이 같은 핀으로 추론하는 시간을 막기 위해 변경 시 신규 Intel 배정을 0으로 내리고 기존 Intel 작업이 종료됐는지 확인한다.
- 기존 Mac의 주기적 식별자 동기화 작업에서 `reconcile.py --sync-approved --apply-preview`를 실행할 수 있다. `VOC_INTEL_SSH_DESTINATION`, `VOC_INTEL_SSH_PORT`, `VOC_INTEL_PROBE_DOMAIN`, `VOC_INTEL_STATE_DIR`는 설치별로 지정한다. 새 후보의 Deployment, ReplicaSet, Ready Pod, EndpointSlice, 합성 응답의 식별자가 일치해야 Mac 게이트웨이의 후보 핀이 바뀐다. 분석 정책은 `analysis_template.py --prometheus-url <내부 주소>`로 생성한다. 가중치와 승격은 Argo Rollouts가 관리한다.
- 외부 설치 프로필 `$VOC_LIVE/klue/intel-sentiment-percent`의 정수 값을 배포기가 분류 워커에 반영한다. 0이면 기존 Mac으로 배정하고 양수이면 첫 시도에 해당 비율을 Intel로 보낸다. Intel에 배정된 작업의 다음 시도는 Mac으로 간다.
- 운영 워커에서 `traffic_report.py --minutes 120 --replica <Stable 해시> --replica <Canary 해시>`를 실행하면 실제 고객 문의에 한해 Intel 배정 수, 검증된 성공, 실패 시도, 재시도 성공, HTTP p95를 집계한다. 조회 기간 중 교체된 ReplicaSet도 포함한다. 모델 본문이나 계정 정보는 출력하지 않는다.
- 5%, 25%, 50%, 100% 각 단계에서 실제 응답 식별자, 분류 반영, 오류율·지연 및 Mac 복귀를 검증한다. 현재 워커는 감성 재시도와 카테고리에 Mac 경로가 필요하다. 이 의존성과 대기 작업이 해소돼야 기존 Mac 추론 Pod를 줄일 수 있다.

## Intel Canary 이미지의 GHCR 전환

기본값은 노드에 적재된 이미지다. Stable은 기존 가중치 포함 이미지를 유지한다.

1. develop 대상 PR에서 Ubuntu AMD64 CPU 이미지 두 개의 빌드와 임시 모델 추론을 검증한다.
2. 조직의 패키지 비공개 설정을 확인한다. 저장소 변수 VIP_CLASSIFIER_GHCR_ENABLED가 true이고 관련 경로의 develop 병합 및 CI 검증이 성공해야 게시된다.
3. 같은 실행에 기록된 서버와 모델 로더 digest를 확인한다. 일부만 게시되면 전환하지 않는다. voc-inference 네임스페이스에 읽기 전용 pull Secret을 준비한다. 인증 값은 저장소에 넣지 않는다.
4. 격리 환경에서 기존 모델 URI 및 피처 계약을 검증한 후 Argo CD Helm 설정의 canaryRegistry.servingDigest, canaryRegistry.initDigest, canaryRegistry.pullSecret을 함께 지정한다. 로컬 이미지 값은 보존한다.
5. 이미지 ID와 초기화 컨테이너 종료 상태, 두 모델의 /readyz와 감성·카테고리 추론을 확인한다. 롤백 시 세 설정을 함께 제거하고 기존 로컬 이미지로 복구됐는지 확인한다.

## Stable, 임베딩, 학습 이미지

PR에서는 분류 서버·로더·임베딩과 학습 이미지를 모두 Linux AMD64 환경에서 검사한다. 추론과 학습 이미지는 서로 다른 작업으로 병렬 게시한다. 네 digest와 소스 SHA를 모두 확인한 다음 순서대로 적용한다. 모델 가중치, 학습 데이터와 인증 정보는 이미지에 포함하지 않는다.

- Stable 전환 전 기존 체크포인트와 등록본의 model.safetensors, domains.json 해시 및 피처 계약을 대조한다. 기존 Stable의 버전 표시는 유지한다. Canary 검증이 끝난 뒤 stable.modelUri에 숫자 버전 URI를, stable.customerFeatures에 실제 계약을 지정하고 stableRegistry에 같은 세 필드를 설정한다. 등록본이 없거나 다운로드에 실패하면 전환하지 않는다. 복귀할 때는 stableRegistry 세 필드를 비운다.
- 임베딩과 학습은 클러스터마다 읽기 전용 GHCR Secret을 준비한다. 아래 명령은 저장소 루트에서 각 대상 컨텍스트를 선택한 뒤 따로 수행한다. DIGEST는 해당 AMD64 이미지의 검증된 sha256 값을 사용한다. 패치는 기존 리소스 버전이 변경되면 실패하므로 최신 상태에서 다시 생성한다.

```bash
set -o pipefail
# Intel2
kubectl -n voc-embedding get deployment embedding-api -o json |
  python3 src/infra/registry/classifier_pin.py embedding "$DIGEST" vip-ghcr-read |
  kubectl -n voc-embedding patch deployment embedding-api --type=json --patch-file=/dev/stdin --dry-run=server -o name
# AMD64 학습 노드에 WorkflowTemplate이 설치된 경우에만 실행
kubectl -n voc-training get workflowtemplate voc-training -o json |
  python3 src/infra/registry/classifier_pin.py training "$DIGEST" vip-ghcr-read |
  kubectl -n voc-training patch workflowtemplate voc-training --type=json --patch-file=/dev/stdin --dry-run=server -o name
```

기존 선언을 안전한 위치에 보관하고 모의 적용을 확인한 후에만 마지막 명령에서 --dry-run=server를 제거한다. 임베딩은 모델 리비전과 벡터 일치 여부를 확인하고 실패 시 rollout undo로 복귀한다. 학습은 신규 Workflow의 imageID와 작업 결과를 확인하고 실패 시 기존 템플릿을 복구한다. 실행 중인 학습과 MLflow 서버는 변경하지 않는다. 기존 로컬 배포기가 선언을 재생성하면 이미지가 원복될 수 있으므로 다음 릴리스에서 다시 점검한다.

### Intel 임베딩 대기열 분리 적용

규정 질문은 별도 모델 인스턴스와 대기열을 쓴다. 두 인스턴스는 같은 체크포인트를 읽고 리비전이 일치해야 기동한다. 기존 벡터는 다시 만들지 않는다. 동일 리비전의 같은 단일 티켓 질의는 연산을 공유하고 벡터를 최대 128개, 120초간 메모리에서 재사용한다. 캐시 키에는 원문 대신 프로세스별 키로 만든 해시를 사용한다.

기존 TORCH_THREADS 설정을 유지한다. 4로 설정하면 동시 추론 시 두 연산이 각각 최대 4개의 연산 스레드를 사용할 수 있다. 전환 전에 노드의 CPU 여유와 모델 두 벌을 올릴 메모리, 교체 중 Pod 여유를 확인한다. CPU 요청량은 상한을 보장하지 않는다. 전환 후 실제 Intel에서 티켓 검색은 40초, 규정 검색은 5초 안에 게이트웨이로 응답하는지 확인한다. 규정 검색의 웹 요청 제한은 6초다. 같은 게이트웨이 프로세스에서 다른 규정 질문이나 문서 연산이 진행 중이면 새 질의는 최대 800ms 기다린다. 대기 중이거나 실행 중인 질의가 있으면 문서 적재는 최대 300ms 기다린다. GPU 시도 450ms는 추론 API의 5초 응답 제한에 포함된다.

1. 위 Intel2 모의 적용 시 임시 query-reuse 마운트가 남아 있으면 검증된 새 이미지에 한해 `classifier_pin.py embedding "$DIGEST" vip-ghcr-read --remove-query-reuse`를 사용한다. 새 이미지와 함께 해당 server.py 마운트와 볼륨 참조만 하나의 패치로 제거한다. 기존 ConfigMap은 복구용으로 유지한다. 다른 소스 마운트가 있으면 내용을 먼저 확인한다.
2. 적용 후 실제 이미지 ID와 /healthz 리비전을 확인한다. 장문 티켓 처리 중 규정 질문을 보내고 /metrics에서 voc_embedding_engine_queue_requests의 p0_query와 p0_policy_query, 메모리 사용량, 응답 시간을 확인한다. 동일 질문의 단독 및 동시 실행 벡터를 비교한다.
3. 기동 실패, 메모리 초과, 벡터 불일치 시 직전 Deployment 리비전으로 복귀한다. 기존 이미지와 임시 마운트가 함께 복원됐는지 확인한다.
