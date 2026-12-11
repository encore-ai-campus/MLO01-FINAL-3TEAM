"""Operator-only enrollment on localhost. Neither OAuth callbacks nor tokens enter the web UI."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from uuid import UUID

from . import gmail_reply as gmail


class SendConsentError(ValueError):
    """The reported grant does not meet the sending mailbox policy."""


def send_scopes(reported):
    try:
        scopes = gmail.check_scopes(reported, "send")
    except (TypeError, ValueError):
        raise SendConsentError from None
    if gmail.EMAIL_SCOPE not in scopes:
        raise SendConsentError
    return scopes


def match_send_consent(session, response):
    if response.status_code == 200:
        token = response.json()
        if "access_token" in token:
            reported = token.get("scope")
            send_scopes(reported)
            # oauthlib compares the literal scope names before it returns credentials.
            # Keep Google's spelling after checking its meaning and required permissions.
            session.scope = reported.split() if isinstance(reported, str) else list(reported)
    return response


def verified_grant(company, mailbox, purpose, creds, scopes, profile, notices=False):
    mailbox = gmail.mailbox_key(mailbox)
    if purpose == "send":
        scopes = send_scopes(scopes)
        if profile.get("email_verified") is not True:
            raise ValueError("Unverified account")
        actual = profile["email"]
    else:
        scopes = gmail.check_scopes(scopes, purpose)
        actual = profile["emailAddress"]
    if gmail.mailbox_key(actual) != mailbox:
        raise ValueError("Wrong mailbox")
    result = {key: getattr(creds, key) for key in ("client_id", "client_secret", "refresh_token")}
    if not all(isinstance(v, str) and v.strip() for v in result.values()):
        raise ValueError("Missing offline credentials")
    return dict(result, company_id=str(UUID(company)), mailbox=mailbox, purpose=purpose,
                scopes=scopes, allow_link_notices=purpose == "send" and notices)


def save(root, grant):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = gmail.grant_path(root, grant["company_id"], grant["mailbox"], grant["purpose"])
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(grant, f)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def enroll(args):
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    if args.purpose == "send":
        flow = InstalledAppFlow.from_client_secrets_file(
            str(args.client), [gmail.SCOPES["send"], "openid", gmail.EMAIL_SCOPE], autogenerate_code_verifier=True)
        session = flow.oauth2session
        session.register_compliance_hook("access_token_response", partial(match_send_consent, session))
        creds = flow.run_local_server(host="127.0.0.1", port=0, prompt="consent", access_type="offline",
                                      login_hint=args.mailbox, timeout_seconds=300)
        scopes = creds.granted_scopes or flow.oauth2session.token.get("scope")
        url = "https://openidconnect.googleapis.com/v1/userinfo"
    else:
        data = json.loads(args.token.read_text(encoding="utf-8"))
        scopes = gmail.check_scopes(data.get("scopes"), "read")
        creds = Credentials.from_authorized_user_info(data, scopes)
        creds.refresh(Request())
        scopes = creds.granted_scopes or scopes
        url = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
    with AuthorizedSession(creds) as session:
        response = session.get(url, timeout=10, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError("Cannot verify mailbox")
        grant = verified_grant(args.company, args.mailbox, args.purpose, creds, scopes, response.json(),
                               getattr(args, "allow_link_notices", False))
    save(args.output_dir, grant)


def main():
    parser = argparse.ArgumentParser(description="회사와 Gmail 계정을 확인해 회신용 자격 증명을 등록합니다.")
    parser.add_argument("--company", required=True, type=lambda s: str(UUID(s)), help="public.company의 UUID")
    parser.add_argument("--mailbox", required=True, type=gmail.mailbox_key)
    parser.add_argument("--output-dir", type=Path, default=Path(".local/gmail-replies"))
    modes = parser.add_subparsers(dest="purpose", required=True)
    send = modes.add_parser("send")
    send.add_argument("--client", type=Path, required=True, help="발송 전용 데스크톱 OAuth 클라이언트 JSON")
    send.add_argument("--allow-link-notices", action="store_true", help="수동 티켓 연결 안내 메일도 허용")
    modes.add_parser("read").add_argument("--token", type=Path, required=True, help="기존 읽기 전용 token.json")
    args = parser.parse_args()
    try:
        enroll(args)
    except SendConsentError:
        sys.exit("등록하지 않았습니다. 발송 전용 클라이언트에서 Gmail 메일 보내기와 계정 이메일 확인을 승인해 주세요. "
                 "메일 읽기·수정 등 추가 권한이 포함되면 등록할 수 없습니다.")
    except Exception as exc:
        # Provider errors can contain account details or the authorization code.
        sys.exit(f"등록하지 않았습니다 ({type(exc).__name__}). 계정, 동의 권한, 파일 경로를 확인해 주세요.")
    print("Gmail 연결 정보를 등록했습니다.")


if __name__ == "__main__":
    main()
