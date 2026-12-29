"""Offline regressions for durable handoff, provider recovery and collection scope."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from collector import pipeline, postgres_queue, silver, sources
from collector.discord_forms import Inquiry
from collector.events import (
    COMPANY, TEAM_DISCORD_CHANNEL, TEAM_DISCORD_GUILD, archive_path, atomic_json, make_event,
)
from collector.sqlite_spool import CaptureStore, Checkpoint, Scope


class QueueLatencyTests(unittest.TestCase):
    event_id = "fdb3bb4f-09a8-4bde-9839-7e712893c0af"

    def auto_row(self):
        return dict(event_id=self.event_id, body_version=1, queue_attempts=1, queue_save_failures=0,
                    verified_message_kind=None, auto_customer_confirmed_at=None,
                    published_at="1", queue_claimed_at="2", queue_result_at="3",
                    queue_result=dict(channel="discord", message_kind="unknown", body_version=1,
                                      body_text="문의", source_conversation_id="root"))

    def test_automatic_confirmation_requires_new_unmodified_discord_request(self):
        cn = MagicMock()
        for changes in (dict(body_version=2), dict(queue_attempts=2), dict(queue_save_failures=1),
                        dict(verified_message_kind="other"), dict(auto_customer_confirmed_at="previous"),
                        dict(queue_result_at=None), dict(published_at=None)):
            self.assertFalse(postgres_queue.finish_auto_confirmation(cn, {**self.auto_row(), **changes}))
        for changes in (dict(channel="gmail"), dict(channel="mcp"), dict(message_kind="staff_reply"),
                        dict(message_kind="other"), dict(body_version=2)):
            row = self.auto_row()
            row["queue_result"].update(changes)
            self.assertFalse(postgres_queue.finish_auto_confirmation(cn, row))
        with patch.dict(os.environ, VOC_DISCORD_SINGLE_PASS="0"):
            self.assertFalse(postgres_queue.finish_auto_confirmation(cn, self.auto_row()))
        cn.execute.assert_not_called()

    @patch.dict(os.environ, VOC_DISCORD_SINGLE_PASS="1")
    def test_single_pass_reverts_partial_projection_at_savepoint(self):
        for count in (0, 1):
            cn = MagicMock()
            promoted = Mock()
            promoted.fetchone.return_value = {"auto_customer_confirmed_at": "now"}
            cn.execute.side_effect = [promoted, Mock(rowcount=count)]
            self.assertEqual(postgres_queue.finish_auto_confirmation(cn, self.auto_row()), bool(count))
            exc = cn.transaction.return_value.__exit__.call_args.args[0]
            self.assertIs(exc, None if count else silver.SilverError)

    def test_idle_poll_range(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(postgres_queue.idle_seconds(), 0.5)
            for value in ("100", "250", "5000"):
                os.environ["VOC_DB_POLL_MS"] = value
                self.assertEqual(postgres_queue.idle_seconds(), int(value) / 1000)
            for value in ("", "0", "99", "-1", "5001", "100ms", "1.0"):
                os.environ["VOC_DB_POLL_MS"] = value
                with self.assertRaises(ValueError):
                    postgres_queue.idle_seconds()

    def test_silver_replay_and_final_save_have_separate_timings(self):
        cn = MagicMock()
        row = dict(event_id=self.event_id,
                   queue_result={"event_id": self.event_id, "body": "sensitive"},
                   flink_claim_ms=100, flink_work_ms=12.3, wait_ms=402)
        cn.execute.return_value.fetchone.return_value = row
        for changed, outcome in [(0, "requeued"), (1, "stored")]:
            cn.execute.return_value.rowcount = changed
            with (patch.object(postgres_queue, "store_silver"),
                  patch.object(postgres_queue.time, "perf_counter", side_effect=[10, 10.125]),
                  patch("builtins.print") as log):
                self.assertTrue(postgres_queue.save_one(cn))
                log.assert_called_once_with(
                    f"pipeline trace_id={self.event_id} stage=silver outcome={outcome}",
                    "flink_claim_ms=100.000", "flink_work_ms=12.300", "wait_ms=402.000",
                    "process_ms=125.000", flush=True)

    def test_bronze_normalizes_trace_id_without_dumping_payload(self):
        cn = MagicMock()
        event = {"event_id": self.event_id.upper(), "raw": "sensitive"}
        cn.execute.return_value.fetchone.return_value = dict(
            event_id=event["event_id"], envelope=json.dumps(event), wait_ms=110)
        with (patch.object(postgres_queue, "record_bronze"),
              patch.object(postgres_queue, "archive_path"),
              patch.object(postgres_queue, "atomic_json"),
              patch("builtins.print") as log):
            self.assertTrue(postgres_queue.ingest_one(cn, None))
            self.assertEqual(log.call_args.args[0], f"pipeline trace_id={self.event_id} stage=bronze outcome=stored")
            self.assertNotIn("sensitive", str(log.call_args))

    def test_invalid_capture_cannot_inject_log_message(self):
        cn = MagicMock()
        cn.execute.return_value.fetchone.return_value = dict(
            event_id="sensitive", envelope="malformed", wait_ms=11)
        with patch("builtins.print") as log:
            self.assertTrue(postgres_queue.ingest_one(cn, None))
            self.assertEqual(log.call_args.args[0], "pipeline trace_id=invalid stage=bronze outcome=invalid")
            self.assertNotIn("sensitive", str(log.call_args))

    def test_idle_polls_and_uncommitted_work_are_silent(self):
        cn = MagicMock()
        cn.execute.return_value.fetchone.return_value = None
        with patch("builtins.print") as log:
            self.assertFalse(postgres_queue.ingest_one(cn, None))
            self.assertFalse(postgres_queue.save_one(cn))
            cn.execute.return_value.fetchone.return_value = dict(
                event_id=self.event_id, queue_result={"event_id": self.event_id})
            with patch.object(postgres_queue, "store_silver", side_effect=RuntimeError):
                with self.assertRaises(RuntimeError):
                    postgres_queue.save_one(cn)
            log.assert_not_called()


class CollectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = CaptureStore(self.root)
        self.scope = Scope(COMPANY, "discord", "3003", "11")
        self.gmail = Scope(COMPANY, "gmail", "demo-mailbox", "Label_test")

    def message(self, ident):
        return {"id": str(ident), "channel_id": "11", "type": 0,
                "author": {"id": "2002"}, "content": "일반 문의"}

    def discord_event(self, ident):
        raw = {"op": 0, "t": "MESSAGE_CREATE", "d": self.message(ident)}
        return sources.discord_event(raw["d"], raw, "discord_gateway", self.scope, False)

    def test_signed_bridge_form_preserves_customer_and_rejects_impersonation(self):
        def root():
            return dict(channel="discord", origin="discord_form_bridge", connection_id=TEAM_DISCORD_GUILD,
                        verified_message_kind="customer_inquiry",
                        raw=dict(self.message(1001), guild_id=TEAM_DISCORD_GUILD,
                                 author={"id": "2002", "bot": False}),
                        context=dict(is_thread=True, form_parent=TEAM_DISCORD_CHANNEL,
                                     form_root="1001", form_requester="2002",
                                     form_requester_name="테스트", form_title="배송 문의"))

        record = {"source_message_id": "1001"}
        self.assertEqual(silver.current_kind(root(), record), "customer_inquiry")
        self.assertEqual((record["sender_ref"], record["sender_display_name"]), ("2002", "테스트"))
        for path, invalid in [
            ("origin", "discord_history"), ("connection_id", "123"),
            ("verified_message_kind", None), ("context.form_parent", "321"),
            ("raw.author.id", "3003"), ("raw.author.bot", True),
            ("raw.author.system", True), ("raw.webhook_id", "22"), ("raw.type", 19),
        ]:
            with self.subTest(field=path):
                event = target = root()
                *keys, field = path.split(".")
                for key in keys:
                    target = target[key]
                target[field] = invalid
                with self.assertRaises(silver.SilverError):
                    silver.current_kind(event, {"source_message_id": "1001"})
        # Follow-ups from the original requester are normal user messages.
        self.assertEqual(silver.current_kind(root(), {"source_message_id": "1002"}), "customer_inquiry")

    def test_form_category_configuration_and_followup_scope(self):
        shipping = "11111111-1111-4111-8111-111111111111"
        payment = "22222222-2222-4222-8222-222222222222"
        options = sources.form_categories(json.dumps({"배송": shipping, "결제": payment}))
        self.assertEqual(options, [("배송", shipping), ("결제", payment)])
        for raw in ("", "[]", '{"배송":"배송"}', json.dumps({"배송": shipping, "결제": shipping})):
            with self.assertRaises(ValueError):
                sources.form_categories(raw)
        form = make_event("discord", "3003", "1001", "discord_history", self.message(1001))
        self.store.stage_discord_form(form, "10", "11", "2002", shipping)
        self.assertEqual(self.store.discord_form_threads(COMPANY, "3003", "10"), [("11", "1001", "2002", shipping)])
        self.assertEqual(self.store.discord_form_threads(COMPANY, "3004", "10"), [])
        service = sources.DiscordForms(None, self.store, 10, options)

        async def inspect_modal():
            modal = Inquiry(service)
            self.assertEqual([item.text for item in modal.children], ["문의 유형", "제목", "문의 내용", "첨부파일"])
            self.assertEqual([(item.label, item.value) for item in modal.category.options], options)
            self.assertTrue(modal.category.required and modal.subject.required)
            self.assertFalse(modal.details.required or modal.files.required)
            self.assertEqual((modal.category.min_values, modal.category.max_values), (1, 1))

        asyncio.run(inspect_modal())
        service.parent = Mock()
        service.parent.name = "문의접수"
        service.guild_id = "3003"
        service.threads = {"11": ("1001", "2002", shipping)}
        message = self.message(1002)
        event = service.followup(message, message, "discord_history", "11")
        self.assertEqual(event["context"]["form_category_id"], shipping)
        self.assertIsNone(service.followup(message, message, "discord_history", "12"))
        self.assertIsNone(service.followup(dict(message, author={"id": "2099"}), message, "discord_history", "11"))

    def test_attachment_only_followup(self):
        form = sources.DiscordForms(None, self.store, 10)
        form.guild_id = "3003"
        form.parent = Mock()
        form.threads = {"11": ("1001", "2002", None)}
        msg = dict(self.message(1002), content="   ", attachments=[{"id": "55"}])
        for extra in ({"attachments": []}, {"author": {"id": "2003"}},
                      {"author": {"id": "2002", "bot": True}}, {"webhook_id": "42"}):
            self.assertIsNone(form.followup(msg | extra, msg, "discord_history", "11"))
        event = form.followup(msg, msg, "discord_history", "11")
        self.assertTrue(event["context"]["attachment_only"])
        self.assertEqual(event["raw"]["content"], "   ")
        mixed = msg | {"content": "본문"}
        self.assertNotIn("attachment_only", form.followup(mixed, mixed, "discord_history", "11")["context"])

    def test_attachment_only_modal(self):
        raw = dict(self.message(1001), author={"id": "9", "bot": True}, content="", attachments=[{"id": "55"}])
        client = Mock()
        client.http.get_message = AsyncMock(return_value=raw)
        form = sources.DiscordForms(client, self.store, 10)
        form.guild_id = "3003"
        thread = Mock(id=11, send=AsyncMock(return_value=Mock(id=1001)), add_user=AsyncMock())
        form.parent = Mock(create_thread=AsyncMock(return_value=thread))
        form.parent.guild.id = 3003
        form.parent.name = "접수"
        interaction = Mock(guild_id=3003, channel_id=10, user=Mock(id=2002, display_name="문의자"),
                           response=AsyncMock(), followup=AsyncMock())
        asyncio.run(form.submit(interaction, "제목", ""))
        thread.send.assert_not_awaited()
        file = Mock()
        asyncio.run(form.submit(interaction, "제목", "", attachments=[Mock(to_file=AsyncMock(return_value=file))]))
        self.assertTrue(self.store.pending()["context"]["attachment_only"])
        self.assertEqual(thread.send.await_args.kwargs["files"], [file])
        file.close.assert_called_once()

    def test_team_form_scope_and_category_resolution(self):
        parent = int(TEAM_DISCORD_CHANNEL)
        guild = int(TEAM_DISCORD_GUILD)
        form = sources.DiscordForms(None, self.store, parent,
                                    command_name="문의하기")
        form.parent = Mock()
        form.parent.guild.id = guild
        self.assertTrue(form.allowed(Mock(guild_id=guild, channel_id=parent)))
        self.assertFalse(form.allowed(Mock(guild_id=guild, channel_id=parent + 1)))
        self.assertFalse(form.allowed(Mock(guild_id=guild + 1, channel_id=parent)))
        cn = Mock()
        for label, ident in (("배송", "11111111-1111-4111-8111-111111111111"),
                             ("결제", "22222222-2222-4222-8222-222222222222")):
            form_event = make_event("discord", TEAM_DISCORD_GUILD, "100", "discord_history", {},
                                    form_parent=TEAM_DISCORD_CHANNEL, form_category_id=label)
            cn.execute.return_value.fetchall.return_value = [{"identifier": ident}]
            self.assertEqual(pipeline.resolve_team_form_category(cn, form_event)["form_category_id"], ident)
            self.assertEqual(cn.execute.call_args.args[1], (COMPANY, TEAM_DISCORD_GUILD, TEAM_DISCORD_CHANNEL, label))
            cn.execute.return_value.fetchall.return_value = [{"identifier": ident}, {"identifier": ident}]
            self.assertEqual(pipeline.resolve_team_form_category(cn, form_event)["form_category_id"], label)
        cn.reset_mock()
        normal_event = self.discord_event(101)
        self.assertEqual(pipeline.resolve_team_form_category(cn, normal_event), normal_event["context"])
        cn.execute.assert_not_called()

    def test_mcp_private_form_replies_keep_native_identity(self):
        from mcp import Client
        from mcp.server.subscriptions import InMemorySubscriptionBus
        from .mcp_discord_forms import create_form_server, notify, URI
        from .mcp_source import read_sources, sync_source
        from .mcp_client import MCPContractError
        from dataclasses import replace
        from .spool import Scope as NativeScope

        source, = read_sources(Path(__file__).with_name("mcp-discord-forms.example.json"))
        with self.assertRaises(MCPContractError):
            replace(source, company="unrelated")
        with self.assertRaises(MCPContractError):
            replace(source, endpoint="https://example.com")
        parent, guild = int(TEAM_DISCORD_CHANNEL), int(TEAM_DISCORD_GUILD)
        scope = NativeScope(COMPANY, "discord", str(guild), "11")
        form = sources.DiscordForms(Mock(), self.store, parent, command_name="문의하기")
        form.guild_id = str(guild)
        form.parent = Mock()
        form.parent.name = "문의"
        form.parent.guild.id = guild
        thread = Mock(id=11, send=AsyncMock(return_value=Mock(id=1001)), add_user=AsyncMock())
        form.parent.create_thread = AsyncMock(return_value=thread)
        form.client.http.get_message = AsyncMock(return_value=dict(self.message(1001), author={"bot": True}))
        interaction = Mock(guild_id=guild, channel_id=parent, user=Mock(id=2002, display_name="고객"),
                           response=AsyncMock(), followup=AsyncMock())
        rows = [self.message(1002), dict(self.message(1003), author={"id": "999"}),
                dict(self.message(1004), author={"id": "2002", "bot": True}),
                dict(self.message(1005), webhook_id="123")]

        async def history(room, limit, after):
            self.assertEqual(room, 11)
            return [m for m in rows if int(m["id"]) > after][:limit]

        form.client.http.logs_from = AsyncMock(side_effect=history)

        async def check():
            await form.submit(interaction, "제목", "첫 문의")
            self.assertEqual(form.parent.create_thread.await_args.kwargs["type"],
                             sources.discord.ChannelType.private_thread)
            thread.add_user.assert_awaited_once_with(interaction.user)
            root = self.store.pending()
            self.assertEqual(root["context"]["form_requester"], "2002")
            self.store.published(root["event_id"])
            bus = InMemorySubscriptionBus()
            async with Client(create_form_server(form, bus)) as client:
                async with client.listen(resource_subscriptions=[URI]) as notifications:
                    await notify(bus)
                    event = await asyncio.wait_for(anext(aiter(notifications)), 2)
                    self.assertEqual(event.uri, URI)
                denied = await client.call_tool(source.tool, {"thread_id": "12", "cursor": "1001"})
                self.assertTrue(denied.is_error)
                form.client.http.logs_from.assert_not_awaited()
                self.assertEqual(await sync_source(source, self.store, client), 1)
                reply = self.store.pending()
                expected = form.followup(rows[0], rows[0], "discord_history", "11")
                for name in ("channel", "event_id", "connection_id", "source_message_id", "context", "raw"):
                    self.assertEqual(reply[name], expected[name])
                self.assertEqual(reply["context"]["form_root"], "1001")
                self.assertEqual(self.store.checkpoint(scope).position, "1005")
                self.assertEqual(await sync_source(source, self.store, client), 0)
                rows.append(dict(self.message(1006), channel_id="12"))
                with self.assertRaises(MCPContractError):
                    await sync_source(source, self.store, client)
                self.assertEqual(self.store.checkpoint(scope).position, "1005")
                rows.pop()
                rows.extend(self.message(i) for i in range(1006, 1107))
                self.assertEqual(await sync_source(source, self.store, client), 101)
                self.assertEqual(self.store.checkpoint(scope).position, "1106")
        asyncio.run(check())

    def test_native_form_captures_only_title_and_body(self):
        client = Mock()
        raw = dict(self.message(1001), author={"id": "9", "bot": True}, content="문의 본문")
        client.http.get_message = AsyncMock(return_value=raw)
        form = sources.DiscordForms(client, self.store, 10, command_name="문의하기")
        form.guild_id = "3003"
        thread = Mock(id=11, send=AsyncMock(return_value=Mock(id=1001)), add_user=AsyncMock())
        form.parent = Mock(create_thread=AsyncMock(return_value=thread))
        form.parent.guild.id = 3003
        form.parent.name = "접수"
        interaction = Mock(id=42, guild_id=3003, channel_id=10, user=Mock(id=2002, display_name="문의자"),
                           response=AsyncMock(), followup=AsyncMock())

        async def submit():
            modal = Inquiry(form)
            self.assertEqual([item.text for item in modal.children], ["제목", "문의 내용", "첨부파일"])
            self.assertTrue(modal.subject.required and not modal.details.required)
            modal.subject._refresh_state(interaction, {"value": "  배송 문의 #123! "})
            modal.details._refresh_state(interaction, {"value": "  문의 본문 "})
            await modal.on_submit(interaction)

        asyncio.run(submit())
        self.assertEqual(form.parent.create_thread.await_args.kwargs["name"], "배송 문의 #123!")
        thread.send.assert_awaited_once()
        self.assertEqual(thread.send.await_args.args, ("문의 본문",))
        event = self.store.pending()
        self.assertEqual(event["context"]["form_title"], "배송 문의 #123!")
        self.assertNotIn("form_category_id", event["context"])
        event["verified_message_kind"] = "customer_inquiry"
        record = {"source_message_id": "1001"}
        self.assertEqual(silver.current_kind(event, record), "customer_inquiry")
        self.assertEqual(record["sender_ref"], "2002")
        self.assertEqual(self.store.discord_form_threads(COMPANY, "3003", "10"), [("11", "1001", "2002", None)])
        reply = self.message(1002)
        context = form.followup(reply, reply, "discord_history", "11")["context"]
        self.assertNotIn("form_category_id", context)
        self.assertEqual(context["form_root"], "1001")
        self.assertIsNone(form.followup(dict(reply, author={"id": "999"}), reply, "discord_history", "11"))

    def test_team_gateway_and_restart_ignore_parent_history(self):
        parent = int(TEAM_DISCORD_CHANNEL)
        guild = int(TEAM_DISCORD_GUILD)
        root = make_event("discord", TEAM_DISCORD_GUILD, "1000", "discord_history", {})
        self.store.stage_discord_form(root, TEAM_DISCORD_CHANNEL, "11", "2002", "배송")
        self.store.published(root["event_id"])
        client = MagicMock()
        client.close = AsyncMock()
        client.event.side_effect = lambda handler: setattr(client, handler.__name__, handler) or handler
        channel = MagicMock(spec=sources.discord.TextChannel)
        channel.guild.id = guild
        channel.guild.me.guild_permissions.view_audit_log = False
        channel.name = "문의"
        client.get_channel.return_value = channel
        client.http.logs_from = AsyncMock(return_value=[])
        client.http.upsert_guild_command = AsyncMock()
        tree = MagicMock()

        async def start(token):
            def frame(room, ident, author="2002"):
                return {"op": 0, "t": "MESSAGE_CREATE", "d": dict(self.message(ident), guild_id=str(guild),
                        channel_id=room, author={"id": author})}
            await client.on_socket_raw_receive(frame(str(parent), 1))
            await client.on_ready()
            # Let form registration restore the durable thread bindings and start thread history.
            for _ in range(100):
                if client.http.logs_from.await_count:
                    break
                await asyncio.sleep(0.002)
            open_form = tree.command.return_value.call_args.args[0]
            interaction = Mock(guild_id=guild, channel_id=parent, response=AsyncMock())
            await open_form(interaction)
            modal = interaction.response.send_modal.await_args.args[0]
            self.assertEqual([field.text for field in modal.children], ["제목", "문의 내용", "첨부파일"])
            await client.on_socket_raw_receive(frame(str(parent), 2))
            await client.on_socket_raw_receive(frame("12", 3))
            await client.on_socket_raw_receive(frame("11", 4, "other"))
            await client.on_socket_raw_receive(frame("11", 1001))
            audit = {"guild_id": str(guild), "target_id": "11", "action_type": 112}
            for actor in ("999", "2002", "2002"):
                await client.on_socket_raw_receive({"op": 0, "t": "GUILD_AUDIT_LOG_ENTRY_CREATE",
                                                    "d": {**audit, "user_id": actor}})

        client.start = start
        with (patch.object(sources, "DISCORD_CHANNEL", str(parent)), patch.object(sources, "ROOT", self.root),
              patch.object(sources, "CaptureStore", side_effect=CaptureStore),
              patch.object(sources.Path, "read_text", return_value="test-token"),
              patch.object(sources.discord, "Client", return_value=client),
              patch("collector.discord_forms.app_commands.CommandTree", return_value=tree),
              patch.object(sources, "status"), patch("collector.discord_forms.status"),
              patch.dict(os.environ, {"DISCORD_FORM_INTAKE": "0", "DISCORD_FORM_BRIDGE": "0",
                                      "DISCORD_FORM_CATEGORIES": '{"테스트 유형":"11111111-1111-4111-8111-111111111111"}'})):
            asyncio.run(sources.run_discord())
        tree.command.assert_called_once()
        self.assertEqual(tree.command.call_args.kwargs["name"], "문의하기")
        self.assertEqual([call.args[0] for call in client.http.logs_from.await_args_list], [11])
        pending = self.store.pending()
        self.assertEqual(pending["source_message_id"], "1001")
        self.store.published(pending["event_id"])
        deletion = self.store.pending()
        self.assertEqual(deletion["source_message_id"], "thread-delete-11")
        self.assertEqual(deletion["context"]["form_root"], "1000")
        self.assertEqual(deletion["raw"], {"target_id": "11", "user_id": "2002", "action_type": 112})
        cn = Mock()
        cn.execute.return_value.rowcount = 1
        self.assertTrue(pipeline.store_bronze(cn, "voc.raw.discord", deletion))
        cn.execute.assert_called_once()
        self.assertNotIn("standardize_outbox", cn.execute.call_args.args[0])
        self.store.published(deletion["event_id"])
        self.assertIsNone(self.store.pending())

    def test_recovers_customer_deletions_from_recent_audit_log(self):
        service = sources.DiscordForms(None, self.store, 10)
        service.guild_id = "3003"
        service.threads = {"11": ("1001", "2002", None), "12": ("1002", "2002", None)}
        service.parent = Mock()
        guild = service.parent.guild
        guild.id = 3003
        guild.me.guild_permissions.view_audit_log = True
        action = sources.discord.AuditLogAction.thread_delete

        async def entries():
            yield Mock(action=action, target=Mock(id=11), user_id=999)
            yield Mock(action=action, target=Mock(id=12), user_id=2002)

        guild.audit_logs.return_value = entries()
        asyncio.run(service.recover_deletions())
        guild.audit_logs.assert_called_once_with(limit=100, action=action)
        self.assertEqual(self.store.pending()["source_message_id"], "thread-delete-12")
        self.assertEqual(set(service.threads), {"11"})

    def test_restart_excludes_only_durably_deleted_form_threads(self):
        guild_id = "3003"
        parent_id = "10"
        bindings = {}
        for room, root in (("11", "1001"), ("12", "1002"), ("13", "1003"),
                           ("14", "1004"), ("15", "1005"), ("16", "1006")):
            event = make_event("discord", guild_id, root, "discord_history", {})
            self.store.stage_discord_form(event, parent_id, room, "2002", None)
            self.store.published(event["event_id"])
            bindings[room] = (root, "2002", None)
            self.store.initialize(Scope(COMPANY, "discord", guild_id, room), Checkpoint(root))

        service = sources.DiscordForms(None, self.store, int(parent_id))
        service.guild_id = guild_id
        service.threads = dict(bindings)

        async def delete(room):
            await service.capture_deletion({"guild_id": guild_id, "target_id": room,
                                            "user_id": "2002",
                                            "action_type": sources.discord.AuditLogAction.thread_delete.value})

        # One deletion has already been published; one is still in the outbox.
        asyncio.run(delete("11"))
        first = self.store.pending()
        self.assertEqual(first["source_message_id"], "thread-delete-11")
        self.store.published(first["event_id"])
        asyncio.run(delete("12"))
        second = self.store.pending()
        self.assertEqual(second["source_message_id"], "thread-delete-12")

        # Same source identity in a different guild, company or channel must
        # never exclude this guild's still-active inquiry.
        foreign = [make_event("discord", "3004", "thread-delete-13",
                              "discord_form_thread_delete", {}),
                   make_event("gmail", guild_id, "thread-delete-15", "gmail_api", {})]
        with patch("collector.events.COMPANY", "other-company"):
            foreign.append(make_event("discord", guild_id, "thread-delete-14",
                                      "discord_form_thread_delete", {}))
        for event in foreign:
            self.store.stage(event)
            self.store.published(event["event_id"])

        reopened = CaptureStore(self.root)
        self.assertCountEqual(reopened.discord_form_threads(COMPANY, guild_id, parent_id),
                              [(room, *bindings[room]) for room in ("13", "14", "15", "16")])
        self.assertEqual(reopened.pending()["event_id"], second["event_id"])
        # The recovery filter must not erase any binding, deletion or cursor.
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM discord_form_intake").fetchone()[0], 6)
            self.assertEqual(db.execute("SELECT count(*) FROM capture_outbox").fetchone()[0], 11)
        for room, (root, _, _) in bindings.items():
            self.assertEqual(reopened.checkpoint(Scope(COMPANY, "discord", guild_id, room)),
                             Checkpoint(root))

    def test_concurrent_receipt_and_publish_ack_crash(self):
        event = self.discord_event(1001)
        with ThreadPoolExecutor(max_workers=4) as pool:
            saved = list(pool.map(lambda _: self.store.stage(event), range(8)))
        self.assertEqual(saved.count(True), 1)
        self.assertEqual(self.store.pending(), event)
        with patch.object(pipeline, "send") as send:
            with patch.object(self.store, "published", side_effect=RuntimeError("interrupted")):
                with self.assertRaises(RuntimeError):
                    pipeline.publish_next(self.store, self.root, None)
            reopened = CaptureStore(self.root)
            self.assertTrue(pipeline.publish_next(reopened, self.root, None))
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
            self.assertFalse(pipeline.publish_next(reopened, self.root, None))
            self.assertFalse(reopened.stage(event))
        self.assertEqual(json.loads(archive_path(self.root, event).read_bytes()), event["raw"])

    def test_discord_body_conflict_before_and_after_publish(self):
        first = self.discord_event(77)
        history = self.message(77)
        same = sources.discord_event(history, history, "discord_history", self.scope, False)
        edited = dict(history, content="바뀐 본문")
        conflict = sources.discord_event(edited, edited, "discord_history", self.scope, False)
        self.store.stage(first)
        self.assertFalse(self.store.stage(same))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM capture_issue").fetchone()[0], 0)
        self.assertFalse(self.store.stage(conflict))
        self.assertEqual(self.store.pending(), first)
        with patch.object(pipeline, "send"):
            self.assertTrue(pipeline.publish_next(self.store, self.root, None))
        self.assertFalse(self.store.stage(same))
        self.assertFalse(self.store.stage(conflict))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT reason,reference FROM capture_issue").fetchall(),
                             [("source_body_changed", first["event_id"])])
        self.assertEqual(json.loads(archive_path(self.root, first).read_bytes()), first["raw"])

    def test_legacy_pending_with_archive_and_bronze_reconciliation(self):
        event = self.discord_event(17)
        atomic_json(self.root / "pending" / (event["event_id"] + ".json"), event)
        atomic_json(archive_path(self.root, event), event["raw"])
        migrated = CaptureStore(self.root)
        self.assertEqual(migrated.pending(), event)
        row = dict(event, received_at=datetime.now(timezone.utc))
        migrated.confirm_bronze([row])
        self.assertIsNone(CaptureStore(self.root).pending())

    def test_discord_history_page_and_gateway_share_identity(self):
        legacy = self.root / "cursors" / f"discord-{COMPANY}-11.json"
        atomic_json(legacy, "100")
        state = sources.init_discord_checkpoint(self.store, self.root, self.scope, "999")
        self.assertEqual(state, Checkpoint("100"))
        live = self.discord_event(110)
        self.store.stage(live)
        self.assertEqual(self.store.checkpoint(self.scope), state)
        excluded = dict(self.message(112), webhook_id="77")
        page = [excluded, self.message(110), self.message(105)]
        self.assertTrue(sources.save_discord_history(self.store, self.scope, state, page, False))
        self.assertFalse(sources.save_discord_history(self.store, self.scope, state, [self.message(106)], False))
        self.assertEqual(sources.init_discord_checkpoint(self.store, self.root, self.scope, "999"), Checkpoint("112"))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM capture_outbox").fetchone()[0], 2)
        self.assertEqual(self.store.pending(), live)

    def test_process_death_rolls_back_half_discord_page(self):
        self.store.initialize(self.scope, Checkpoint("100"))
        program = """
