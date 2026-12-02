# 팀 Discord 폼 연동

`#voc-수집채널`의 `/문의접수`는 별도 봇으로 실행한다. 로컬 봇이 배송·결제 제출과 문의자 본인이 스레드에 추가한 답글을 로컬 대기열에 보관한다. 전달 프로세스가 팀 웹의 `POST /api/intake/discord-form`으로 전송하고 202를 받으면 대기열에서 처리 완료로 표시한다. 최종 티켓 번호는 팀 티켓 목록에서 확인한다.

문의자가 직접 삭제한 스레드는 Discord 감사 로그로 확인한다. 이 기능을 사용하려면 봇에 서버의 **감사 로그 보기** 권한이 필요하다. 팀 웹이 삭제 이벤트를 수신할 수 있도록 먼저 갱신한 다음 문의 봇과 전달 프로세스를 갱신한다.

접수 API는 서명과 팀 채널을 확인하고, 팀 DB의 기존 Discord 연결과 도메인 카테고리를 조회한다. 새 요청은 Bronze와 표준화 대기열에 함께 저장된다. 동일 Discord 메시지를 다시 전송해도 티켓이 중복 생성되지 않는다. 팀 서버의 기존 환경값과 일반 채팅 접수는 유지된다.

## 실행

전용 Discord 봇을 팀 서버에 설치하고 `#voc-수집채널`의 채널 보기, 메시지 내용과 기록 읽기, 메시지 및 스레드 전송, 비공개 스레드 생성 권한을 확인한다. 로컬 봇 토큰과 팀 백엔드 공개키에 대응하는 개인키는 각각 로컬 파일로 관리한다.

저장소 루트에서 실행한다.

```sh
export DISCORD_FORM_BRIDGE_BOT_TOKEN_FILE=/absolute/path/discord-token
export DISCORD_FORM_BRIDGE_SIGNING_KEY_FILE=/absolute/path/signing.pem
docker build -f tools/discord-form-bridge/Dockerfile -t ticats-discord-form-bridge:local src
docker compose -f tools/discord-form-bridge/compose.yaml up -d
docker compose -f tools/discord-form-bridge/compose.yaml logs --tail=30
```

기본 URL은 `192.168.0.16`의 팀 시연 서버다. LAN HTTP에서는 가상 문의로 시연한다. 실제 고객 데이터를 전달할 때는 팀 서버의 HTTPS 주소를 `DISCORD_FORM_BRIDGE_URL`로 지정한다. 인증은 전송 서명으로 검증하며 봇 토큰과 개인키는 전송하지 않는다.

팀 DB에 기존 채널 연결과 배송·결제 카테고리가 있어야 한다. 누락된 경우 API는 409를 반환하고 제출은 로컬 대기열에 남는다. 대상 DB 설정을 확인한 뒤 대기열에서 재전송된다.
