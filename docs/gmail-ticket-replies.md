# Gmail 티켓 회신

담당 상담사가 티켓 상세에서 받는 주소를 확인하고 **전송**을 누르면 웹 백엔드가 지원 메일함 명의로 Gmail REST API를 호출한다. 상담사 개인 Gmail 로그인이나 별도 발송 서버는 필요 없다. 발송 계정을 연결하지 않은 티켓에서는 내부 메모를 작성할 수 있다.

## 관리자 설정

1. 수집에 사용하는 Gmail 기본 주소와 해당 회사의 UUID를 확인한다. 기존 관리자용 DB 연결에서 다음 읽기 전용 쿼리로 등록된 연결을 확인할 수 있다. 주소나 조회 결과를 이슈나 로그에 올리지 않는다.

   ```sql
   SELECT company_id, source_connection_id
   FROM voc.ticket_source_connection
   WHERE source_channel_type = 'gmail';
   ```

2. Google Cloud에서 Gmail API를 사용 설정하고 발송 전용 **데스크톱 앱 OAuth 클라이언트**를 만든다. 동의 화면에 Gmail 발송 권한과 계정 식별용 이메일 권한을 설정한다. 조직 내부용이면 조직의 앱 접근 정책을 확인한다. 외부 앱을 Testing 상태로 두면 이 권한 조합의 갱신 토큰은 통상 7일 후 만료된다. [Google 권한 목록](https://developers.google.com/workspace/gmail/api/auth/scopes) · [갱신 토큰 만료 조건](https://developers.google.com/identity/protocols/oauth2#expiration)

3. 데스크톱 클라이언트 JSON을 승인할 Mac의 비공개 위치에 저장한다. 아래 명령은 이 변경이 포함된 저장소 루트에서 실행한다. `GMAIL_GRANT_DIR`은 **배포기가 사용하는 수집기 설치 루트** 아래의 `.local/gmail-replies` 절대 경로로 지정한다. 로컬 Compose와 체크아웃이 같으면 아래 기본값을 사용할 수 있다. 브라우저에서 기존 수집기와 같은 지원 메일함으로 승인한다.

   ```sh
   python3 -m venv .venv-gmail
   .venv-gmail/bin/python -m pip install 'google-auth-oauthlib==1.5.0'
   export PYTHONPATH="$PWD/src/backend"
   export GMAIL_GRANT_DIR="$PWD/.local/gmail-replies"
   # COMPANY_UUID, SUPPORT_MAILBOX, OAUTH_CLIENT_JSON은 관리자가 확인한 로컬 값으로 설정한다.
   .venv-gmail/bin/python -m apps.tickets.gmail_oauth \
     --company "$COMPANY_UUID" --mailbox "$SUPPORT_MAILBOX" --output-dir "$GMAIL_GRANT_DIR" \
     send --client "$OAUTH_CLIENT_JSON"
   ```

   Google 동의 화면에서 **사용자를 대신하여 이메일 보내기**와 계정 이메일 확인을 승인한다. 등록 도구는 로컬 루프백으로 승인을 받고 Google이 확인한 계정 주소를 대조한다. 메일 권한은 `gmail.send`만 허용한다. 계정 이메일 확인 권한은 Google이 `email` 또는 `https://www.googleapis.com/auth/userinfo.email`로 반환할 수 있으며, `openid`는 선택 사항이다. 필수 권한이 빠지거나 추가 메일 권한이 있거나 계정이 다르면 기존 등록은 유지된다. **수동 티켓 연결 안내 메일**도 보내려는 메일함에만 `send` 명령에 `--allow-link-notices`를 추가한다. 기본 설정에서는 이 안내와 해당 수동 병합을 보류한다.

4. 웹에서 Gmail 원본의 외부 첨부를 열어야 하면 읽기 권한도 따로 등록한다. 기존 수집기의 `token.json`은 읽기만 하며 변경하지 않는다. 도구가 Gmail 프로필에서 주소를 대조한 뒤 웹에서 사용할 읽기 전용 연결을 만든다. 메일에 직접 포함된 첨부 데이터는 추가 Google 호출 없이 열린다.

   ```sh
   .venv-gmail/bin/python -m apps.tickets.gmail_oauth \
     --company "$COMPANY_UUID" --mailbox "$SUPPORT_MAILBOX" --output-dir "$GMAIL_GRANT_DIR" \
     read --token "$COLLECTOR_READ_TOKEN_JSON"
   ```

5. Mac 배포기는 릴리스 시 이 디렉터리를 웹 컨테이너에만 읽기 전용으로 연결한다. 연결 후에는 토큰을 등록·교체해도 웹 재시작이 필요 없다. 일반 로컬 Compose에서는 등록 후 아래 옵션으로 웹만 시작한다.

   ```sh
   docker compose -f compose.yaml -f compose.gmail-replies.yaml up -d --build ticket-desk
   ```

회사·메일함·용도별 파일은 소유자만 읽고 쓸 수 있게 저장한다. OAuth 클라이언트 JSON을 웹에 마운트하는 디렉터리에 함께 두지 않는다. 기존에 `TASK3_REPLY_CONNECTIONS`에 Gmail 자격 증명을 직접 넣었던 설치는 위 도구로 다시 등록한 다음 예전 Gmail 항목을 제거한다. Discord 설정은 유지한다. 발송 권한을 회수할 때는 해당 발송 파일을 마운트에서 제거하고 Google에서 발송 클라이언트 승인을 철회한다.

## 발송과 실패 처리

- 서버는 해당 회사와 티켓에 등록된 원본 메일에서 받는 주소를 결정한다. 유효한 단일 `Reply-To`가 있으면 그 주소를, 없으면 원래 발신자를 사용한다. 여러 주소, 자기 메일함, 잘못된 회신 정보는 차단한다. 화면을 연 뒤 회신 대상이 바뀌면 새로고침이 필요하다. 참조·숨은참조 수신자를 추가하지 않는다.
- Gmail `users.messages.send`에 원래 `threadId`와 MIME 본문을 전달한다. 원본 제목과 `In-Reply-To`, 이전 `References` 이력을 보존한다. Gmail이 예상 스레드와 발송 ID를 반환한 뒤 티켓에 기록한다. 이는 Google의 접수 확인이며 고객의 최종 수신이나 열람을 보장하지 않는다. [Google 회신 요건](https://developers.google.com/workspace/gmail/api/guides/threads)
- 전송 중이거나 결과가 불명확하면 추가 발송을 막는다. 먼저 지원 메일함의 보낸편지함에서 발송 시각·대화와 발신 `Message-ID`를 대조한다. 검색식은 `in:sent rfc822msgid:ticats.<하이픈을_뺀_ticket_message_id>@<지원메일함_도메인>`이다. 결과를 찾지 못하면 운영 담당자가 조사하며 임의로 발송 상태를 초기화하지 않는다.
- DB 마이그레이션은 없다. 기존 `public.ticket_message`의 요청 키, 원본 이벤트, 상태, Google 메시지 ID와 발송 시각을 사용한다.

## 첫 왕복 검증

1. 테스트 고객 계정에서 지원 메일함에 문의한다. Gmail 필터가 지원 주소로 오는 **각 메일**에 `VOC` 라벨을 적용하는지 확인한다. Google은 같은 스레드의 새 메일에 기존 라벨을 자동 상속하지 않는다. [Google 라벨 안내](https://developers.google.com/workspace/gmail/api/guides/labels)
2. CSV 이관 티켓은 외부로 발송하지 않으므로 방금 수집한 티켓을 담당 상담사로 연다. 받는 주소를 확인한 뒤 한국어로 한 번 회신한다.
3. 지원 메일함의 보낸편지함과 테스트 고객의 기존 대화에서 같은 답변 한 통을 확인한다. 내부 메모를 남긴 뒤 추가 메일이 가지 않는지 확인한다.
4. 테스트 고객이 같은 대화에서 다시 답장한다. 수집과 기존 재문의 연결 정책을 확인한다. 같은 고객·채널에서 유효한 후보가 하나이고 스레드와 카테고리까지 일치하면 자동 연결된다. 카테고리가 달라 검토로 들어가는 경우도 확인한다. 상담사가 보낸 메일이 새 고객 티켓으로 수집되면 확대 적용을 중단한다.
