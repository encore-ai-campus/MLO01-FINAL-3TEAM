# 운영 웹 배포

독립 배정 워커, 분류 모듈, 클러스터 DNS의 [운영 설정 복원 절차](SERVING.md)를 참고한다.

기본 대상은 voc-live의 web과 vip-aws-softening이다. ticket-embeddings는 아래 초기 전환 후에 관리한다. PDF 변경과 운영 승격은 따로 적용할 수 있다. 웹은 RollingUpdate로 교체하고 단일 순화 워커는 새 웹이 준비된 뒤 교체한다. Secret 본문·운영 환경변수·kubeconfig는 Git과 Actions에 올리지 않는다.

웹을 두 개로 늘리는 배포는 [웹·PDF·관리 워커 전환 절차](WORKERS.md)를 따른다. 아래 단일 웹용 PDF 경로 검사는 전환 전 환경에 적용한다.

## PDF 환경

기존 웹이 고정된 노드에 동일한 Docling 이미지가 있어야 한다. ImageVolume과 subPath를 지원하고 해당 런타임에서 Python과 네이티브 라이브러리 실행이 가능한지 먼저 시험한다. 기존 환경의 pdf-runtime이 /runtime에 env와 models를 복사하는 구성인지 확인하고 이 디렉터리에서 sh ops.sh pdf를 실행한다. 이미지가 바뀌면 태그를 새 버전으로 바꾸고 검증한다. 테스트는 저장소 루트에서 실행한다.

```sh
kubectl -n voc-live exec -i deploy/web -- python -c 'import sys;from apps.skills.policy.scripts.parse_pdf import parse_pdf;assert parse_pdf(sys.stdin.buffer.read())' < src/backend/tests/fixtures/mixed-policy.pdf
```

## 초기 이관

