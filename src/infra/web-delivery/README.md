# 운영 웹 배포

대상은 voc-live의 web과 vip-aws-softening이다. PDF 변경과 운영 승격은 따로 적용할 수 있다. 웹은 RollingUpdate로 교체하고 단일 순화 워커는 새 웹이 준비된 뒤 교체한다. Secret 본문·운영 환경변수·kubeconfig는 Git과 Actions에 올리지 않는다.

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

기존 vip-aws-softening 한 개가 웹과 같은 AMD64 이미지를 사용한다. VOC_LLM_PROVIDER=aws_gpu일 때만 전용 GPU 클라이언트를 사용한다. 평일 한국 시간 13시 이상 18시 미만에만 추론하며 장애나 운영 시간 외에 다른 제공자로 전송하지 않는다. 호스트·CA·API 키와 기존 데이터베이스 연결은 클러스터에서 유지한다. 컨테이너 빌드 검사는 외부 네트워크를 끄고 실행한다.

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
