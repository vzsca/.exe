from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import asyncio
import discord
import pytest

from exe_bot.bot import _discord_snowflake, build_bot
from exe_bot.language import ScriptError
from exe_bot.config import Settings


class FakeRole:
    def __init__(self, role_id, name, position, *, default=False):
        self.id = role_id
        self.name = name
        self.position = position
        self._default = default
        self.permissions = discord.Permissions.none()
        self.mention = f"<@&{role_id}>"

    def __ge__(self, other):
        return self.position >= other.position

    def is_default(self):
        return self._default


class FakeMember:
    def __init__(self, member_id, top_role, *, manage_roles=True, administrator=False):
        self.id = member_id
        self.top_role = top_role
        self.guild_permissions = SimpleNamespace(
            manage_roles=manage_roles, administrator=administrator
        )
        self.add_roles = AsyncMock()
        self.remove_roles = AsyncMock()
        self.bot = False

    def __str__(self):
        return str(self.id)


def make_context(database_path, *, actor_position=10, bot_position=20, target_role_position=5, owner_id=None):
    actor_role = FakeRole(10, "Moderator", actor_position)
    bot_role = FakeRole(20, "Bot", bot_position)
    target_role = FakeRole(30, "Helpers", target_role_position)
    actor = FakeMember(123, actor_role)
    bot_member = FakeMember(999, bot_role)
    target = FakeMember(456, FakeRole(40, "Member", 1))
    roles = [actor_role, bot_role, target_role]
    guild = SimpleNamespace(
        id=1,
        owner_id=777,
        me=bot_member,
        roles=roles,
        get_role=lambda role_id: next((role for role in roles if role.id == role_id), None),
        get_member=lambda member_id: target if member_id == target.id else None,
        fetch_member=AsyncMock(return_value=target),
    )
    ctx = SimpleNamespace(
        author=actor,
        guild=guild,
        channel=SimpleNamespace(id=300),
        message=SimpleNamespace(add_reaction=AsyncMock()),
        reply=AsyncMock(),
    )
    settings = Settings(token="test", owner_id=actor.id if owner_id is None else owner_id, database_path=str(database_path))
    return ctx, target, build_bot(settings)


