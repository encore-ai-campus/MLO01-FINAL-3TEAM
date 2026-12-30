# Discord 상담사 회신용 HTTPS 연결

`component/`는 기존 Forms Gateway와 웹을 같은 네임스페이스에 두는 Kustomize 구성 요소다.
자동 배포 경로에 연결하지 않았다. 수집용 18767 서비스와 mTLS 정책은 기존 구성을 유지한다.

```text
web → https://discord-reply-mcp:8443/mcp → Gateway Pod의 Caddy → http://127.0.0.1:18769/mcp
```

발송 토큰은 HTTPS 구간에서 Bearer 헤더로 전달된다. Caddy는 /mcp만 전달하고
수집 서버에 접근하지 않는다. 18769는 Pod 내부에만 바인딩한다.

## 로컬 확인

Python 3.11 이상과 Git, kubectl, 로컬 Docker가 PATH에 있어야 한다.
저장소 루트에서 다음 명령으로 재현한다.

```shell
python -B src/infra/discord-reply/lab/run.py
```

스크립트는 kubectl kustomize로 0개 복제본을 가진 예제 Deployment에 패치를 병합하고
Secret 참조와 포트를 점검한다. 클러스터 API를 사용하지 않는다.
이미지 빌드는 캐시가 없으면 의존성을 내려받는다. 테스트는 외부 네트워크가 없는
컨테이너에서 실행하며 임시 인증서와 토큰은 컨테이너 종료 시 사라진다.
실제 Caddy와 Gateway를 사용하고 Discord API와 DB는 모의 객체로 대체한다.
모의 K8s 파일은 렌더링 전용이므로 클러스터에 적용하지 않는다.

## 운영 반영 전 준비

1. V0003과 발송 시작 시각 갱신 권한을 점검한다. #409를 포함한 Gateway와 웹 이미지가 필요하다.
   기존 배포 이름과 컨테이너 이름은 각각 discord-forms-gateway / discord, web / web이다.
   선택자는 app=discord-forms-gateway와 app=web이다. 기존 DNS 허용과 수집 정책을 유지하고
   다른 NetworkPolicy가 8443 접근 범위를 넓히는지 확인한다.
2. 다음 Secret을 같은 네임스페이스의 비밀 관리 시스템에서 공급한다.
   저장소에는 인증서, 개인 키, 실제 회사 파일과 토큰을 넣지 않는다.

| Secret | 키 | 공급 대상 |
|---|---|---|
| discord-reply-auth | company_id, token | Gateway의 티켓 회사 UUID와 별도 회신용 Bearer 토큰 |
| discord-reply-tls | tls.crt, tls.key | Caddy의 서버 인증서 체인과 개인 키. DNS SAN은 discord-reply-mcp |
| discord-reply-ca | ca.crt | 웹에서 해당 내부 서버만 검증할 전용 CA 공개 인증서 |
| mcp-replies | 회사 UUID에 .json을 붙인 키 | 웹의 [회사별 연결 파일](../../../docs/channel-reply-operations.md) |

3. 회사 파일의 discord 항목에 기존 길드 ID, 수집 회사 ID, 상위 채널 ID를 사용한다.
   endpoint는 위 HTTPS 주소와 정확히 일치해야 한다. token에는 discord-reply-auth의
   token과 같은 값을 공급한다. Discord 봇 토큰은 사용하지 않는다. 기존 다른 채널의
   회사별 설정을 보존한다. Gateway는 하나의 회사 UUID만 처리한다.
4. 배포 전 실제 기본 구성에 component를 병합해 렌더링 결과를 비교한다. 이 구성은
   VOC_MCP_REPLY_PROVIDERS를 수정하지 않는다. 기존에 discord가 활성화되어 있다면
   구성 추가만으로 새 연결이 사용될 수 있으므로 먼저 확인한다. 초기 Secret 누락이나
   잘못된 회사 UUID는 수집에도 영향을 줄 수 있다. 토큰은 subPath로 마운트되고 인증서는
   시작할 때 읽으므로 교체 시 웹과 Gateway의 갱신 순서 및 재시작을 계획한다.
5. 별도 승인 후 클러스터에서 웹의 DNS, TLS, 무인증 401, 인증한 tools/list와
   타 Pod의 접근 차단을 확인한다. 발송 목록에는 send_voc_reply 하나만 있어야 한다.
   수집 목록은 기존 읽기 도구 두 개를 유지해야 한다. 이 단계에서는 tools/call을 호출하지 않는다.
   모든 대상 회사의 검증을 마치면 발송 채널 활성화를 별도로 결정한다.
