import asyncio
import discord
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from pathlib import Path
import tempfile

from exe_bot.bot import build_bot
from exe_bot.config import Settings


class FakeRole:
    def __init__(self, role_id: int, name: str):
        self.id = role_id
        self.name = name
        self.mention = f"<@&{role_id}>"


def make_context(owner_id: int, roles: list[FakeRole]):
    channel = SimpleNamespace(id=300, send=AsyncMock())
    author = SimpleNamespace(id=owner_id, bot=False)
    message = SimpleNamespace(add_reaction=AsyncMock())
    guild = SimpleNamespace(
        roles=roles,
        get_role=lambda role_id: next((role for role in roles if role.id == role_id), None),
        get_channel=lambda channel_id: None,
        text_channels=[],
    )
    replies = []

    async def reply(content, **kwargs):
        replies.append(content)

    ctx = SimpleNamespace(
        author=author,
        channel=channel,
        guild=guild,
        message=message,
        reply=AsyncMock(side_effect=reply),
    )
    return ctx, channel, replies, guild


class DiscordIntegrationTests(IsolatedAsyncioTestCase):
    def test_channel_overwrites_preserve_category_restrictions_with_explicit_rules(self):
        from exe_bot.bot import _merge_channel_overwrites

        everyone = object()
        category_rules = {
            everyone: discord.PermissionOverwrite(view_channel=False, send_messages=False)
        }
        explicit_rules = {
            everyone: discord.PermissionOverwrite(read_message_history=True)
        }
        merged = _merge_channel_overwrites(
            category_rules,
            explicit_rules,
            discord.Permissions(read_message_history=True),
        )

        self.assertFalse(merged[everyone].view_channel)
        self.assertFalse(merged[everyone].send_messages)
        self.assertTrue(merged[everyone].read_message_history)
        self.assertIsNone(category_rules[everyone].read_message_history)

    def test_channel_overwrites_reject_inherited_privilege_grants(self):
        from exe_bot.bot import _merge_channel_overwrites, ScriptError

        moderators = object()
        category_rules = {
            moderators: discord.PermissionOverwrite(manage_messages=True)
        }
        with self.assertRaisesRegex(ScriptError, "manage_messages"):
            _merge_channel_overwrites(
                category_rules,
                {},
                discord.Permissions.none(),
            )

    def test_explicit_deny_can_override_inherited_grant_without_granting_privilege(self):
        from exe_bot.bot import _merge_channel_overwrites

        moderators = object()
        category_rules = {
            moderators: discord.PermissionOverwrite(manage_messages=True)
        }
        explicit_rules = {
            moderators: discord.PermissionOverwrite(manage_messages=False)
        }
        merged = _merge_channel_overwrites(
            category_rules,
            explicit_rules,
            discord.Permissions.none(),
        )
        self.assertFalse(merged[moderators].manage_messages)

    def test_partial_execution_note_reports_completed_side_effects(self):
        from exe_bot.bot import _partial_execution_note

        self.assertEqual(_partial_execution_note(0), "")
        self.assertIn("1 action completed", _partial_execution_note(1))
        self.assertIn("3 actions completed", _partial_execution_note(3))
        self.assertIn("cannot be rolled back", _partial_execution_note(3))

    def test_clear_requires_actor_read_message_history(self):
        from exe_bot.bot import _ensure_clear_history_permissions, ScriptError

        actor = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(read_message_history=False)
        )
        bot_member = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(read_message_history=True)
        )
        with self.assertRaisesRegex(ScriptError, "You need.*Read Message History"):
            _ensure_clear_history_permissions(actor, bot_member, object())

    def test_clear_requires_bot_read_message_history(self):
        from exe_bot.bot import _ensure_clear_history_permissions, ScriptError

        actor = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(read_message_history=True)
        )
        bot_member = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(read_message_history=False)
        )
        with self.assertRaisesRegex(ScriptError, "bot needs.*Read Message History"):
            _ensure_clear_history_permissions(actor, bot_member, object())

    def test_clear_allows_both_parties_with_read_message_history(self):
        from exe_bot.bot import _ensure_clear_history_permissions

        actor = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(read_message_history=True)
        )
        bot_member = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(read_message_history=True)
        )
        _ensure_clear_history_permissions(actor, bot_member, object())

    def test_channel_deletion_requires_actor_manage_channels_in_target(self):
        from exe_bot.bot import _ensure_channel_manage_permissions, ScriptError

        actor = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(manage_channels=False)
        )
        bot_member = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(manage_channels=True)
        )
        with self.assertRaisesRegex(ScriptError, "You need.*target channel"):
            _ensure_channel_manage_permissions(actor, bot_member, object())

    def test_channel_deletion_requires_bot_manage_channels_in_target(self):
        from exe_bot.bot import _ensure_channel_manage_permissions, ScriptError

        actor = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(manage_channels=True)
        )
        bot_member = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(manage_channels=False)
        )
        with self.assertRaisesRegex(ScriptError, "bot needs.*target channel"):
            _ensure_channel_manage_permissions(actor, bot_member, object())

    def test_channel_deletion_allows_both_effective_permissions(self):
        from exe_bot.bot import _ensure_channel_manage_permissions

        actor = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(manage_channels=True)
        )
        bot_member = SimpleNamespace(
            permissions_in=lambda channel: SimpleNamespace(manage_channels=True)
        )
        _ensure_channel_manage_permissions(actor, bot_member, object())

    def test_role_changes_reject_target_member_at_or_above_actor_hierarchy(self):
        from exe_bot.bot import _ensure_actor_can_manage_member

        actor = SimpleNamespace(id=123, top_role=10)
        target = SimpleNamespace(top_role=10)
        guild = SimpleNamespace(owner_id=999)
        with self.assertRaisesRegex(Exception, "target member's highest role"):
            _ensure_actor_can_manage_member(actor, guild, target)

    def test_server_owner_can_manage_member_regardless_of_role_hierarchy(self):
        from exe_bot.bot import _ensure_actor_can_manage_member

        actor = SimpleNamespace(id=123, top_role=1)
        target = SimpleNamespace(top_role=100)
        guild = SimpleNamespace(owner_id=123)
        _ensure_actor_can_manage_member(actor, guild, target)

    async def test_bot_shutdown_cancels_active_script_waiting_for_input(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, channel, _, _ = make_context(owner_id, [])
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        waiting = asyncio.Event()

        async def wait_forever(*args, **kwargs):
            waiting.set()
            await asyncio.Event().wait()

        bot.wait_for = wait_forever
        task = asyncio.create_task(
            bot.get_command("exe").callback(
                ctx, script='var answer.input{str, "Your answer?"} = ""; @send("done");'
            )
        )
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            self.assertEqual(len(bot._script_tasks), 1)
            await bot.close()
            await asyncio.gather(task, return_exceptions=True)
            self.assertTrue(task.cancelled())
            self.assertFalse(bot._script_tasks)
            channel.send.assert_awaited_once_with("Your answer?")
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if not bot.is_closed():
                await bot.close()

    async def test_user_can_cancel_own_script_waiting_for_input(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, channel, replies, _ = make_context(owner_id, [])
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        waiting = asyncio.Event()

        async def wait_forever(*args, **kwargs):
            waiting.set()
            await asyncio.Event().wait()

        bot.wait_for = wait_forever
        script_task = asyncio.create_task(
            bot.get_command("exe").callback(
                ctx, script='var answer.input{str, "Your answer?"} = ""; @send("done");'
            )
        )
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            self.assertEqual(len(bot._script_tasks), 1)
            await bot.get_command("exe").callback(ctx, script="cancel")
            self.assertTrue(script_task.cancelled())
            self.assertFalse(bot._script_tasks)
            self.assertTrue(replies and "cancelled" in replies[-1].lower())
            self.assertNotIn("may or may not have been applied", replies[-1])
            channel.send.assert_awaited_once_with("Your answer?")
        finally:
            if not script_task.done():
                script_task.cancel()
                await asyncio.gather(script_task, return_exceptions=True)
            await bot.close()

    async def test_user_cancel_reports_uncertain_in_flight_discord_send(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, channel, replies, _ = make_context(owner_id, [])
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        sending = asyncio.Event()

        async def blocked_send(*args, **kwargs):
            sending.set()
            await asyncio.Event().wait()

        channel.send = AsyncMock(side_effect=blocked_send)
        script_task = asyncio.create_task(
            bot.get_command("exe").callback(ctx, script='@send("possibly delivered");')
        )
        try:
            await asyncio.wait_for(sending.wait(), timeout=1)
            await bot.get_command("exe").callback(ctx, script="cancel")
            self.assertTrue(script_task.cancelled())
            self.assertTrue(replies and "cancelled" in replies[-1].lower())
            self.assertNotIn("completed before", replies[-1])
            self.assertIn("send", replies[-1])
            self.assertIn("may or may not have been applied", replies[-1])
            self.assertIn("before retrying", replies[-1])
        finally:
            if not script_task.done():
                script_task.cancel()
                await asyncio.gather(script_task, return_exceptions=True)
            await bot.close()

    async def test_script_timeout_reports_uncertain_in_flight_discord_send(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, channel, replies, _ = make_context(owner_id, [])
        bot = build_bot(
            Settings(
                token="test",
                owner_id=owner_id,
                database_path=str(tmp_path / "db.sqlite3"),
                script_timeout_seconds=0.05,
            )
        )
        sending = asyncio.Event()

        async def blocked_send(*args, **kwargs):
            sending.set()
            await asyncio.Event().wait()

        channel.send = AsyncMock(side_effect=blocked_send)
        try:
            await bot.get_command("exe").callback(
                ctx, script='@send("possibly delivered");'
            )
            self.assertTrue(sending.is_set())
            self.assertTrue(replies and "time limit reached" in replies[-1].lower())
            self.assertIn("send", replies[-1])
            self.assertIn("may or may not have been applied", replies[-1])
            self.assertIn("before retrying", replies[-1])
            self.assertNotIn("0 action(s) completed", replies[-1])
        finally:
            await bot.close()

    async def test_non_mentionable_role_id_requires_mention_permissions(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        role = FakeRole(22222222222222222, "Private Staff")
        role.mentionable = False
        ctx, channel, replies, guild = make_context(owner_id, [role])
        guild.me = SimpleNamespace(guild_permissions=SimpleNamespace(mention_everyone=False))
        ctx.author.guild_permissions = SimpleNamespace(mention_everyone=False)
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        try:
            await bot.get_command("exe").callback(
                ctx, script=f'@send(f"Ping @{role.id}");'
            )
            channel.send.assert_not_awaited()
            self.assertTrue(replies and "not mentionable" in replies[-1])
        finally:
            await bot.close()

    async def test_mentionable_role_id_can_be_mentioned_without_extra_permission(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        role = FakeRole(22222222222222222, "Public Helpers")
        role.mentionable = True
        ctx, channel, _, guild = make_context(owner_id, [role])
        guild.me = SimpleNamespace(guild_permissions=SimpleNamespace(mention_everyone=False))
        ctx.author.guild_permissions = SimpleNamespace(mention_everyone=False)
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        try:
            await bot.get_command("exe").callback(
                ctx, script=f'@send(f"Ping @{role.id}");'
            )
            channel.send.assert_awaited_once()
            self.assertEqual(channel.send.await_args.kwargs["allowed_mentions"].roles, [role])
        finally:
            await bot.close()

    async def test_role_name_mentions_require_a_complete_name_boundary(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        short = FakeRole(11111111111111111, "Mod")
        long = FakeRole(22222222222222222, "Moderator")
        # This test covers name-boundary matching, not mention authorization.
        short.mentionable = True
        long.mentionable = True
        ctx, channel, _, _ = make_context(owner_id, [short, long])
        bot = build_bot(Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3")))
        try:
            await bot.get_command("exe").callback(ctx, script='@send(f"@Moderator; @Mod");')
            channel.send.assert_awaited_once()
            sent_text = channel.send.await_args.args[0]
            allowed = channel.send.await_args.kwargs["allowed_mentions"].roles
            self.assertEqual(sent_text, f"{long.mention}; {short.mention}")
            self.assertEqual(allowed, [long, short])
        finally:
            await bot.close()

    async def test_role_id_reference_selects_the_exact_duplicate_name_role(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        old_role = FakeRole(11111111111111111, "Helpers")
        selected_role = FakeRole(22222222222222222, "Helpers")
        # This test checks exact ID selection, not mention authorization.
        selected_role.mentionable = True
        ctx, channel, _, _ = make_context(owner_id, [old_role, selected_role])
        bot = build_bot(Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3")))
        try:
            await bot.get_command("exe").callback(
                ctx, script='@send(f"Created @22222222222222222");'
            )
            channel.send.assert_awaited_once()
            self.assertEqual(channel.send.await_args.args[0], f"Created {selected_role.mention}")
            self.assertEqual(channel.send.await_args.kwargs["allowed_mentions"].roles, [selected_role])
        finally:
            await bot.close()


    async def test_successful_script_remains_successful_when_reaction_is_forbidden(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, channel, replies, _ = make_context(owner_id, [])
        ctx.message.add_reaction.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden", text="Missing permissions"),
            "Missing Permissions",
        )
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        try:
            await bot.get_command("exe").callback(ctx, script='@send("completed");')
            channel.send.assert_awaited_once()
            ctx.message.add_reaction.assert_awaited_once_with("✅")
            self.assertFalse(replies)
        finally:
            await bot.close()

    async def test_script_message_budget_stops_additional_sends(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, channel, replies, _ = make_context(owner_id, [])
        bot = build_bot(
            Settings(
                token="test",
                owner_id=owner_id,
                database_path=str(tmp_path / "db.sqlite3"),
                max_script_messages=2,
            )
        )
        try:
            await bot.get_command("exe").callback(
                ctx, script='@send("one"); @send("two"); @send("three");'
            )
            self.assertEqual(channel.send.await_count, 2)
            self.assertTrue(replies and "message limit (2)" in replies[-1])
            ctx.message.add_reaction.assert_not_awaited()
        finally:
            await bot.close()

    async def test_non_whitelisted_user_is_denied_and_whitelisted_user_runs(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id, guest_id = 123, 456
        ctx, channel, replies, _ = make_context(guest_id, [])
        bot = build_bot(Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3")))
        try:
            await bot.get_command("exe").callback(ctx, script='@send("hi");')
            self.assertTrue(replies and replies[-1].startswith("Access denied"))
            channel.send.assert_not_awaited()

            bot.db.add_whitelist(guest_id, owner_id)
            await bot.get_command("exe").callback(ctx, script='@send("hi");')
            channel.send.assert_awaited_once()
        finally:
            await bot.close()


    async def test_owner_can_create_online_database_backup(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id = 123
        ctx, _, replies, _ = make_context(owner_id, [])
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        try:
            bot.db.add_whitelist(456, owner_id)
            bot.db.save_script(owner_id, "welcome", '@send("hello");')

            await bot.get_command("exe").callback(ctx, script="admin backup")

            backups = list((tmp_path / "backups").glob("*.sqlite3"))
            self.assertEqual(len(backups), 1)
            self.assertTrue(replies and "SQLite backup created" in replies[-1])

            from exe_bot.storage import Database
            restored = Database(str(backups[0]))
            try:
                self.assertTrue(restored.is_whitelisted(456))
                self.assertEqual(restored.get_script(owner_id, "welcome"), '@send("hello");')
            finally:
                restored.close()
        finally:
            await bot.close()

    async def test_non_owner_cannot_create_database_backup(self):
        tmp_path = Path(tempfile.mkdtemp())
        owner_id, guest_id = 123, 456
        ctx, _, replies, _ = make_context(guest_id, [])
        bot = build_bot(
            Settings(token="test", owner_id=owner_id, database_path=str(tmp_path / "db.sqlite3"))
        )
        try:
            await bot.get_command("exe").callback(ctx, script="admin backup")
            self.assertTrue(replies and "Access denied" in replies[-1])
            self.assertFalse((tmp_path / "backups").exists())
        finally:
            await bot.close()
