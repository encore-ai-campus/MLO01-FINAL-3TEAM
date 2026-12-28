# 웹 응답 시간 측정과 복구

## 적용 범위

- CloudFront는 로그인 화면의 CSS, JS 두 개, 로고에만 GET과 HEAD 요청을 캐시한다. 기존 호스트 검증 함수는 유지한다. 관리형 CachingOptimized는 쿠키, 인증 헤더, 쿼리 문자열을 원본에 보내지 않는다. 최소 TTL이 1초이므로 비공개 응답이나 쿼리로 버전을 구분하는 파일은 추가하지 않는다. 기본 동작은 계속 캐시를 사용하지 않는다.
- Nginx는 WhiteNoise가 공개로 명시한 허용 MIME 유형의 정적 파일 중 해시가 없는 주소에는 브라우저 60초, 공유 캐시 300초를 지정한다. HTML, 쿠키 설정, 비공개 응답, 오류는 제외한다. 긴급 교체 시 해당 경로만 무효화한다.
- 프록시 워커마다 유휴 연결을 최대 16개씩 120초간 보존한다. 활성 연결 수 제한과는 별개다.
- Django는 첫 요청의 초기화 비용을 기동 단계로 옮기도록 로그인 URL과 템플릿을 준비한다. 백그라운드 작업 중복을 피하려고 워커 수는 유지한다.

## 콘텐츠 해시 적용 순서

1. 웹 이미지 빌드에서 collectstatic이 로그인 파일 4개의 원본과 12자리 해시 사본을 만든다. 모든 웹 Pod의 staticfiles.json이 같은지 확인한다. 이때는 기존 주소를 유지한다.
2. 아래 절차로 프록시와 CloudFront를 배포한다. 네 경로의 물음표는 한 자리씩 총 12자에 매칭한다. Nginx에서 12자리 16진수 경로, 공개 immutable 응답, 쿠키 없음, 유형과 상태까지 확인한 파일에만 1년 캐시를 적용한다. 원본 URL은 기본 동작으로 돌아간다.
3. 웹에만 `VIP_HASHED_LOGIN_ASSETS=1`을 설정한다. 새 주소 4개의 응답·캐시를 확인한다. 롤백하거나 파일을 변경할 때는 먼저 이 값을 끄고 모든 웹 복제본의 전환을 확인한 후 이미지를 교체한다. 이전 해시 파일이 필요한 동안에는 이전 버전을 별도로 보존한다.

## 검증과 적용

```bash
python3 -B infra/aws/ops/test_proxy_local.py
python3 -B infra/aws/ops/test_proxy_local.py --check-idle
python3 -B infra/aws/ops/probe_page.py "$WEB_DOMAIN"
python3 -B infra/aws/ops/alb_metrics.py "$ALB_NAME"
```

처음 두 명령은 로컬 Docker와 OpenSSL로 외부 연결 없이 프록시를 검증한다. 세 번째는 공개 HTML을 받은 뒤 HTML에 명시된 CSS·JS·이미지를 병렬로 요청한다. 렌더링과 JS 실행은 제외한다. 마지막 명령은 서울 리전에서 완료된 네 시간의 ALB 지표를 읽는다.

1. 계정, 대상과 상태를 확인하고 기존 프록시 설정을 백업한다. 승인된 도메인과 ALB 이름으로 변경 전후 같은 네트워크에서 측정한다.
2. `proxy-http` 출력은 `/etc/nginx/conf.d/00-vip-latency.conf`, `proxy` 출력은 `/etc/nginx/vip-internal.conf`에 둔다. 인증서, 호스트 매핑과 로그 순환을 유지한다. 문법 검사 후 한 대씩 reload한다.
3. 준비 상태, 로그인과 네 정적 파일의 200 응답, HTML의 private/no-store, 운영 콘솔 404, ALB 대상의 healthy 상태를 확인한다.
4. CloudFront 배포 후 같은 POP에서 HTML은 계속 Miss, 네 파일은 초기화 후 Hit인지 확인한다. 과거 Terraform 정의로 적용하면 정책이 제거될 수 있으므로 적용 전 계획을 확인한다.
5. 웹 앱은 기존 GitOps 절차를 따른다. 새 이미지로 전환한 뒤 app_ms가 숫자로 바뀌는지 확인한다. 배포 전에는 대시가 기록된다.

## 지표 해석

- 같은 연결의 /readyz와 /login/ 첫 바이트 시간을 비교한다. /readyz는 CloudFront, ALB와 프록시 응답을 포함한다.
- ALB TargetResponseTime은 대상에 요청을 보낸 뒤 응답 헤더를 받을 때까지의 시간이다.
- /var/log/nginx/vip-timing.log의 connect_s, header_s, upstream_s, request_s는 초 단위 누적값이다. header_s에 연결 시간도 포함된다. 외부 응답의 X-Amz-Cf-Id와 로그의 cf_id로 같은 요청을 대조한다. 식별자와 원본 로그는 공개하지 않는다.
- 프록시에서 활성 서브넷 라우터로 tailscale ping을 실행해 직결과 릴레이를 구분한다. 왕복 시간에는 물리망 지연도 포함된다.
- Traefik의 traefik_service_request_duration_seconds_sum 증가량을 같은 라벨의 count 증가량으로 나누면 해당 구간의 서비스 평균을 구할 수 있다. 다른 트래픽도 포함될 수 있다.
- app_ms는 ASGI 진입부터 첫 응답 헤더까지의 밀리초다. Nginx는 외부로 나가는 측정 헤더를 제거한다. 구간은 겹치므로 시간을 합산하지 않는다.

- 웹 Pod의 web_timing 로그에서 cf_id로 요청을 연결한다. app_ms는 첫 헤더, total_ms는 전송 완료까지의 시간이다. db_ms와 db_max_ms는 Django 커서의 execute와 executemany에 소요된 누계 및 최댓값이다. 연결 대기와 결과 순회는 포함하지 않는다. SQL과 사용자 입력은 기록하지 않는다.

## 복구

프록시는 백업한 서버 설정을 복원하고 새 http 설정을 include 경로 밖으로 옮긴다. 문법 검사 후 reload하고 정상 여부를 확인한다. CloudFront에서는 새로 추가한 네 경로만 제거하고 기본 동작과 WAF는 유지한다. 웹 앱은 기존 GitOps에서 직전 정상 이미지로 복구한다. DB 마이그레이션은 없다.
