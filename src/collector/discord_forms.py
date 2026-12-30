"""Private Discord inquiries using the normal capture and ticket pipeline."""
import asyncio
import json
from uuid import UUID

import discord
from discord import app_commands

from .events import COMPANY, DISCORD_FORM_THREAD_DELETE, make_event, status
from .spool import Checkpoint, Scope


def form_categories(raw):
    """Ordered labels and canonical category IDs supplied by the deployment."""
    try:
        values = json.loads(raw)
        if not isinstance(values, dict) or not 1 <= len(values) <= 25:
            raise ValueError()
        pairs = [(label.strip(), str(UUID(ident))) for label, ident in values.items()]
        if (any(not 1 <= len(label) <= 100 for label, _ in pairs)
                or len({label for label, _ in pairs}) != len(pairs)
                or len({ident for _, ident in pairs}) != len(pairs)):
            raise ValueError()
        return pairs
    except (AttributeError, TypeError, ValueError):
        raise ValueError("DISCORD_FORM_CATEGORIES needs category names and distinct UUIDs") from None


class Inquiry(discord.ui.Modal, title="문의 접수"):
    def __init__(self, service):
        super().__init__()
        self.service = service
        self.category = None
        if service.categories:
            self.category = discord.ui.Select(
                custom_id="inquiry_category", placeholder="문의 유형을 선택해 주세요",
                min_values=1, max_values=1, required=True,
                options=[discord.SelectOption(label=label, value=value) for label, value in service.categories],
            )
            self.add_item(discord.ui.Label(text="문의 유형", component=self.category))
        self.subject = discord.ui.TextInput(custom_id="inquiry_title", required=True, max_length=50)
        self.details = discord.ui.TextInput(
            custom_id="inquiry_body", style=discord.TextStyle.paragraph, required=True, max_length=1800,
            placeholder="어떤 문제가 있었고 무엇을 확인받고 싶은지 적어 주세요",
        )
        self.add_item(discord.ui.Label(text="제목", component=self.subject))
        self.add_item(discord.ui.Label(text="문의 내용", component=self.details))

    async def on_submit(self, interaction):
        category_id = self.category.values[0] if self.category and self.category.values else None
        await self.service.submit(interaction, self.subject.value, self.details.value, category_id)


def form_reply(guild_id, parent_id, binding, message, raw, origin, room, channel_name):
    if not binding or message.get("channel_id") != room:
        return None
    root, owner, category_id = binding
    author = message.get("author") or {}
    attachments = message.get("attachments")
    empty = not (message.get("content") or "").strip()
    if empty and not (isinstance(attachments, list) and attachments
                      and all(isinstance(item, dict) and item.get("id") for item in attachments)):
        return None
    if (author.get("id") != owner or author.get("bot") or author.get("system") or message.get("webhook_id")
            or message.get("type", 0) not in (0, 19)):
        return None
    event = make_event("discord", guild_id, message["id"], origin, raw,
                       channel_id=room, channel_name=channel_name, is_thread=True,
                       form_parent=str(parent_id), form_root=root, form_requester=owner)
    if empty:
        event["context"]["attachment_only"] = True
    if category_id:
        event["context"]["form_category_id"] = category_id
    return event


