import base64
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

from asgiref.sync import async_to_sync

from . import gmail_reply


TEAM_DISCORD_TOKEN = Path('/run/secrets/discord_token')


class DeliveryError(Exception):
    def __init__(self, status, *, http_status=None, retry_after=0, provider_message_id=None):
        self.status = status
        self.retry_after = retry_after
        self.http_status = http_status
        self.provider_message_id = provider_message_id


@dataclass(frozen=True)
class ReplyResult:
    status: str
    provider_message_id: str | None = None
    provider_thread_id: str | None = None


def dispatch_reply(message, source, files, *, grant):
    """Dispatch the claimed route exactly once. No alternate channel on errors."""
    route = message["delivery_route"]
    message_id, body = message["ticket_message_id"], message["body"]
    if message["delivery_status"] != "sending" or message["provider_message_id"] is not None:
        raise ValueError("Expected a pending reply")
    try:
        if route == "notion_gmail_send":
            from collector.mcp_reply import GmailInitialGrant, gmail_initial
            if (source["source_kind"] != "mcp" or not isinstance(grant, GmailInitialGrant)
                    or grant.recipient != source["reply_address"] or message["ticket_id"] != source["ticket_id"]):
                return ReplyResult("failed")
            external, thread = _mcp_reply(gmail_initial, grant, dict(source, connection_id=source["gmail_mailbox"]),
                                          ticket_id=str(source["ticket_id"]), event_id=str(source["source_event_id"]),
                                          body=body, files=files)
            return ReplyResult("sent", external, thread)
        elif route == "discord_mcp":
            external = send_discord_mcp_reply(grant, source, message_id)
        elif route == "gmail_mcp":
            external = send_gmail_mcp_reply(grant, source, body, files=files)
        elif (route in ("gmail_direct", "discord_direct") and grant is None
              and route == source["source_kind"] + "_direct"):
            if route == "gmail_direct":
                source = dict(source, outbound_id=message_id)
            external = send_reply(source, body, files=files) if files else send_reply(source, body)
        else:
            return ReplyResult("failed")
    except DeliveryError as error:
        if error.status == "failed" and error.provider_message_id is None:
            return ReplyResult("failed")
        return ReplyResult("unknown", error.provider_message_id)
    except Exception as error:
        # An unexpected transport failure is not proof that no write occurred.
        logging.getLogger(__name__).warning("Unconfirmed reply %s via %s (%s)", message_id, route, type(error).__name__)
        return ReplyResult("unknown")
    if not isinstance(external, str) or not external.strip() or "\x00" in external:
        return ReplyResult("unknown")
    return ReplyResult("sent", external, source["source_conversation_id"] if route == "gmail_mcp" else None)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url, data=None, content_type=None, authorization=None, *, method=None, expect_list=False):
    headers = {'User-Agent': 'VoC-Flow/1.0'}
    if content_type:
        headers['Content-Type'] = content_type
    if authorization:
        headers['Authorization'] = authorization
    try:
        with build_opener(NoRedirect()).open(Request(url, data, headers, method=method), timeout=10) as response:
            result = json.load(response)
            if not isinstance(result, list if expect_list else dict):
                raise DeliveryError('unknown')
            return result
    except HTTPError as exc:
        rejected = 400 <= exc.code < 500 and exc.code != 408
        delay = 0
        if exc.code == 429:
            try:
                delay = math.ceil(float((exc.headers or {}).get('Retry-After', 0)))
            except (ValueError, OverflowError):
                pass
        raise DeliveryError('failed' if rejected else 'unknown', http_status=exc.code, retry_after=delay) from None
    except (URLError, OSError, ValueError, HTTPException):
        raise DeliveryError('unknown') from None