import os, sys
from pathlib import Path
from collector.events import COMPANY, make_event
from collector.sqlite_spool import CaptureStore, Checkpoint, Scope
store = CaptureStore(Path(sys.argv[1]))
def interrupted():
    yield make_event("discord", "3003", "101", "discord_history", {})
    os._exit(81)
store.save_page(Scope(COMPANY, "discord", "3003", "11"), Checkpoint("100"),
                interrupted(), advance=Checkpoint("102"))
"""
        proc = subprocess.run([sys.executable, "-c", program, str(self.root)], check=False)
        self.assertEqual(proc.returncode, 81)
        self.assertEqual(self.store.checkpoint(self.scope), Checkpoint("100"))
        self.assertIsNone(self.store.pending())
        sources.save_discord_history(self.store, self.scope, Checkpoint("100"),
                                     [self.message(102), self.message(101)], False)
        self.assertEqual(self.store.checkpoint(self.scope), Checkpoint("102"))

    def test_plain_reply_and_attachment_are_eligible(self):
        message = self.message(101)
        captured = sources.discord_event(message, message, "discord_history", self.scope, False, "문의")
        self.assertEqual(captured["context"]["channel_name"], "문의")
        msg = self.message(1001)
        self.assertTrue(sources.human_message(msg))
        self.assertTrue(sources.human_message({**msg, "type": 19}))
        self.assertTrue(sources.human_message({**msg, "content": "", "attachments": [{"id": "42"}]}))
        self.assertFalse(sources.human_message({**msg, "author": {"id":"2002", "bot":True}}))
        self.assertFalse(sources.human_message({**msg, "webhook_id": "77"}))
        self.assertFalse(sources.human_message({**msg, "type": 7}))

    def poll(self, session):
        return sources.poll_gmail(session, self.gmail.connection, self.gmail.source, self.store)

    @staticmethod
    def response(data, status=200):
        result = Mock(status_code=status)
        result.json.return_value = data
        return result

    def test_gmail_bootstrap_privacy_and_added_label_on_existing_mail(self):
        label = self.gmail.source
        reads = []
        def fetch(url, *, params, timeout):
            ident = url.rsplit("/", 1)[-1]
            if ident == "history":
                self.assertEqual(params["startHistoryId"], "100")
                self.assertEqual(params["labelId"], label)
                change = {"messagesAdded": [{"message": {"id":"new"}}],
                          "labelsAdded": [{"message":{"id":"new"}, "labelIds":[label]},
                                          {"message":{"id":"old"}, "labelIds":[label]},
                                          {"message":{"id":"unrelated"}, "labelIds":["OTHER"]}]}
                return self.response({"history":[change],"historyId":"130"})
            fmt = params["format"]
            reads.append((ident, fmt))
            eligible = ident != "removed" and not (ident == "removed_later" and fmt == "full")
            return self.response({"id":ident, "labelIds":[label] if eligible else []})
        session = Mock()
        session.get.side_effect = fetch
        pages = [{"historyId":"100"},
                 {"messages":[{"id":"removed"},{"id":"removed_later"}], "nextPageToken":"p2"},
                 {"messages":[{"id":"new"}]}]
        with patch.object(sources,"gmail_get",side_effect=pages) as listing:
            self.assertEqual(self.poll(session), "ready")
        self.assertEqual(listing.call_args_list[-1].kwargs["pageToken"], "p2")
        self.assertEqual(listing.call_args_list[-1].kwargs["labelIds"], label)
        self.assertEqual([i for i,f in reads if f=="full"], ["removed_later","new","old"])
        self.assertEqual(self.store.checkpoint(self.gmail), Checkpoint("130"))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM capture_issue").fetchone()[0], 2)

    def test_gmail_interrupted_bootstrap_resumes_from_original_baseline(self):
        session = Mock()
        session.get.return_value = self.response({"historyId":"105"})
        with patch.object(sources,"gmail_get",side_effect=[{"historyId":"100"}, TimeoutError()]):
            with self.assertRaises(TimeoutError):
                self.poll(session)
        self.assertEqual(self.store.checkpoint(self.gmail), Checkpoint("100", "bootstrap"))
        with patch.object(sources,"gmail_get",return_value={"messages":[]}) as listing:
            self.assertEqual(self.poll(session), "ready")
            self.assertEqual(listing.call_count, 1)
        self.assertEqual(session.get.call_args.kwargs["params"]["startHistoryId"], "100")

    def test_gmail_history_replay_only_advances_after_final_page(self):
        self.store.initialize(self.gmail, Checkpoint("100"))
        label = self.gmail.source
        session = Mock()
        first = {"history":[{"messagesAdded":[{"message":{"id":"first"}}]}],
                 "nextPageToken":"next","historyId":"140"}
        last = {"history":[{"labelsAdded":[{"message":{"id":"second"},"labelIds":[label]}]}],
                "historyId":"140"}
        full_reads = []
        history_reads = []
        failure = [True]
        def fetch(url, *, params, timeout):
            ident = url.rsplit("/",1)[-1]
            if ident == "history":
                history_reads.append((params["startHistoryId"],params.get("pageToken")))
                if params.get("pageToken") and failure[0]:
                    raise TimeoutError()
                return self.response(last if params.get("pageToken") else first)
            if params["format"]=="full":
                full_reads.append(ident)
            return self.response({"id":ident,"labelIds":[label]})
        session.get.side_effect = fetch
        with self.assertRaises(TimeoutError):
            self.poll(session)
        self.assertEqual(self.store.checkpoint(self.gmail), Checkpoint("100"))
        failure[0] = False
        self.assertEqual(self.poll(session), "ready")
        self.assertEqual(history_reads, [("100",None),("100","next")]*2)
        self.assertEqual(full_reads, ["first","second"])
        self.assertEqual(self.store.checkpoint(self.gmail), Checkpoint("140"))

    def test_gmail_expired_history_and_unavailable_message(self):
        self.store.initialize(self.gmail, Checkpoint("1"))
        session = Mock()
        session.get.side_effect = [self.response({},404),self.response({},404),
                                   self.response({"historyId":"502"})]
        with patch.object(sources,"gmail_get",side_effect=[
                {"historyId":"500"},{"messages":[{"id":"deleted"}]}]):
            self.assertEqual(self.poll(session), "resync_pending")
            self.assertEqual(self.store.checkpoint(self.gmail), Checkpoint("500","bootstrap"))
            self.assertEqual(self.poll(session), "ready")
        self.assertEqual(self.store.checkpoint(self.gmail), Checkpoint("502"))
        with self.store.connect() as db:
            self.assertEqual(set(db.execute("SELECT reason,reference FROM capture_issue")),
                             {("history_expired","1"),("message_unavailable","deleted")})


if __name__ == "__main__":
    unittest.main()