1. 기존 배포기의 쓰기 중지와 운영 커밋을 확인한다. GHCR의 read:packages 전용 자격 증명을 voc-live/vip-web-registry에 별도 주입한다. 실제 AMD64 digest를 사용해 대상 노드에서 imagePullPolicy Always로 단발성 pull을 검증한다. 기존 웹 이미지를 노드에서 다시 실행할 수 있는지 확인한 후 sh ops.sh registry로 인증 참조와 시작 검사를 추가한다.
2. Argo CD가 없는 클러스터에서만 Core v3.6.7의 [고정 원본](https://raw.githubusercontent.com/argoproj/argo-cd/803c55c4f03d8800ec228b9c24dd302c23df2ec1/manifests/core-install.yaml)을 받는다. argocd 네임스페이스 생성 후 ruby core.rb core-install.yaml로 해시를 검증하고 권한을 제한한 JSON을 검토해 kubectl apply --server-side -f 로 설치한다. 클러스터의 Deployment 조회와 voc-live/web patch만 추가한다. 별도 UI는 열지 않는다. 웹 변경 권한은 웹의 서비스 자격 증명에도 영향을 줄 수 있으므로 GitOps 브랜치 쓰기를 신뢰된 운영자와 배포 작업에 제한한다.
3. 운영 웹과 일치하는 검증된 SHA로 저장소 루트에서 python3 src/infra/registry/render_initial_web.py SHA EMPTY_DIR 를 실행한다. gh와 docker의 읽기 권한이 필요하다. 출력된 web/deployment.json 한 파일로 같은 저장소의 gitops-web-production 독립 브랜치를 초기화한다. 최초에만 수동으로 application.yaml을 적용하고 차이가 이미지와 배포 메타데이터로 한정되는지 확인한 후 sh ops.sh sync를 실행한다.
4. sh ops.sh auto가 최초 동기화·건강 상태·로그인·티켓 조회·PDF 경로를 검증한 뒤 자동 동기화를 켠다. 마지막으로 저장소 변수 VIP_WEB_AUTO_PROMOTE를 true로 설정한다. VIP_GHCR_PUBLISH_ENABLED도 true여야 한다. Actions의 콘텐츠 쓰기 권한은 승격 작업에만 지정한다.

## 정상 운영과 복구

develop 병합 후 CI와 AMD64 이미지 게시가 성공하면 현재 브랜치 헤드와 병합 PR을 다시 검사한다. GitHub Contents API로 기존 파일 SHA가 일치할 때만 갱신한다. Argo CD는 서버 측 부분 적용으로 웹과 순화 워커의 이미지를 순서대로 교체한다. 초기 prune, allowEmpty, selfHeal은 모두 끈다. 운영 성공 기준은 Actions 완료 후에도 Application의 목표 Git 커밋 및 Synced/Healthy, 실제 웹 이미지 digest, 로그인과 티켓 조회 성공이다. startupProbe는 시작 시 로그인·DB·PDF 경로를 검사한다. 외부 사용자 인증과 전체 티켓 생성은 별도 시험한다.

실패하면 VIP_WEB_AUTO_PROMOTE를 false로 변경하고 진행 중인 승격 작업이 없는지 확인한다. GitOps 브랜치에서 직전 정상 커밋으로 git revert 후 동기화와 실제 응답을 확인한다. 초기 이관 이전에만 이전 Deployment 리비전으로 복구한다. 데이터베이스·볼륨·수집기·AWS 리소스는 이 배포의 관리 대상에서 제외한다.

## AWS GPU 전환과 Discord 순화 워커

기존 vip-aws-softening 한 개가 웹과 같은 AMD64 이미지를 사용한다. VOC_LLM_PROVIDER=aws_gpu일 때만 전용 GPU 클라이언트를 사용한다. 매일 한국 시간 09시 이상 18시 미만에만 추론하며 장애나 운영 시간 외에 다른 제공자로 전송하지 않는다. 호스트·CA·API 키와 기존 데이터베이스 연결은 클러스터에서 유지한다. 컨테이너 빌드 검사는 외부 네트워크를 끄고 실행한다.

1. 기존 워커가 단일 복제본, Recreate, run_discord_softening 명령, 준비 파일 검사와 GPU 설정을 유지하는지 확인한다. vip-web-registry 인증 참조를 추가하고 동일한 검증 이미지 pull을 확인한다.
2. VIP_SOFTENING_AUTO_PROMOTE=true로 core.rb를 렌더링하면 vip-web-delivery Role의 patch 대상에 vip-aws-softening 하나가 추가된다. 기존 클러스터에서는 Role 차이만 적용한다. 서버 측 부분 적용 전 Deployment의 이미지 이외 설정이 기존 관리자의 소유로 남는지 확인한다.
3. GitHub 변수 VIP_SOFTENING_AUTO_PROMOTE를 true로 지정한다. 운영 브랜치의 단일 파일에 두 Deployment를 List로 기록한다. 웹이 준비되면 두 번째 동기화 단계에서 워커가 교체된다. Git 승인 기록은 배포 성공과 구분한다.
4. 최초 이관 때 두 Pod의 실제 이미지와 게시 digest를 확인한 뒤 원본 이미지 내 GPU 파일과 임시 마운트의 해시를 대조한다. 일치할 때만 웹, 워커 순으로 gpu-code 마운트와 해당 볼륨만 해제한다. 인증서와 Secret은 유지한다. 워커 실행 명령, 복제본 수, 준비 상태와 웹의 verify.py를 다시 확인한다.
5. 복구 시 두 항목을 함께 직전 정상 digest로 되돌린다. GPU 코드가 포함되기 전의 이미지로 복구하려면 기존 코드 마운트부터 복원한다. 워커 승격 플래그를 끄더라도 prune이 비활성이라 기존 워커는 자동 삭제되지 않는다.

### 제목 요약과 순화 검증

한 줄 요약은 AWS 전용이다. 공급자가 설정되지 않았거나 운영시간 밖이거나 요청이 실패하면 503과 상담사 안내를 반환한다. 다른 모델을 재호출하지 않는다. 인수인계 요약과 순화의 기존 라우팅 설정은 유지한다.

1. PR과 이미지 게시 전에 AMD64에서 제목 요약, 순화 스키마, 라우팅 회귀 테스트를 실행한다. 숫자가 없는 제목에만 숫자 추가를 제한하고 본문의 금액과 원래 제목의 숫자는 개별 필드 검증으로 보존한다.
2. 병합 후 웹과 순화 워커가 동일한 새 digest로 교체됐는지 확인한다. 두 Pod의 앱 소스 경로에 이전 gpu-code 마운트가 없고 GPU 인증용 마운트와 환경 설정이 유지되는지 확인한다. 기존 배포의 소스 마운트가 남았다면 위 초기 이관 절차를 먼저 완료한다.
3. 운영시간에 합성 문의로 한 줄 제목과 순화 결과를 검증한다. 예를 들어 ‘배송 지연’ 제목과 ‘7일 지연’ 본문에서 7은 본문에만 있어야 한다. 운영시간 밖에는 모델 호출 없이 안내가 나오는지 확인한다.
4. 기존 Mac 터널은 이전 웹 복제본이 모두 종료되고 해당 연결을 쓰는 다른 워크로드가 없음을 확인한 후 해제한다. 이전 digest로 되돌릴 때는 제목 요약의 연결 의존성도 함께 점검한다.

## 티켓 임베딩 게이트웨이 전환

기존 Deployment `voc-live/ticket-embeddings` 한 개만 갱신한다. Intel 모델 서버와 DB 설정은 그대로 둔다.
기존 `/app`의 ticket-entry ConfigMap은 복구용으로 남긴다. 운영 이미지는 `/opt/vip-gateway`에서
기존 상대 명령 `python worker.py`를 실행한다. 로컬 빌드의 기본 경로는 계속 `/app`이다.

1. 기존 웹 게시와 승격에 필요한 두 변수 `VIP_GHCR_PUBLISH_ENABLED`, `VIP_WEB_AUTO_PROMOTE`를 확인한다.
   GitHub 저장소 변수 `VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE`가 없거나 false면 최초 전환을 하지 않는다.
   먼저 `candidate`로 두고 develop 병합 후 GHCR web pilot의 publish-gateway 로그에서 검증된 digest를 확인한다.
   이 단계에서도 기존 웹·순화 배포는 진행된다. 게이트웨이 검증에 실패하면 해당 실행의 전체 승격을 차단한다.
2. 새 비공개 패키지 `vip-ticket-embeddings`에 대해 기존 `vip-web-registry`가 읽기 가능한지 확인한다.
   배포 대상 노드에서 같은 Secret과 후보 digest로 일회성 pull 및 import를 시험한다. 실제 큐 소비자는 실행하지 않는다.
   기존 Deployment의 리비전, 이미지, pull 정책, 실행 명령, 작업 경로, 마운트와 이전 노드 이미지의 가용성을 확인한다.
   절대경로로 /app을 실행하거나 새 작업 경로에 마운트가 있다면 전환을 중단한다.
3. 고정 원본을 사용해 `VIP_SOFTENING_AUTO_PROMOTE=true VIP_EMBEDDING_GATEWAY_AUTO_PROMOTE=true ruby core.rb core-install.yaml`로 렌더링한다.
   기존 클러스터에는 `voc-live/vip-web-delivery` Role에서 기존 대상에 ticket-embeddings 하나만 추가되는지 확인하고 해당 Role만 적용한다.
   Argo CD 컨트롤러에 이 Deployment의 get·patch가 허용되는지 확인한다.
4. 대기 및 처리 건수를 확인한 뒤 GitHub 변수를 `true`로 전환한다. 다음 develop 병합 시 웹과 순화 이후 wave 2에서 반영한다.
   단일 Recreate 워커의 교체 중에는 일시적인 검색 지연이 생길 수 있다.
   Dockerfile 또는 네 개 실행 파일이 바뀌면 새 이미지를 게시한다. 변경이 없으면 기존 GitOps digest와 원본 커밋을 다시 검증해 유지한다.
   강제 재빌드가 필요하면 Dockerfile에서 런타임 버전을 명시적으로 갱신한다.
5. Argo CD의 해당 GitOps 리비전이 Synced/Healthy인지, 아래 확인 결과가 게시한 digest와 작업 경로에 맞는지 확인한다.
   이어서 합성 티켓 검색과 규정 질의, 큐 처리 재개를 확인한다.

```sh
kubectl -n voc-live rollout status deploy/ticket-embeddings --timeout=300s
kubectl -n voc-live get pods -o json | jq -r '.items[].status.containerStatuses[]? | select(.name=="ticket-embeddings") | [.image,.imageID,.ready] | @tsv'
kubectl -n voc-live exec deploy/ticket-embeddings -- python -B -c 'import intel_gateway,urllib.request; print(intel_gateway.__file__); print(urllib.request.urlopen("http://127.0.0.1:8080/healthz",timeout=5).status)'
```

복구 시 웹 승격과 게이트웨이 승격을 모두 끄고 실행 중인 작업이 끝났는지 확인한다.
전환 이후에는 GitOps 파일에서 게이트웨이 항목만 직전 정상 버전으로 되돌린다.
최초 전환 실패 시에는 해당 항목을 제거하고 동기화한 뒤, prune이 꺼져 있으므로 기존 Deployment의
이전 리비전으로 직접 복구한다. /app 마운트와 로컬 이미지, 준비 상태를 다시 확인한다.
게이트웨이 변수만 끄면 마지막 GitOps 항목이 유지되므로 자동 롤백되지 않는다.

## DB 배포와 검사

[PostgreSQL 배포 절차](DB_RELEASE.md)에 따라 전용 Job 권한, 통신 정책과 DB 연결을 준비한다.
CI는 이전 버전에서 마이그레이션을 적용한 결과와 신규 설치 구조를 대조한다.
아래 지식 문서 검사는 웹·워커 프로세스가 시작될 때도 유지한다.

### 지식 문서 DB 사전 검사

`Develop local release`의 platform 작업은 `schema-order.txt`를 테스트 DB에 적용하고
`src/backend`에서 `python -m config.schema_preflight`를 실행한다. 실패하면 해당 커밋의
CI 성공을 요구하는 GHCR 승격이 진행되지 않는다. GitHub에 운영 DB 접속 정보를 넣지 않는다.

운영에서는 이미지 승격 후 새 웹 프로세스가 시작을 완료하기 전에 같은 검사를 실행한다.
분리 모드(`VOC_SPLIT_WEB_WORKERS=1`)에서 검사 실패 시 Uvicorn 시작을 거부한다.
Argo CD는 웹이 정상화돼야 다음 동기화 단계(wave 1)의 PDF 워커를 교체한다.
PDF 워커도 준비 파일을 만들거나 큐를 읽기 전에 직접 검사한다.
기존 웹의 롤링 업데이트 설정에 따라 실패 중 가용 복제본 수는 줄어들 수 있다.
GitHub Actions의 성공만으로 운영 배포 성공을 판단하지 않는다.

- 별도의 읽기 전용 연결에서 지식 문서 6개 테이블의 필수 컬럼과 조회 권한, 문서함 구분 컬럼의 타입·기본값·필수 여부·CHECK, 문서함별 UNIQUE와 기존 키 제거를 점검한다.
- 앱이 새 DB 구조에 의존하게 되면 같은 PR에서 `config/schema_preflight.py`의 요구사항과 실패 테스트를 갱신한다. 모든 SQL 변경을 자동 추론하지 않는다. 고객 검색은 같은 회사에서 게시되어 시행 중인 공통 문서로 제한한다.
- 연결과 쿼리는 각각 5초, 잠금 대기는 2초로 제한한다. 자동 DDL이나 데이터 수정은 수행하지 않는다.

### 실패 시 복구 순서

1. Argo CD의 vip-web 동기화 상태와 새 Pod의 로그를 확인한다. 재시작 중이면 `kubectl -n voc-live logs <새-Pod> --previous`에서 `DB schema preflight`를 찾는다.
2. `unavailable`이면 DB 연결·인증·접근 권한을 점검한다. 누락 또는 불일치라면 해당 배포의 SQL과 대조하고 백업 후 승인된 마이그레이션만 적용한다. 변경이 불가능하면 직전 호환 이미지로 GitOps를 복구한다.
3. 새 이미지가 실행 중이면 해당 Pod에서 `python -m config.schema_preflight`로 재검사한다. 기동 실패 시 kubelet의 재시작 결과를 확인하고 Argo CD가 재시도를 소진했을 때 동일 리비전을 다시 동기화한다.
4. vip-web의 Healthy·Synced 상태, 웹 및 PDF 워커의 준비 상태, 지식 문서 관리 양쪽 문서함 조회를 확인한다.

전체 PostgreSQL 구조 검사와 PreSync 도입은 [DB 배포 절차](DB_RELEASE.md)를 따른다.
