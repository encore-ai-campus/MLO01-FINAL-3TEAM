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