def discord_payload(payload, files):
    if not files:
        return json.dumps(payload).encode(), 'application/json'
    boundary = uuid4().hex
    payload["attachments"] = [{"id": index, "filename": file["filename"]} for index, file in enumerate(files)]
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
        'Content-Type: application/json\r\n\r\n'.encode() + json.dumps(payload).encode() + b'\r\n',
    ]
    for index, file in enumerate(files):
        header = (f'--{boundary}\r\nContent-Disposition: form-data; name="files[{index}]"; filename="file-{index}"\r\n'
                  f'Content-Type: {file["content_type"]}\r\n\r\n')
        parts.append(header.encode() + file["content"] + b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def reply_credentials(source):
    return json.loads(os.getenv('TASK3_REPLY_CONNECTIONS') or '{}')[
        str(source['company_id'])][source['source_kind']][source['connection_id']]


def gmail_access_token(credentials):
    result = request_json(
        'https://oauth2.googleapis.com/token',
        urlencode({'grant_type': 'refresh_token', 'client_id': credentials['client_id'],
                   'client_secret': credentials['client_secret'],
                   'refresh_token': credentials['refresh_token']}).encode(),
        'application/x-www-form-urlencoded',
    )
    if 'scope' in result:
        gmail_reply.check_scopes(result['scope'], credentials['purpose'])
    token = result['access_token']
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Invalid Google token response")
    return token


def discord_bot_token(source):
    try:
        credentials = reply_credentials(source)
    except KeyError:
        credentials = None
    if credentials is not None:
        token = credentials['bot_token']
    elif (source.get('team_discord_route') and source.get('matches_form_thread')
          and source['source_company_id'] == os.environ.get('VOC_DISCORD_REPLY_SOURCE_COMPANY')
          and source['intake_channel_id'] == os.environ.get('VOC_DISCORD_REPLY_PARENT_ID')):
        token = TEAM_DISCORD_TOKEN.read_text(encoding='utf-8').strip()
    else:
        raise DeliveryError('failed')
    if not isinstance(token, str) or not token.strip():
        raise DeliveryError('failed')
    return token.strip()


def _mcp_reply(operation, grant, source, **kwargs):
    from collector.mcp_client import MCPContractError
    from collector.mcp_reply import ReplyOutcomeUnknown

    try:
        return async_to_sync(operation)(
            grant, company=str(source["company_id"]), connection=source["connection_id"],
            **kwargs,
        )
    except ReplyOutcomeUnknown as error:
        raise DeliveryError("unknown", provider_message_id=error.provider_message_id) from None
    except MCPContractError:
        raise DeliveryError("failed") from None


def send_discord_mcp_reply(grant, source, ticket_message_id):
    from collector.mcp_reply import discord_reply

    if (source["source_kind"] != "discord" or not source.get("team_discord_ticket")
            or not source.get("matches_form_thread")
            or source["source_channel_id"] != source["source_conversation_id"]):
        raise DeliveryError("failed")
    return _mcp_reply(discord_reply, grant, source, source_company=source["source_company_id"],
                      parent_id=source["intake_channel_id"], thread_id=source["source_channel_id"],
                      requester_id=source["reply_address"], message_id=source["source_message_id"],
                      ticket_message_id=ticket_message_id)


def send_gmail_mcp_reply(grant, source, body, *, files=()):
    """Use only the pinned customer inquiry. Never retry through the direct API."""
    from collector.mcp_reply import gmail_reply as reply

    if source["source_kind"] != "gmail":
        raise DeliveryError("failed")
    return _mcp_reply(reply, grant, source, message_id=source["source_message_id"],
                      thread_id=source["source_conversation_id"], body=body, files=files)


def send_reply(source, body, *, files=(), link_notice=False):
    kind = source['source_kind']
    try:
        if kind == 'gmail':
            credentials = gmail_reply.prepare(source, notice=link_notice)
            mailbox = source['connection_id']
            address = source['reply_address']
            message_id = source['rfc_message_id']
            message = EmailMessage(policy=policy.SMTP)
            message['From'] = mailbox
            message['To'] = address
            message['Subject'] = source['original_subject']
            message['In-Reply-To'] = message_id
            message['References'] = source['references']
            message['Message-ID'] = f"<ticats.{UUID(str(source['outbound_id'])).hex}@{mailbox.rsplit('@', 1)[1]}>"
            message.set_content(body)
            for file in files:
                maintype, subtype = file["content_type"].split("/", 1)
                message.add_attachment(file["content"], maintype, subtype, filename=file["filename"])
            token = gmail_access_token(credentials)
            url = 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send'
            payload = {'threadId': source['source_conversation_id'],
                       'raw': base64.urlsafe_b64encode(message.as_bytes()).decode()}
            authorization = f'Bearer {token}'
        elif kind == 'discord':
            channel = source['source_channel_id']
            message_id = source['source_message_id']
            if not all(re.fullmatch(r'[0-9]{1,20}', value) for value in (channel, message_id)):
                raise DeliveryError('failed')
            url = f'https://discord.com/api/v10/channels/{channel}/messages'
            payload = {'content': body, 'allowed_mentions': {'parse': [], 'replied_user': False},
                       'message_reference': {'message_id': message_id, 'fail_if_not_exists': True}}
            authorization = f'Bot {discord_bot_token(source)}'
            if source.get('team_discord_route'):
                # A failed lookup is safe to retry: no reply has been posted yet.
                thread = request_json(f'https://discord.com/api/v10/channels/{channel}', authorization=authorization)
                if (thread.get('type') != 12 or thread.get('id') != channel
                        or thread.get('guild_id') != source['connection_id']
                        or thread.get('parent_id') != source['intake_channel_id']):
                    raise DeliveryError('failed')
        else:
            raise DeliveryError('failed')
    except (AttributeError, KeyError, OSError, TypeError, ValueError, DeliveryError):
        raise DeliveryError('failed') from None

    data, content_type = (json.dumps(payload).encode(), 'application/json') if kind == 'gmail' else discord_payload(payload, files)
    result = request_json(url, data, content_type, authorization)
    if not isinstance(result.get('id'), str) or not result['id'].strip():
        raise DeliveryError('unknown')
    if source.get('team_discord_route') and result.get('channel_id') != source['source_channel_id']:
        raise DeliveryError('unknown')
    if kind == 'gmail' and result.get('threadId') != source['source_conversation_id']:
        raise DeliveryError('unknown')
    return result['id']
