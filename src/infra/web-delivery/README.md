# 운영 웹 배포

대상은 기존 voc-live/web 한 개다. PDF 변경과 운영 승격은 따로 적용할 수 있다. 웹은 단일 Recreate 방식이므로 교체 중 일시적인 503이 발생할 수 있다. Secret 본문·운영 환경변수·kubeconfig는 Git과 Actions에 올리지 않는다.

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

develop 병합 후 CI와 두 플랫폼 게시가 성공하면 현재 브랜치 헤드와 병합 PR을 다시 검사한다. GitHub Contents API로 기존 파일 SHA가 일치할 때만 갱신한다. Argo CD는 서버 측 부분 적용으로 웹 이미지만 교체한다. 초기 prune, allowEmpty, selfHeal은 모두 끈다. 운영 성공 기준은 Actions 완료 후에도 Application의 목표 Git 커밋 및 Synced/Healthy, 실제 웹 이미지 digest, 로그인과 티켓 조회 성공이다. startupProbe는 시작 시 로그인·DB·PDF 경로를 검사한다. 외부 사용자 인증과 전체 티켓 생성은 별도 시험한다.

실패하면 VIP_WEB_AUTO_PROMOTE를 false로 변경하고 진행 중인 승격 작업이 없는지 확인한다. GitOps 브랜치에서 직전 정상 커밋으로 git revert 후 동기화와 실제 응답을 확인한다. 초기 이관 이전에만 이전 Deployment 리비전으로 복구한다. 데이터베이스·볼륨·수집기·AWS 리소스는 이 배포의 관리 대상에서 제외한다.