class DiscordForms:
    def __init__(self, client, store, parent_id, categories=(), *, command_name="문의접수", via_mcp=False):
        self.via_mcp = via_mcp
        self.bus = None
        self.client = client
        self.store = store
        self.parent_id = parent_id
        self.categories = categories
        self.command_name = command_name
        self.tree = None
        self.command = None
        self.parent = None
        self.guild_id = None
        self.threads = {}

    async def start(self, channel):
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("문의 폼은 Discord 텍스트 채널에서만 사용할 수 있습니다.")
        self.parent = channel
        self.guild_id = str(channel.guild.id)
        rows = await asyncio.to_thread(self.store.discord_form_threads, COMPANY, self.guild_id, str(self.parent_id))
        self.threads = {room: (root, owner, category) for room, root, owner, category in rows}
        if self.tree is None:
            self.tree = app_commands.CommandTree(self.client)

            @self.tree.command(name=self.command_name, description="문의 양식을 열어 새 티켓을 접수합니다.", guild=channel.guild)
            async def open_form(interaction: discord.Interaction):
                if not self.allowed(interaction):
                    await interaction.response.send_message("문의 접수 채널에서 실행해 주세요.", ephemeral=True)
                    return
                await interaction.response.send_modal(Inquiry(self))

            self.command = open_form
        # The team bot can have other guild commands. Update just this command.
        await self.client.http.upsert_guild_command(
            self.client.application_id, channel.guild.id, self.command.to_dict(self.tree)
        )

    def allowed(self, interaction):
        return interaction.guild_id == self.parent.guild.id and interaction.channel_id == self.parent_id

    async def paused(self):
        if getattr(self.store, "lease", None) or not hasattr(self.store, "native_enabled"):
            return False
        enabled = await asyncio.to_thread(self.store.native_enabled, COMPANY, "discord",
                                          self.guild_id, str(self.parent_id))
        return enabled is False or (enabled is True and not self.via_mcp)

    async def submit(self, interaction, title, details, category_id=None):
        title, details = title.strip(), details.strip()
        if not self.allowed(interaction) or not title or not details:
            await interaction.response.send_message("문의 접수 채널에서 제목과 문의 내용을 입력해 주세요.", ephemeral=True)
            return
        if (self.categories or category_id is not None) and category_id not in {value for _, value in self.categories}:
            await interaction.response.send_message("접수 가능한 유형이 변경되었습니다. 문의 양식을 다시 열어 주세요.", ephemeral=True)
            return
        if await self.paused():
            await interaction.response.send_message("현재 문의 접수가 중지되었습니다.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        thread = None
        recorded = False
        try:
            thread = await self.parent.create_thread(name=title,
                                                     type=discord.ChannelType.private_thread, invitable=False)
            starter = await thread.send(details, allowed_mentions=discord.AllowedMentions.none())
            raw = await self.client.http.get_message(thread.id, starter.id)
            owner = str(interaction.user.id)
            event = make_event("discord", self.guild_id, str(starter.id), "discord_history", raw,
                               channel_id=str(thread.id), channel_name=self.parent.name, is_thread=True,
                               form_parent=str(self.parent_id), form_root=str(starter.id),
                               form_requester=owner, form_requester_name=interaction.user.display_name,
                               form_title=title)
            if category_id:
                event["context"]["form_category_id"] = category_id
            if self.via_mcp:
                from .mcp_discord_forms import validate_root
                validate_root(event, str(self.client.user.id))
                await asyncio.to_thread(self.store.register_form, event)
            else:
                await asyncio.to_thread(self.store.stage_discord_form, event, str(self.parent_id),
                                        str(thread.id), owner, category_id)
            recorded = True
            self.threads[str(thread.id)] = (str(starter.id), owner, category_id)
            if self.bus:
                await self.signal()
            await thread.add_user(interaction.user)
        except Exception:
            if not recorded and thread is not None:
                try:
                    await thread.delete()
                except discord.HTTPException:
                    pass
            status("discord", "form_error", channel_id=str(self.parent_id))
            message = ("문의는 접수됐습니다. 스레드 초대에 문제가 발생했습니다."
                       if recorded else "문의 접수에 실패했습니다. 다시 시도해 주세요.")
            await interaction.followup.send(message, ephemeral=True)
            return
        await interaction.followup.send(f"문의를 접수했습니다. 추가 문의는 {thread.mention}에 남겨 주세요.", ephemeral=True)

    def followup(self, message, raw, origin, room):
        binding = self.threads.get(room)
        return form_reply(self.guild_id, self.parent_id, binding, message, raw, origin, room, self.parent.name)

    async def signal(self):
        from .mcp_discord_forms import notify
        try:
            await asyncio.wait_for(notify(self.bus), 1)
        except Exception:
            status("discord", "form_notify_failed", channel_id=str(self.parent_id))

    async def capture(self, message, raw):
        if message.get("guild_id") == self.guild_id:
            event = self.followup(message, raw, "discord_gateway", message.get("channel_id"))
            if event and await self.paused():
                return
            if event and self.via_mcp:
                await asyncio.to_thread(self.store.mark_reply, event)
                if self.bus:
                    await self.signal()
            elif event:
                await asyncio.to_thread(self.store.stage, event)

    async def capture_deletion(self, audit):
        if (audit.get("guild_id") != self.guild_id
                or audit.get("action_type") != discord.AuditLogAction.thread_delete.value):
            return
        room = audit.get("target_id")
        binding = self.threads.get(room)
        if not binding or audit.get("user_id") != binding[1]:
            return
        root, owner, _ = binding
        raw = {key: audit[key] for key in ("target_id", "user_id", "action_type")}
        event = make_event("discord", self.guild_id, f"thread-delete-{room}",
                           DISCORD_FORM_THREAD_DELETE, raw, channel_id=room,
                           form_parent=str(self.parent_id), form_root=root, form_requester=owner)
        await asyncio.to_thread(self.store.stage, event)
        self.threads.pop(room, None)

    async def recover_deletions(self):
        guild = self.parent.guild
        if not guild.me or not guild.me.guild_permissions.view_audit_log:
            return
        try:
            async for entry in guild.audit_logs(limit=100, action=discord.AuditLogAction.thread_delete):
                await self.capture_deletion({
                    "guild_id": str(guild.id), "action_type": entry.action.value,
                    "target_id": str(getattr(entry.target, "id", None)),
                    "user_id": str(entry.user_id),
                })
        except discord.HTTPException as exc:
            print(f"Discord thread deletion audit unavailable: HTTP {exc.status}", flush=True)

    async def recover(self):
        while True:
            if self.client.is_ready() and not await self.paused():
                for room, (root, _, _) in list(self.threads.items()):
                    scope = Scope(COMPANY, "discord", self.guild_id, room)
                    state = await asyncio.to_thread(self.store.initialize, scope, Checkpoint(root))
                    try:
                        while True:
                            page = await self.client.http.logs_from(int(room), 100, after=int(state.position))
                            if not page:
                                break
                            page.sort(key=lambda message: int(message["id"]))
                            advance = Checkpoint(page[-1]["id"])
                            events = [self.followup(message, message, "discord_history", room) for message in page]
                            saved = await asyncio.to_thread(self.store.save_page, scope, state,
                                                            [event for event in events if event], advance=advance,
                                                            form_parent=str(self.parent_id))
                            if not saved or len(page) < 100:
                                break
                            state = advance
                    except discord.HTTPException:
                        status("discord", "form_history_retry", channel_id=str(self.parent_id))
                status("discord", "ready", channel_id=str(self.parent_id), forms=True)
            await asyncio.sleep(15)
