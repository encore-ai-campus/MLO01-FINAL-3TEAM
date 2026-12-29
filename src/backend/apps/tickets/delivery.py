import base64
import json
import math
import os
import re
from email import policy
from email.message import EmailMessage
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

from . import gmail_reply


TEAM_DISCORD_TOKEN = Path('/run/secrets/discord_token')


class DeliveryError(Exception):
    def __init__(self, status, *, http_status=None, retry_after=0):
        self.status = status
        self.retry_after = retry_after
        self.http_status = http_status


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