class DiscordActionTests(IsolatedAsyncioTestCase):
    async def test_revocation_between_command_check_and_slot_reservation_blocks_start(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(
                Path(directory) / "db.sqlite3",
                owner_id=777,
            )
            ctx.channel.send = AsyncMock()
            # The command-entry check succeeds; the final pre-reservation check
            # observes that access was revoked in the meantime.
            with patch.object(
                bot.db,
                "is_whitelisted",
                side_effect=[True, False],
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@send("must not send");'
                    )
                    self.assertIn("permission to run scripts has been revoked", ctx.reply.await_args.args[0])
                    ctx.channel.send.assert_not_awaited()
                    self.assertFalse(bot._script_tasks)
                finally:
                    await bot.close()

    async def test_revoked_user_can_cancel_own_running_script(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(
                Path(directory) / "db.sqlite3",
                owner_id=777,
            )
            bot.db.add_whitelist(ctx.author.id, 777)
            ctx.channel.send = AsyncMock()
            input_started = asyncio.Event()

            async def wait_for_input(*args, **kwargs):
                input_started.set()
                await asyncio.Future()

            bot.wait_for = AsyncMock(side_effect=wait_for_input)
            try:
                running = asyncio.create_task(
                    bot.get_command("exe").callback(
                        ctx,
                        script='var answer.input{str, "Question?"} = ""; @send("must not send");',
                    )
                )
                await asyncio.wait_for(input_started.wait(), timeout=2)
                bot.db.remove_whitelist(ctx.author.id)

                await bot.get_command("exe").callback(ctx, script="cancel")

                self.assertTrue(running.done())
                self.assertIn("cancelled", ctx.reply.await_args.args[0].lower())
                self.assertEqual(ctx.channel.send.await_count, 1)
                self.assertEqual(ctx.channel.send.await_args.args[0], "Question?")
                self.assertFalse(bot.db.is_whitelisted(ctx.author.id))
            finally:
                await bot.close()

    async def test_shutdown_cancels_active_script_and_releases_tracking(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            input_started = asyncio.Event()

            async def wait_for_input(*args, **kwargs):
                input_started.set()
                await asyncio.Future()

            bot.wait_for = AsyncMock(side_effect=wait_for_input)
            running = asyncio.create_task(
                bot.get_command("exe").callback(
                    ctx,
                    script='var answer.input{str, "Question?"} = ""; @send("must not send");',
                )
            )
            try:
                await asyncio.wait_for(input_started.wait(), timeout=2)
                self.assertIn(running, bot._script_tasks)

                await bot.close()
                await asyncio.wait_for(running, timeout=2)

                self.assertTrue(running.done())
                self.assertFalse(bot._script_tasks)
            finally:
                if not running.done():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                await bot.close()

    async def test_whitelist_revocation_stops_subsequent_script_actions(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(
                Path(directory) / "db.sqlite3",
                owner_id=777,
            )
            bot.db.add_whitelist(ctx.author.id, 777)
            ctx.channel.send = AsyncMock()

            async def answer_and_revoke(*args, **kwargs):
                bot.db.remove_whitelist(ctx.author.id)
                return SimpleNamespace(
                    author=ctx.author,
                    channel=ctx.channel,
                    bot=False,
                    content="continue",
                )

            bot.wait_for = AsyncMock(side_effect=answer_and_revoke)
            try:
                await bot.get_command("exe").callback(
                    ctx,
                    script='var answer.input{str, "Continue?"} = ""; @send("must not send");',
                )
                self.assertIn("permission to run scripts was revoked", ctx.reply.await_args.args[0])
                self.assertEqual(ctx.channel.send.await_count, 1)
                self.assertEqual(ctx.channel.send.await_args.args[0], "Continue?")
                self.assertFalse(bot.db.is_whitelisted(ctx.author.id))
            finally:
                await bot.close()

    def test_uncertain_action_note_only_reports_in_flight_action(self):
        from exe_bot.bot import _uncertain_action_note

        self.assertEqual(
            _uncertain_action_note({"name": "ban", "remote_in_flight": False}),
            "",
        )
        note = _uncertain_action_note({"name": "create_channel", "remote_in_flight": True})
        self.assertIn("create_channel", note)
        self.assertIn("may or may not have been applied", note)
        self.assertIn("before retrying", note)

    async def test_user_cannot_run_two_scripts_at_the_same_time(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            entered_send = asyncio.Event()
            release_send = asyncio.Event()

            async def blocked_send(*args, **kwargs):
                entered_send.set()
                await release_send.wait()

            ctx.channel.send = AsyncMock(side_effect=blocked_send)
            try:
                first = asyncio.create_task(
                    bot.get_command("exe").callback(ctx, script='@send("first");')
                )
                await asyncio.wait_for(entered_send.wait(), timeout=2)
                second = await bot.get_command("exe").callback(
                    ctx, script='@send("second");'
                )
                self.assertIsNone(second)
                self.assertIn("already have a script running", ctx.reply.await_args.args[0])
                self.assertEqual(ctx.channel.send.await_count, 1)
                release_send.set()
                await asyncio.wait_for(first, timeout=2)

                # The reservation is released after completion.
                await bot.get_command("exe").callback(ctx, script='@send("third");')
                self.assertEqual(ctx.channel.send.await_count, 2)
            finally:
                release_send.set()
                await bot.close()

    async def test_guild_channel_listing_hides_channels_actor_cannot_view(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            visible = SimpleNamespace(id=111, name="public", position=0)
            private = SimpleNamespace(id=222, name="private", position=1)
            ctx.guild.channels = [visible, private]
            ctx.guild.categories = []
            ctx.author.permissions_in = lambda channel: SimpleNamespace(view_channel=channel.id != 222)
            ctx.channel.send = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.CategoryChannel", type("FakeCategory", (), {})
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@send(f"{guilds_channels()}");'
                    )
                    sent = ctx.channel.send.await_args.args[0]
                    self.assertIn("#public", sent)
                    self.assertNotIn("#private", sent)
                finally:
                    await bot.close()

    async def test_send_cannot_ping_non_mentionable_role_without_permission(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            role = ctx.guild.roles[2]
            role.mentionable = False
            ctx.author.guild_permissions.mention_everyone = False
            ctx.guild.me.guild_permissions.mention_everyone = False
            ctx.channel.send = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@send(f"Attention @Helpers");'
                    )
                    self.assertIn("not mentionable", ctx.reply.await_args.args[0])
                    ctx.channel.send.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_send_can_ping_mentionable_role_without_mention_everyone(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            role = ctx.guild.roles[2]
            role.mentionable = True
            ctx.author.guild_permissions.mention_everyone = False
            ctx.guild.me.guild_permissions.mention_everyone = False
            ctx.channel.send = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@send(f"Attention @Helpers");'
                    )
                    self.assertEqual(ctx.channel.send.await_args.args[0], "Attention <@&30>")
                    allowed = ctx.channel.send.await_args.kwargs["allowed_mentions"]
                    self.assertEqual(allowed.roles, [role])
                finally:
                    await bot.close()

    async def test_send_to_target_channel_rejects_channel_actor_cannot_view(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            FakeTextChannel = type("FakeTextChannel", (), {})
            target_channel = FakeTextChannel()
            target_channel.id = 444
            target_channel.name = "private"
            target_channel.send = AsyncMock()
            target_channel.mention = "#private"
            ctx.guild.text_channels = [target_channel]
            ctx.guild.get_channel = lambda channel_id: target_channel if channel_id == 444 else None
            ctx.author.permissions_in = lambda channel: SimpleNamespace(
                view_channel=False, send_messages=False
            )
            ctx.guild.me.permissions_in = lambda channel: SimpleNamespace(send_messages=True)
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.TextChannel", FakeTextChannel
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@send("private message", "#444");'
                    )
                    self.assertIn("not allowed to view", ctx.reply.await_args.args[0])
                    target_channel.send.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_send_to_target_channel_requires_actor_send_permission(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            FakeTextChannel = type("FakeTextChannel", (), {})
            target_channel = FakeTextChannel()
            target_channel.id = 444
            target_channel.name = "readonly"
            target_channel.send = AsyncMock()
            target_channel.mention = "#readonly"
            ctx.guild.text_channels = [target_channel]
            ctx.guild.get_channel = lambda channel_id: target_channel if channel_id == 444 else None
            ctx.author.permissions_in = lambda channel: SimpleNamespace(
                view_channel=True, send_messages=False
            )
            ctx.guild.me.permissions_in = lambda channel: SimpleNamespace(send_messages=True)
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.TextChannel", FakeTextChannel
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@send("message", "#444");'
                    )
                    self.assertIn("Send Messages", ctx.reply.await_args.args[0])
                    target_channel.send.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_guild_member_listing_requires_manage_server(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_guild = False
            ctx.author.guild_permissions.administrator = False
            ctx.guild.fetch_members = AsyncMock()
            ctx.channel.send = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@send(f"{guilds_members()}");'
                    )
                    self.assertIn("Manage Server", ctx.reply.await_args.args[0])
                    ctx.guild.fetch_members.assert_not_awaited()
                    ctx.channel.send.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_clear_respects_actor_channel_permission_overwrite(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            FakeTextChannel = type("FakeTextChannel", (), {})
            channel = FakeTextChannel()
            channel.id = 300
            channel.purge = AsyncMock()
            channel.edit = AsyncMock()
            ctx.channel = channel
            ctx.author.guild_permissions.manage_messages = True
            ctx.guild.me.guild_permissions.manage_messages = True
            ctx.author.permissions_in = lambda target: SimpleNamespace(manage_messages=False)
            ctx.guild.me.permissions_in = lambda target: SimpleNamespace(manage_messages=True)
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.TextChannel", FakeTextChannel
            ):
                try:
                    await bot.get_command("exe").callback(ctx, script="@clear(5);")
                    self.assertIn("permission in this channel", ctx.reply.await_args.args[0])
                    channel.purge.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_slowmode_respects_bot_channel_permission_overwrite(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            FakeTextChannel = type("FakeTextChannel", (), {})
            channel = FakeTextChannel()
            channel.id = 300
            channel.purge = AsyncMock()
            channel.edit = AsyncMock()
            ctx.channel = channel
            ctx.author.guild_permissions.manage_channels = True
            ctx.guild.me.guild_permissions.manage_channels = True
            ctx.author.permissions_in = lambda target: SimpleNamespace(manage_channels=True)
            ctx.guild.me.permissions_in = lambda target: SimpleNamespace(manage_channels=False)
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.TextChannel", FakeTextChannel
            ):
                try:
                    await bot.get_command("exe").callback(ctx, script="@slowmode(10);")
                    self.assertIn("bot needs the Discord 'Manage Channels' permission in this channel", ctx.reply.await_args.args[0])
                    channel.edit.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_ban_can_target_user_outside_server_without_deleting_messages(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.ban_members = True
            ctx.guild.me.guild_permissions.ban_members = True
            ctx.guild.fetch_member.side_effect = discord.NotFound(
                MagicMock(status=404), "not a guild member"
            )
            user = SimpleNamespace(id=888)
            ctx.guild.ban = AsyncMock()
            try:
                with patch("exe_bot.bot.discord.Member", FakeMember), patch.object(
                    type(bot), "fetch_user", new=AsyncMock(return_value=user)
                ) as fetch_user:
                    await bot.get_command("exe").callback(
                        ctx, script='@ban("888", "confirmed abuse");'
                    )
                    fetch_user.assert_awaited_once_with(888)
                    ctx.guild.ban.assert_awaited_once_with(
                        user, reason="confirmed abuse", delete_message_seconds=0
                    )
            finally:
                await bot.close()

    async def test_unban_passes_custom_reason_to_discord_audit_log(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.ban_members = True
            ctx.guild.me.guild_permissions.ban_members = True
            user = SimpleNamespace(id=888)
            ctx.guild.unban = AsyncMock()
            try:
                with patch("exe_bot.bot.discord.Member", FakeMember), patch.object(
                    type(bot), "fetch_user", new=AsyncMock(return_value=user)
                ) as fetch_user:
                    await bot.get_command("exe").callback(
                        ctx, script='@unban("888", "appeal accepted");'
                    )
                    fetch_user.assert_awaited_once_with(888)
                    ctx.guild.unban.assert_awaited_once_with(
                        user, reason="appeal accepted"
                    )
            finally:
                await bot.close()

    async def test_moderation_rejects_member_at_or_above_actor_hierarchy(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.kick_members = True
            ctx.guild.me.guild_permissions.kick_members = True
            target.top_role = ctx.author.top_role
            target.kick = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@kick("456", "audit reason");'
                    )
                    self.assertIn("role hierarchy", ctx.reply.await_args.args[0])
                    target.kick.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_moderation_rejects_member_at_or_above_bot_hierarchy(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.kick_members = True
            ctx.guild.me.guild_permissions.kick_members = True
            ctx.guild.owner_id = ctx.author.id
            target.top_role = ctx.guild.me.top_role
            target.kick = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@kick("456", "audit reason");'
                    )
                    self.assertIn("bot's role must be higher", ctx.reply.await_args.args[0])
                    target.kick.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_kick_passes_custom_reason_to_discord_audit_log(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.kick_members = True
            ctx.guild.me.guild_permissions.kick_members = True
            target.kick = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@kick("456", "Repeated spam");'
                    )
                    target.kick.assert_awaited_once_with(reason="Repeated spam")
                finally:
                    await bot.close()

    async def test_moderation_rejects_audit_reason_over_512_characters(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.kick_members = True
            ctx.guild.me.guild_permissions.kick_members = True
            target.kick = AsyncMock()
            reason = "x" * 513
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script=f'@kick("456", "{reason}");'
                    )
                    self.assertIn("512 characters", ctx.reply.await_args.args[0])
                    target.kick.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_timeout_rejects_duration_above_discord_limit(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.moderate_members = True
            ctx.guild.me.guild_permissions.moderate_members = True
            target.timeout = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@timeout("456", 40321);'
                    )
                    self.assertIn("1 to 40320 minutes", ctx.reply.await_args.args[0])
                    target.timeout.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_role_hierarchy_rejects_role_at_or_above_bot(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(
                Path(directory) / "db.sqlite3", bot_position=5, target_role_position=5
            )
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(ctx, script='@add_role("456", "Helpers");')
                    self.assertIn("bot's highest role must be above", ctx.reply.await_args.args[0])
                    target.add_roles.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_role_hierarchy_rejects_role_at_or_above_actor(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(
                Path(directory) / "db.sqlite3", actor_position=5, bot_position=20, target_role_position=5
            )
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(ctx, script='@add_role("456", "Helpers");')
                    self.assertIn("Your highest role must be above", ctx.reply.await_args.args[0])
                    target.add_roles.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_discord_forbidden_is_reported_without_leaking_exception(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            target.add_roles.side_effect = discord.Forbidden(MagicMock(status=403), "missing permission")
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(ctx, script='@add_role("456", "Helpers");')
                    self.assertIn("Discord refused 'give_role'", ctx.reply.await_args.args[0])
                finally:
                    await bot.close()

    async def test_discord_http_error_is_reported_to_script_author(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            target.add_roles.side_effect = discord.HTTPException(
                MagicMock(status=500), "temporary API failure"
            )
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(ctx, script='@add_role("456", "Helpers");')
                    self.assertIn("Discord rejected an action", ctx.reply.await_args.args[0])
                finally:
                    await bot.close()


    async def test_create_role_result_can_be_reused_for_role_assignment(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            created_role = FakeRole(31, "Helpers", 4)
            async def create_role(**kwargs):
                ctx.guild.roles.append(created_role)
                return created_role
            ctx.guild.create_role = AsyncMock(side_effect=create_role)
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script=(
                            'var helper_role.role.id = None; '
                            'set helper_role = @create_role("Helpers"); '
                            '@add_role("456", helper_role);'
                        ),
                    )
                    ctx.guild.create_role.assert_awaited_once()
                    target.add_roles.assert_awaited_once_with(
                        created_role, reason=f".exe by {ctx.author.id}"
                    )
                finally:
                    await bot.close()

    async def test_role_assignment_rejects_permissions_actor_does_not_have(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            privileged_role = FakeRole(31, "Ban Moderators", 4)
            privileged_role.permissions = discord.Permissions(ban_members=True)
            ctx.guild.roles.append(privileged_role)
            ctx.guild.get_role = lambda role_id: next(
                (role for role in ctx.guild.roles if role.id == role_id), None
            )
            ctx.author.guild_permissions.ban_members = False
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@add_role("456", "Ban Moderators");'
                    )
                    self.assertIn("cannot assign a role", ctx.reply.await_args.args[0])
                    self.assertIn("ban_members", ctx.reply.await_args.args[0])
                    target.add_roles.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_role_assignment_requires_manage_roles_permission(self):
        with TemporaryDirectory() as directory:
            ctx, target, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_roles = False
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@add_role("456", "Helpers");'
                    )
                    self.assertIn("Manage Roles", ctx.reply.await_args.args[0])
                    target.add_roles.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_create_role_cannot_grant_permissions_actor_does_not_have(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.guild.create_role = AsyncMock()
            # The actor has Manage Roles but not Ban Members. Without this
            # guard, they could create a ban-capable role and assign it onward.
            ctx.author.guild_permissions.ban_members = False
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@create_role("Helpers", "#5865F2", "ban_members");'
                    )
                    self.assertIn("cannot grant role permission", ctx.reply.await_args.args[0])
                    self.assertIn("ban_members", ctx.reply.await_args.args[0])
                    ctx.guild.create_role.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_create_role_rejects_administrator_permission(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.guild.create_role = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@create_role("Helpers", "#5865F2", "administrator");'
                    )
                    self.assertIn("administrator", ctx.reply.await_args.args[0])
                    ctx.guild.create_role.assert_not_awaited()
                finally:
                    await bot.close()


    async def test_create_category_cannot_grant_permissions_actor_does_not_have(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_channels = True
            ctx.author.guild_permissions.manage_messages = False
            ctx.guild.me.guild_permissions.manage_channels = True
            ctx.guild.default_role = FakeRole(1, "@everyone", 0, default=True)
            ctx.guild.create_category = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@create_category("restricted", "@everyone:manage_messages=allow");'
                    )
                    self.assertIn("cannot grant the 'manage_messages'", ctx.reply.await_args.args[0])
                    ctx.guild.create_category.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_create_channel_cannot_grant_permissions_actor_does_not_have(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_channels = True
            ctx.author.guild_permissions.manage_messages = False
            ctx.guild.me.guild_permissions.manage_channels = True
            ctx.guild.default_role = FakeRole(1, "@everyone", 0, default=True)
            ctx.guild.create_text_channel = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@create_channel("restricted", "", "@everyone:manage_messages=allow");'
                    )
                    self.assertIn("cannot grant the 'manage_messages'", ctx.reply.await_args.args[0])
                    ctx.guild.create_text_channel.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_create_channel_respects_actor_category_permissions(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_channels = True
            ctx.guild.me.guild_permissions.manage_channels = True
            category = SimpleNamespace(
                id=987, name="Restricted", overwrites={},
            )
            ctx.author.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=False
            )
            ctx.guild.me.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=True
            )
            ctx.guild.get_channel = lambda channel_id: category if channel_id == 987 else None
            ctx.guild.categories = [category]
            ctx.guild.create_text_channel = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.CategoryChannel", type(category)
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@create_channel("restricted-room", "987");'
                    )
                    self.assertIn("selected category", ctx.reply.await_args.args[0])
                    ctx.guild.create_text_channel.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_create_channel_respects_bot_category_permissions(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_channels = True
            ctx.guild.me.guild_permissions.manage_channels = True
            category = SimpleNamespace(
                id=987, name="Restricted", overwrites={},
            )
            ctx.author.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=True
            )
            ctx.guild.me.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=False
            )
            ctx.guild.get_channel = lambda channel_id: category if channel_id == 987 else None
            ctx.guild.categories = [category]
            ctx.guild.create_text_channel = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.CategoryChannel", type(category)
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@create_channel("restricted-room", "987");'
                    )
                    self.assertIn("bot needs", ctx.reply.await_args.args[0].lower())
                    ctx.guild.create_text_channel.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_create_channel_with_explicit_rules_preserves_private_category_acl(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_channels = True
            ctx.guild.me.guild_permissions.manage_channels = True
            everyone = FakeRole(1, "@everyone", 0, default=True)
            ctx.guild.default_role = everyone

            class FakeCategoryChannel:
                def __init__(self):
                    self.id = 987
                    self.name = "Private"
                    self.overwrites = {
                        everyone: discord.PermissionOverwrite(
                            view_channel=False,
                            send_messages=False,
                        )
                    }

            category = FakeCategoryChannel()
            ctx.author.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=True
            )
            ctx.guild.me.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=True
            )
            ctx.guild.get_channel = lambda channel_id: category if channel_id == 987 else None
            ctx.guild.categories = [category]
            ctx.guild.create_text_channel = AsyncMock()

            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.CategoryChannel", FakeCategoryChannel
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx,
                        script='@create_channel("private-help", "987", "@everyone:read_message_history=deny");',
                    )
                    ctx.guild.create_text_channel.assert_awaited_once()
                    applied = ctx.guild.create_text_channel.await_args.kwargs["overwrites"][everyone]
                    self.assertFalse(applied.view_channel)
                    self.assertFalse(applied.send_messages)
                    self.assertFalse(applied.read_message_history)
                finally:
                    await bot.close()

    async def test_create_channel_rejects_unsafe_inherited_category_overwrite(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.manage_channels = True
            ctx.author.guild_permissions.manage_messages = False
            ctx.guild.me.guild_permissions.manage_channels = True
            ctx.guild.default_role = FakeRole(1, "@everyone", 0, default=True)

            class FakeCategoryChannel:
                def __init__(self):
                    self.id = 987
                    self.name = "Existing"
                    self.overwrites = {
                        ctx.guild.default_role: discord.PermissionOverwrite(
                            manage_messages=True
                        )
                    }

            category = FakeCategoryChannel()
            ctx.author.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=True
            )
            ctx.guild.me.permissions_in = lambda target: SimpleNamespace(
                view_channel=True, manage_channels=True
            )
            ctx.guild.get_channel = lambda channel_id: category if channel_id == 987 else None
            ctx.guild.categories = [category]
            ctx.guild.create_text_channel = AsyncMock()
            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.CategoryChannel", FakeCategoryChannel
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@create_channel("restricted", "987");'
                    )
                    self.assertIn("cannot grant the 'manage_messages'", ctx.reply.await_args.args[0])
                    ctx.guild.create_text_channel.assert_not_awaited()
                finally:
                    await bot.close()

    async def test_delete_channel_rejects_category_id(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            category = SimpleNamespace(id=987, name="Important", delete=AsyncMock())
            ctx.guild.get_channel = lambda channel_id: category if channel_id == 987 else None
            # Reach the channel-type validation instead of failing the earlier
            # actor/bot permission checks in this mocked context.
            ctx.author.guild_permissions.manage_channels = True
            ctx.guild.me.guild_permissions.manage_channels = True

            class FakeTextChannel:
                pass

            with patch("exe_bot.bot.discord.Member", FakeMember), patch(
                "exe_bot.bot.discord.TextChannel", FakeTextChannel
            ):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script='@delete_channel("987");'
                    )
                    self.assertIn("Only text channels", ctx.reply.await_args.args[0])
                    category.delete.assert_not_awaited()
                finally:
                    await bot.close()



def test_discord_snowflake_parser_accepts_normal_ids_and_rejects_oversized_values():
    assert _discord_snowflake("12345678901234567890") == 12345678901234567890
    with pytest.raises(ScriptError, match="1 and 20 decimal digits"):
        _discord_snowflake("9" * 5000)



class TestOversizedDiscordIdentifiers(IsolatedAsyncioTestCase):
    async def test_ban_rejects_oversized_numeric_string_before_lookup(self):
        with TemporaryDirectory() as directory:
            ctx, _, bot = make_context(Path(directory) / "db.sqlite3")
            ctx.author.guild_permissions.ban_members = True
            ctx.guild.me.guild_permissions.ban_members = True
            oversized_id = "9" * 21
            with patch("exe_bot.bot.discord.Member", FakeMember):
                try:
                    await bot.get_command("exe").callback(
                        ctx, script=f'@ban("{oversized_id}", "reason");'
                    )
                    self.assertIn("20 decimal digits", ctx.reply.await_args.args[0])
                    ctx.guild.fetch_member.assert_not_awaited()
                finally:
                    await bot.close()
