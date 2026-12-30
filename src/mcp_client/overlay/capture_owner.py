"""One physical source per lease. Only an independent control role changes ownership."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path

from .events import COMPANY, GMAIL_LABEL, TEAM_DISCORD_CHANNEL, TEAM_DISCORD_GUILD


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def legacy_key(channel, mailbox=None):
    if channel == "discord":
        return digest([COMPANY, channel, TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL])
    if channel == "gmail" and mailbox:
        return digest([COMPANY, channel, mailbox.casefold(), GMAIL_LABEL])
    raise ValueError("missing legacy source")


def identity(source, history):
    from .mcp_profiles import PROVIDERS
    from .mcp_notion import view_settings, page_id
    from .mcp_gmail import validate_gmail
    from .mcp_tls import internal_url

    if source.discord_forms and source.endpoint == internal_url() and not source.token_file and not source.oauth_file:
        if history != "include":
            raise ValueError("Discord requires existing intake history")
        return legacy_key("discord")
    if source.gmail_legacy_mailbox and source.gmail_overlap_minutes > 0:
        if history != ("since" if source.gmail_since_ms else "include"):
            raise ValueError("Gmail history policy mismatch")
        validate_gmail(source)
        return legacy_key("gmail", source.gmail_legacy_mailbox)
    if source.notion_view and source.oauth_file and source.endpoint == PROVIDERS["notion"]:
        data, _ = view_settings(source)
        if history in ("include", "baseline"):
            return digest([source.company, "notion", page_id(data["view_url"])])
    raise ValueError("unapproved source or history policy")


def preflight(db, channel):
    columns = dict(db.execute("""SELECT attname,format_type(atttypid,atttypmod)
        FROM pg_attribute WHERE attrelid='voc.discord_form_intake'::regclass AND NOT attisdropped""").fetchall())
    expected = {"pending_root": "jsonb", "reply_target": "numeric(20,0)",
                "retry_after": "timestamp with time zone", "deleted": "boolean"}
    if not expected.items() <= columns.items():
        raise ValueError("missing #407 columns")
    indexes = db.execute("""SELECT count(*) FROM pg_index WHERE indisvalid AND indrelid =
        'voc.discord_form_intake'::regclass AND indexrelid IN
        ('voc.discord_pending_roots'::regclass,'voc.discord_changed_threads'::regclass)""").fetchone()
    if indexes != (2,):
        raise ValueError("missing #407 indexes")
    db.execute("""SELECT company_id,channel,connection_id,scope_id,lane,progress,status,last_success_at,updated_at
                  FROM voc.collection_audit LIMIT 0""")
    installed = db.execute("""SELECT 1 FROM pg_trigger WHERE tgrelid='voc.capture_owner'::regclass
        AND tgname='capture_transfer' AND tgenabled IN ('O','A') AND tgtype=23
        AND tgfoid=to_regprocedure('voc.check_capture_transfer()')""").fetchone()
    if not installed:
        raise PermissionError("capture transfer trigger not installed")
    tables = {"collection_audit": "SELECT INSERT UPDATE", "capture_outbox": "SELECT INSERT",
              "collector_checkpoint": "SELECT INSERT UPDATE", "capture_issue": "SELECT INSERT",
              "capture_owner": "SELECT", "mcp_stream": "SELECT INSERT UPDATE"}
    if channel == "discord":
        tables["discord_form_intake"] = "SELECT UPDATE"
        # #417's receipt trigger locks the ticket on a follow-up, even if
        # the role only inserts into capture_outbox. Check without firing it.
        db.execute("""SELECT event_id,source_company_id,source_channel_type,source_connection_id,
                      source_message_id,context_json FROM voc.bronze_message LIMIT 0""")
        db.execute("SELECT ticket_id,source_event_id,agent_state FROM public.ticket LIMIT 0 FOR UPDATE")
        db.execute("SELECT event_id FROM voc.agent_receipt LIMIT 0")
        tables["agent_receipt"] = "INSERT"
    if channel == "gmail":
        tables["bronze_message"] = "SELECT"
        tables["notion_gmail_thread"] = "SELECT"
    if channel == "notion":
        tables["notion_form_contact"] = "SELECT INSERT UPDATE"
    for table, privileges in tables.items():
        for privilege in privileges.split():
            if not db.execute("SELECT has_table_privilege(%s,%s)", ("voc." + table, privilege)).fetchone()[0]:
                raise PermissionError("missing " + table + " " + privilege)
    if db.execute("SELECT has_table_privilege('voc.capture_owner','INSERT,UPDATE,DELETE,TRUNCATE')").fetchone()[0]:
        raise PermissionError("collector cannot administer ownership")


@dataclass(frozen=True)
class Lease:
    key: str
    writer: str
    generation: int
    approved: str | None = None
    baseline: bool = False

    def check(self, db):
        # The transfer trigger waits for all transactions holding this shared lock.
        db.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,419))", (self.key,))
        row = db.execute("SELECT writer,generation,approved_config FROM voc.capture_owner WHERE source_key=%s",
                         (self.key,)).fetchone()
        if row and row[0] == "stopped":
            raise CaptureStopped("capture stopped")
        if not row or row[:2] != (self.writer, self.generation) or (self.writer == "mcp" and row[2] != self.approved):
            raise PermissionError("ownership changed")


class CaptureStopped(PermissionError):
    pass


def legacy_lease(channel, mailbox=None):
    generation = os.getenv("CAPTURE_LEGACY_GENERATION")
    if generation is not None:
        return Lease(legacy_key(channel, mailbox), "legacy", int(generation))


def bindings(sources, policy):
    channel = os.environ["MCP_CHANNEL"]
    result = {}
    keys = set()
    for s in sources:
        if s.oauth_file:
            path = Path(s.oauth_file)
            if ".." in path.parts or not path.is_relative_to(Path("/oauth") / channel):
                raise ValueError("credential outside channel mount")
        entry = policy["/".join((s.company, s.connection, s.stream))]
        if (s.provider != channel or entry["enabled"] is not True
                or not isinstance(entry["version"], str) or not entry["version"].strip()
                or type(entry["generation"]) is not int or entry["generation"] < 1):
            raise ValueError("wrong channel or disabled source")
        key = identity(s, entry["history"])
        if key in keys:
            raise ValueError("duplicate physical source")
        keys.add(key)
        settings = asdict(s)
        if settings["notion_email_path"] is None:
            settings.pop("notion_email_path")
        if not settings["gmail_since_ms"]:
            settings.pop("gmail_since_ms")  # Preserve hashes of pre-existing approvals.
        approved = digest([settings, entry["version"], entry["history"]])
        result[s.scope] = Lease(key, "mcp", int(entry["generation"]), approved, entry["history"] == "baseline")
    if len(result) != len(policy):
        raise ValueError("unexpected approval entries")
    return result
