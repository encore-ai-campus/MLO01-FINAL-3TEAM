"""Resolve an approved reply from server-owned account bindings only."""
import json
import os
from pathlib import Path
from uuid import UUID


SECRET_DIR = Path("/run/secrets/mcp-replies")
PROVIDERS = {"gmail": "gmail", "discord": "discord", "mcp": "notion_gmail"}


def configured_provider(channel):
    """Select before claiming, with no HTTP or secret reads under the ticket lock."""
    raw = os.environ.get("VOC_MCP_REPLY_PROVIDERS")
    if raw is None:
        return None
    enabled = {item.strip() for item in raw.split(",")}
    if not enabled.issubset(PROVIDERS.values()):
        raise ValueError("Invalid MCP reply providers")
    provider = PROVIDERS.get(channel)
    return provider if provider in enabled else None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate reply binding")
        result[key] = value
    return result


def _token(value):
    if not isinstance(value, str) or not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError("Invalid reply credential")
    return value


def _gmail_token(source, *, initial=False):
    from . import delivery, gmail_oauth, gmail_reply

    credentials = gmail_reply.credentials(source, "send") if initial else gmail_reply.prepare(source)
    gmail_oauth.send_scopes(credentials["scopes"])
    token = _token(delivery.gmail_access_token(credentials))
    profile = delivery.request_json("https://openidconnect.googleapis.com/v1/userinfo",
                                    authorization="Bearer " + token)
    if (profile.get("email_verified") is not True
            or gmail_reply.mailbox_key(profile["email"]) != credentials["mailbox"]):
        raise ValueError("Gmail account mismatch")
    return token


def initial_mailbox(source):
    from . import gmail_reply

    company = str(UUID(str(source["company_id"])))
    data = json.loads((SECRET_DIR / (company + ".json")).read_text(encoding="utf-8"), object_pairs_hook=_unique)
    account = data["notion_gmail"][source["connection_id"]]
    mailbox = gmail_reply.mailbox_key(account["mailbox"])
    recipient = source["reply_address"]
    if (source["source_kind"] != "mcp" or data["company_id"] != company
            or account["stream_id"] != source["source_channel_id"]
            or account["source_company_id"] != source["source_company_id"]
            or data["gmail"][mailbox]["source_company_id"] != source["source_company_id"]
            or recipient != source.get("submitted_email")
            or gmail_reply.mailbox_key(recipient) == mailbox):
        raise ValueError("Invalid Notion email route")
    return mailbox


def build_grant(provider, source):
    """Called after commit. No message or customer-supplied field selects a token path."""
    from collector.mcp_client import REPLY_TOOLS
    from collector.mcp_reply import GmailInitialGrant, ReplyGrant

    company = str(UUID(str(source["company_id"])))
    connection = source["connection_id"]
    if provider == "notion_gmail":
        mailbox = initial_mailbox(source)
        if mailbox != source["gmail_mailbox"]:
            raise ValueError("Gmail sender changed")
        token = _gmail_token(dict(source_kind="gmail", company_id=company, connection_id=mailbox), initial=True)
        return GmailInitialGrant(company, provider, mailbox, "https://gmailmcp.googleapis.com/mcp/v1",
                                 REPLY_TOOLS[provider], token, source["reply_address"], str(source["ticket_id"]),
                                 str(source["source_event_id"]))
    if provider != PROVIDERS[source["source_kind"]]:
        raise ValueError("Reply channel mismatch")
    path = SECRET_DIR / (company + ".json")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    account = data[provider][connection]
    if data["company_id"] != company or account["source_company_id"] != source["source_company_id"]:
        raise ValueError("Reply tenant mismatch")
    common = dict(company=company, provider=provider, connection=connection, allowed_tool=REPLY_TOOLS[provider])
    if provider == "gmail":
        # #374 projects the original mailbox, not the collection client's alias.
        return ReplyGrant(**common, endpoint="https://gmailmcp.googleapis.com/mcp/v1", token=_gmail_token(source))
    if provider == "discord":
        if (not source["team_discord_ticket"] or not source["matches_form_thread"]
                or account["parent_id"] != source["intake_channel_id"]):
            raise ValueError("Discord parent mismatch")
        return ReplyGrant(**common, endpoint=account["endpoint"], token=_token(account["token"]))
    raise ValueError("Unsupported reply provider")
