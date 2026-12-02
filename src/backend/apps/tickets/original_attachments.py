"""List files from collected customer messages and retrieve them on demand."""
import base64
import json
import re
from http.client import HTTPException
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

from config.http import DeskError

from . import gmail_reply
from .delivery import DeliveryError, NoRedirect, gmail_access_token, reply_credentials

MAX_BYTES = 10 * 1024 * 1024
PREVIEW_TYPES = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp"}
DISCORD_CDN = {"cdn.discordapp.com", "media.discordapp.net"}


def gmail_parts(part):
    if not isinstance(part, dict):
        return
    body = part.get("body")
    if isinstance(body, dict) and part.get("filename") and (body.get("attachmentId") or body.get("data")):
        yield {
            "filename": part["filename"], "content_type": part.get("mimeType"),
            "provider_id": body.get("attachmentId"), "data": body.get("data"), "size": body.get("size"),
        }
    for child in part.get("parts") or ():
        yield from gmail_parts(child)


def files(source):
    raw = json.loads(source["raw_payload"])
    if not isinstance(raw, dict):
        return []
    if source["source_kind"] == "gmail":
        entries = gmail_parts(raw.get("payload"))
    else:
        message = raw.get("d", raw)
        if not isinstance(message, dict):
            return []
        entries = (
            {"filename": entry["filename"], "content_type": entry.get("content_type"),
             "provider_id": entry["id"], "size": entry.get("size")}
            for entry in message.get("attachments") or ()
            if isinstance(entry, dict) and entry.get("filename") and entry.get("id")
        )
    return [
        {**entry, "index": index, "event_id": source["event_id"], "received_at": source["received_at"],
         "preview": entry["content_type"] in PREVIEW_TYPES}
        for index, entry in enumerate(entries)
    ]


def get(url, authorization=None, *, limit=MAX_BYTES):
    headers = {"User-Agent": "VoC-Flow/1.0"}
    if authorization:
        headers["Authorization"] = authorization
    with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=8) as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise DeskError(413, "ORIGINAL_ATTACHMENT_TOO_LARGE", "원본 첨부파일은 최대 10 MiB까지 열 수 있습니다.")
    return content


def gmail_content(source, file):
    data = file.get("data")
    if not data:
        credentials = gmail_reply.credentials(source, "read")
        token = gmail_access_token(credentials)
        message = quote(source["source_message_id"], safe="")
        attachment = quote(file["provider_id"], safe="")
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message}/attachments/{attachment}"
        data = json.loads(get(url, f"Bearer {token}", limit=MAX_BYTES * 2))["data"]
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def discord_content(source, file):
    channel = source["source_channel_id"] or ""
    message = source["source_message_id"]
    if not all(re.fullmatch(r"[0-9]{1,20}", value) for value in (channel, message)):
        raise ValueError("Invalid Discord route")
    token = reply_credentials(source)["bot_token"]
    route = f"https://discord.com/api/v10/channels/{channel}/messages/{message}"
    current = json.loads(get(route, f"Bot {token}", limit=1024 * 1024))
    attachment = next((entry for entry in current.get("attachments", ()) if entry["id"] == file["provider_id"]), None)
    if attachment is None:
        raise DeskError(404, "ORIGINAL_ATTACHMENT_NOT_FOUND", "원본 메시지에서 첨부파일을 찾을 수 없습니다.")
    url = attachment["url"]
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in DISCORD_CDN or not parts.path.startswith("/attachments/")):
        raise ValueError("Invalid Discord attachment address")
    return get(url)


def content(source, file):
    if isinstance(file["size"], int) and file["size"] > MAX_BYTES:
        raise DeskError(413, "ORIGINAL_ATTACHMENT_TOO_LARGE", "원본 첨부파일은 최대 10 MiB까지 열 수 있습니다.")
    try:
        body = gmail_content(source, file) if source["source_kind"] == "gmail" else discord_content(source, file)
    except (DeliveryError, KeyError, TypeError, ValueError, OSError, HTTPException):
        raise DeskError(502, "ORIGINAL_ATTACHMENT_UNAVAILABLE", "원본 첨부파일을 가져오지 못했습니다. 채널 연결과 파일 접근 권한을 확인해 주세요.") from None
    if len(body) > MAX_BYTES:
        raise DeskError(413, "ORIGINAL_ATTACHMENT_TOO_LARGE", "원본 첨부파일은 최대 10 MiB까지 열 수 있습니다.")
    return body
