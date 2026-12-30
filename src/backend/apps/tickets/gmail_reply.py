"""Gmail mailbox grants and reply headers. No Google calls during ticket rendering."""
from email import policy
from email.errors import HeaderParseError
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID


SECRET_DIR = Path("/run/secrets/gmail-replies")
SCOPES = {"send": "https://www.googleapis.com/auth/gmail.send", "read": "https://www.googleapis.com/auth/gmail.readonly"}
EMAIL_SCOPE = "https://www.googleapis.com/auth/userinfo.email"
IDENTITY_SCOPES = {"openid", EMAIL_SCOPE}
NOT_CONNECTED = "Gmail 발송 계정 미연결 · 관리자에게 연결을 요청해 주세요."
BAD_ROUTE = "원본 메일의 회신 주소 또는 대화를 확인할 수 없어 발송을 보류했습니다."
NO_NOTICE = "이 메일함은 티켓 연결 안내 발송을 허용하지 않습니다."
ID = re.compile(r"<[^\s<>@\x00-\x1f\x7f]+@[^\s<>@\x00-\x1f\x7f]+>")


def unfold(value):
    if not isinstance(value, str) or len(value) > 16384:
        raise ValueError("Invalid mail header")
    value = re.sub(r"\r?\n[ \t]+", " ", value)
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value):
        raise ValueError("Invalid mail header")
    return value.strip()


def address(value):
    """Require a single mailbox. Reject named groups, parser recovery and ambiguous lists."""
    value = unfold(value)
    try:
        header = policy.default.header_factory("To", value)
    except (HeaderParseError, IndexError, RecursionError) as exc:
        raise ValueError("Invalid mailbox") from exc
    if (header.defects or len(header.addresses) != 1 or value.rstrip().endswith(",")
            or any(group.display_name is not None for group in header.groups)):
        raise ValueError("Expected one mailbox")
    addr = header.addresses[0]
    if not addr.username or not addr.domain or not addr.addr_spec.isascii():
        raise ValueError("Invalid mailbox")
    return addr.addr_spec


def valid_form_address(value):
    """Only a bare single address, even when the stored submission bypassed the collector."""
    if (not isinstance(value, str) or len(value) > 254
            or not re.fullmatch(r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-zA-Z0-9.-]+", value)):
        return False
    labels = value.split("@")[1].split(".")
    try:
        return (len(labels) >= 2 and address(value) == value
                and all(0 < len(part) <= 63 and not part.startswith("-") and not part.endswith("-")
                        for part in labels))
    except ValueError:
        return False


def matches_from(headers, sender):
    try:
        origin, = [h["value"] for h in headers if h["name"].casefold() == "from"]
        return address(origin) == sender
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def mailbox_key(mailbox):
    if address(mailbox) != mailbox:
        raise ValueError("Expected a bare mailbox address")
    return mailbox.casefold()


def grant_path(root, company, mailbox, purpose):
    if purpose not in SCOPES:
        raise ValueError("Invalid purpose")
    name = sha256(mailbox_key(mailbox).encode()).hexdigest()
    return root / str(UUID(str(company))) / f"{name}.{purpose}.json"


def check_scopes(scopes, purpose):
    if isinstance(scopes, str):
        scopes = scopes.split()
    if not isinstance(scopes, (tuple, list, set)):
        raise ValueError("Missing granted scopes")
    values = {EMAIL_SCOPE if s == "email" else s for s in scopes}
    required = {SCOPES[purpose]}
    if not required <= values <= (required | (IDENTITY_SCOPES if purpose == "send" else set())):
        raise ValueError("Unexpected granted scopes")
    return sorted(values)


def credentials(source, purpose):
    if source.get("source_kind") != "gmail":
        raise ValueError("Wrong channel")
    company, mailbox = str(source["company_id"]), mailbox_key(source["connection_id"])
    data = json.loads(grant_path(SECRET_DIR, company, mailbox, purpose).read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or (data.get("company_id"), data.get("mailbox"), data.get("purpose"))
            != (company, mailbox, purpose)
            or not all(isinstance(data.get(k), str) and data[k].strip()
                       for k in ("client_id", "client_secret", "refresh_token"))):
        raise ValueError("Invalid Gmail grant")
    check_scopes(data.get("scopes"), purpose)
    return data


def message_ids(value):
    value = unfold(value)
    if not value.isascii() or ID.sub("", value).strip():
        raise ValueError("Invalid message ID")
    ids = ID.findall(value)
    if any(len(item) > 980 for item in ids):
        raise ValueError("Message ID exceeds the MIME line limit")
    return ids


def apply_headers(source, headers):
    """An invalid latest message must never fall back to a previous inquiry or to From."""
    fields = {}
    try:
        for h in headers:
            name = h["name"].casefold()
            if name in {"reply-to", "message-id", "references", "in-reply-to"}:
                if name in fields:
                    raise ValueError("Duplicate reply header")
                fields[name] = unfold(h["value"])
        recipient = address(fields.get("reply-to", source["reply_address"]))
        parent, = message_ids(fields["message-id"])
        history = message_ids(fields.get("references", fields.get("in-reply-to", "")))
        if not fields.get("references") and len(history) > 1:
            history = []
        source.update(reply_address=recipient, rfc_message_id=parent,
                      references=" ".join([*dict.fromkeys(item for item in history if item != parent), parent]))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        source.update(reply_address=None, rfc_message_id=None, references=None)


def prepare(source, *, notice=False):
    if not source:
        raise ValueError(BAD_ROUTE)
    try:
        grant = credentials(source, "send")
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError(NOT_CONNECTED) from None
    if notice and grant.get("allow_link_notices") is not True:
        raise ValueError(NO_NOTICE)
    try:
        if (address(source["reply_address"]) != source["reply_address"]
                or source["reply_address"].casefold() == grant["mailbox"]
                or not source["source_conversation_id"]
                or message_ids(source["rfc_message_id"]) != [source["rfc_message_id"]]
                or message_ids(source["references"])[-1] != source["rfc_message_id"]
                or unfold(source["original_subject"]) != source["original_subject"]):
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError):
        raise ValueError(BAD_ROUTE) from None
    return grant


def preview(source):
    try:
        prepare(source)
    except ValueError as exc:
        return {"error": str(exc)}
    return {"recipient": source["reply_address"], "event": str(source["source_event_id"])}
