"""Discord integration for the .exe scripting engine."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import time

import discord
from discord.ext import commands

from .config import Settings
from .language import DiscordAction, IfEquals, InputVariable, Instruction, ScriptError, SendMessage, expand_actions, parse_script
from .permissions import is_owner
from .storage import Database, StorageError

log = logging.getLogger(__name__)

HELP_TEXT = "\n".join([
    'Modern .exe syntax: var greeting.str = "Hello"; @send(greeting);',
    'Every instruction ends with a semicolon. Newlines are optional after semicolons.',
    'Blocks use braces: if (mode == "safe") { @send("allowed"); }',
    'Repeat: repeat(3) { @send("again"); } or for i in range(0, 5) { @send(f"{i}"); }',
    'Variables: var count.int = 3; set count = 4;',
    'Dictionaries: var config.dict = {"mode": "safe"}; var mode.str = config["mode"];',
    'Input: var username.input{str, "What is your username?"} = "";',
    'Moderation: @ban(user_id, "reason"); @kick(user_id, "reason"); @unban(user_id); @mute(user_id, 10); @unmute(user_id);',
    'Roles: @create_role("name"); @add_role(user_id, role); @remove_role(user_id, role); @delete_role(id_or_exact_name);',
    'Channels: @create_channel("name"); @delete_channel(id_or_exact_name); @slowmode(seconds); @clear(count);',
    'Messages: @send("message"); @send("message", "#channel");',
    'Compact syntax and native calls without @ are not supported. Only whitelisted users may run scripts; Discord permissions and role hierarchy still apply.',
    'Script control: !exe cancel stops your currently running script.',
    'Owner commands: !exe admin add @user, !exe admin remove @user, !exe admin list, !exe admin backup.'
])
_USER_ID = re.compile(r"^(?:<@!?(\d+)>|(\d+))$")
_CREATE_RE = re.compile(r"^create\s+([A-Za-z][A-Za-z0-9_-]{0,31})\s*::\s*(.+)$", re.IGNORECASE | re.DOTALL)
_NAME_COMMAND_RE = re.compile(r"^(run|delete)\s+([A-Za-z][A-Za-z0-9_-]{0,31})$", re.IGNORECASE)


def _discord_snowflake(raw: str) -> int:
    """Parse a Discord ID without allowing oversized decimal conversions."""
    if not re.fullmatch(r"\d{1,20}", str(raw)):
        raise ScriptError("Discord IDs must contain between 1 and 20 decimal digits.")
    return int(raw)


def _ensure_actor_can_manage_member(actor: discord.Member, guild: discord.Guild, member: discord.Member) -> None:
    """Enforce Discord's member hierarchy for role changes performed by the bot."""
    if guild.owner_id != actor.id and member.top_role >= actor.top_role:
        raise ScriptError(
            "Your highest role must be above the target member's highest role."
        )


def _ensure_channel_manage_permissions(
    actor: discord.Member,
    bot_member: discord.Member,
    channel: discord.abc.GuildChannel,
) -> None:
    """Require both the script author and bot to manage the target channel."""
    if not actor.permissions_in(channel).manage_channels:
        raise ScriptError(
            "You need the Discord 'Manage Channels' permission in the target channel."
        )
    if not bot_member.permissions_in(channel).manage_channels:
        raise ScriptError(
            "The bot needs the Discord 'Manage Channels' permission in the target channel."
        )


def _ensure_clear_history_permissions(
    actor: discord.Member,
    bot_member: discord.Member,
    channel: discord.abc.GuildChannel,
) -> None:
    """Require history access for both parties because purge reads channel history."""
    if not actor.permissions_in(channel).read_message_history:
        raise ScriptError(
            "You need the Discord 'Read Message History' permission in this channel to clear messages."
        )
    if not bot_member.permissions_in(channel).read_message_history:
        raise ScriptError(
            "The bot needs the Discord 'Read Message History' permission in this channel to clear messages."
        )


def _merge_channel_overwrites(
    inherited_overwrites: dict,
    explicit_overwrites: dict,
    actor_permissions: discord.Permissions,
) -> dict:
    """Preserve category ACLs while applying explicit channel-specific overrides."""
    merged = {
        target: discord.PermissionOverwrite.from_pair(*overwrite.pair())
        for target, overwrite in inherited_overwrites.items()
    }
    for target, explicit in explicit_overwrites.items():
        combined = merged.get(target, discord.PermissionOverwrite())
        for permission, decision in explicit:
            if decision is not None:
                setattr(combined, permission, decision)
        merged[target] = combined

    if not actor_permissions.administrator:
        for overwrite in merged.values():
            for permission, decision in overwrite:
                if decision is True and not getattr(actor_permissions, permission, False):
                    raise ScriptError(
                        f"You cannot grant the '{permission}' channel permission "
                        "because you do not have it yourself."
                    )
    return merged


def _uncertain_action_note(current_action: dict) -> str:
    """Warn when an interrupted Discord request may have been applied remotely."""
    if not current_action.get("remote_in_flight"):
        return ""
    action_name = current_action.get("name", "unknown")
    return (
        f" The current action ({action_name}) may or may not have been applied by Discord; "
        "check the server before retrying."
    )


def _partial_execution_note(completed_actions: int) -> str:
    """Explain already-applied side effects when a later script action fails."""
    if completed_actions <= 0:
        return ""
    noun = "action" if completed_actions == 1 else "actions"
    return (
        f" {completed_actions} {noun} completed before the failure; "
        "completed Discord changes cannot be rolled back automatically."
    )


def _strip_fence(source: str) -> str:
    cleaned = source.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        lines = cleaned.splitlines()
        return "\n".join(lines[1:-1]).strip()
    return cleaned


class ExeBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = settings.enable_members_intent
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.settings = settings
        self.db = Database(settings.database_path)
        # Keep references to active command tasks so shutdown can cancel scripts
        # that are waiting for user input or a Discord API response.
        self._script_tasks: set[asyncio.Task] = set()

    async def setup_hook(self) -> None:
        log.info(".exe scripting bot is starting")

    async def close(self) -> None:
        current_task = asyncio.current_task()
        active_tasks = [
            task for task in self._script_tasks
            if task is not current_task and not task.done()
        ]
        for task in active_tasks:
            task.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        try:
            await super().close()
        finally:
            await asyncio.to_thread(self.db.close)


def build_bot(settings: Settings) -> ExeBot:
    bot = ExeBot(settings)

    async def safe_reply(ctx: commands.Context, content: str, **kwargs) -> discord.Message:
        """Never parse script-derived or diagnostic text as a Discord mention."""
        kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        return await ctx.reply(content, **kwargs)

    @bot.event
    async def on_ready() -> None:
        log.info("Connected as %s (ID: %s)", bot.user, bot.user.id if bot.user else "unknown")

    async def execute_discord_action(ctx: commands.Context, action: DiscordAction) -> str | None:
        """Run one explicitly supported Discord action after checking native permissions."""
        if ctx.guild is None:
            raise ScriptError("Discord administration functions only work inside a server.")
        guild = ctx.guild
        actor = ctx.author
        name, args = action.name, action.arguments
        if name in {"guilds_roles", "guilds_members", "guilds_channels", "guilds_categories"}:
            if not isinstance(actor, discord.Member):
                raise ScriptError("Could not verify your server permissions.")
            if name == "guilds_roles":
                entries = [f"{role.name} (ID: {role.id})" for role in sorted(guild.roles, key=lambda item: item.position, reverse=True)]
            elif name == "guilds_members":
                if not (actor.guild_permissions.administrator or actor.guild_permissions.manage_guild):
                    raise ScriptError("You need the Discord 'Manage Server' permission to list server members.")
                try:
                    members = [member async for member in guild.fetch_members(limit=100)]
                except discord.Forbidden as exc:
                    raise ScriptError("Could not list members. Enable Server Members Intent in the Discord Developer Portal and restart the bot.") from exc
                entries = [f"{member.display_name} (ID: {member.id})" for member in members]
            elif name == "guilds_channels":
                visible = (
                    channel for channel in guild.channels
                    if not isinstance(channel, discord.CategoryChannel)
                    and actor.permissions_in(channel).view_channel
                )
                entries = [f"#{channel.name} (ID: {channel.id})" for channel in sorted(visible, key=lambda item: item.position)]
            else:
                visible = (
                    category for category in guild.categories
                    if actor.permissions_in(category).view_channel
                )
                entries = [f"{category.name} (ID: {category.id})" for category in sorted(visible, key=lambda item: item.position)]
            safe_entries = [entry.replace("@", "@\u200b") for entry in entries]
            suffix = "\n… list limited to 100 entries." if name == "guilds_members" and len(entries) >= 100 else ""
            result = ("\n".join(safe_entries) if safe_entries else "(no entries)") + suffix
            if len(result) > 1700:
                result = result[:1690] + "\n… result truncated."
            return result
        if not isinstance(actor, discord.Member):
            raise ScriptError("Could not verify your server permissions.")
        bot_member = guild.me
        if bot_member is None:
            raise ScriptError("Could not verify the bot's server permissions.")

        permission_by_action = {
            "ban": "ban_members", "unban": "ban_members",
            "kick": "kick_members", "timeout": "moderate_members",
            "untimeout": "moderate_members", "give_role": "manage_roles",
            "remove_role": "manage_roles", "create_role": "manage_roles",
            "delete_role": "manage_roles", "create_category": "manage_channels", "create_channel": "manage_channels",
            "delete_channel": "manage_channels", "slowmode": "manage_channels",
            "clear": "manage_messages",
        }
        required = permission_by_action[name]
        # Discord administrators implicitly have every guild permission. Check the
        # administrator flag explicitly as a safeguard against permission-flag quirks.
        actor_permissions = actor.guild_permissions
        bot_permissions = bot_member.guild_permissions
        if name in {"slowmode", "clear"}:
            # These actions affect one channel. Guild-level permissions alone
            # ignore channel overwrites and could let a user bypass a channel deny.
            actor_effective_permissions = actor.permissions_in(ctx.channel)
            bot_effective_permissions = bot_member.permissions_in(ctx.channel)
            if not getattr(actor_effective_permissions, required, False):
                raise ScriptError(
                    f"You need the Discord '{required.replace('_', ' ').title()}' permission in this channel."
                )
            if not getattr(bot_effective_permissions, required, False):
                raise ScriptError(
                    f"The bot needs the Discord '{required.replace('_', ' ').title()}' permission in this channel."
                )
            if name == "clear":
                _ensure_clear_history_permissions(actor, bot_member, ctx.channel)
        else:
            if not (actor_permissions.administrator or getattr(actor_permissions, required, False)):
                raise ScriptError(f"You need the Discord '{required.replace('_', ' ').title()}' permission.")
            if not (bot_permissions.administrator or getattr(bot_permissions, required, False)):
                raise ScriptError(f"The bot needs the Discord '{required.replace('_', ' ').title()}' permission.")

        def target_id(raw: str | int) -> int:
            match = _USER_ID.fullmatch(str(raw))
            if match is None:
                raise ScriptError("Use a Discord ID or member mention for this target.")
            return _discord_snowflake(match.group(1) or match.group(2))

        reason = str(args[1]) if len(args) > 1 else f".exe script by {actor} ({actor.id})"
        if name in {"ban", "unban", "kick", "timeout", "untimeout"} and len(reason) > 512:
            raise ScriptError("Moderation audit-log reasons must be 512 characters or fewer.")
        if name in {"give_role", "remove_role"}:
            member_id = target_id(args[0])
            raw_role = str(args[1]).strip()
            role_mention = re.fullmatch(r"<@&(\d+)>", raw_role)
            at_role_id = re.fullmatch(r"@(\d+)", raw_role)
            role_id = role_mention.group(1) if role_mention else (
                at_role_id.group(1) if at_role_id else raw_role
            )
            role = guild.get_role(_discord_snowflake(role_id)) if role_id.isdigit() else discord.utils.get(guild.roles, name=raw_role)
            if role is None:
                raise ScriptError("Could not find that role by ID or exact name.")
            try:
                member = guild.get_member(member_id) or await guild.fetch_member(member_id)
            except discord.NotFound as exc:
                raise ScriptError("That member is not currently in this server.") from exc
            except discord.Forbidden as exc:
                raise ScriptError("Could not look up that member; check the bot's server access.") from exc
            if role.is_default():
                raise ScriptError("The @everyone role cannot be assigned or removed this way.")
            _ensure_actor_can_manage_member(actor, guild, member)
            if name == "give_role" and not actor_permissions.administrator:
                role_permissions = role.permissions
                missing_permissions = sorted(
                    permission
                    for permission, enabled in role_permissions
                    if enabled and not getattr(actor_permissions, permission, False)
                )
                if missing_permissions:
                    raise ScriptError(
                        "You cannot assign a role that grants permissions you do not have: "
                        + ", ".join(missing_permissions) + "."
                    )
            if role >= bot_member.top_role:
                raise ScriptError("The bot's highest role must be above the target role.")
            if guild.owner_id != actor.id and role >= actor.top_role:
                raise ScriptError("Your highest role must be above the target role.")
            if name == "give_role":
                await member.add_roles(role, reason=f".exe by {actor.id}")
            else:
                await member.remove_roles(role, reason=f".exe by {actor.id}")
            return
        if name in {"ban", "unban", "kick", "timeout", "untimeout"}:
            user_id = target_id(args[0])
            member = guild.get_member(user_id)
            if member is None and name != "unban":
                # Members intent/cache may be unavailable, even when the user is
                # visibly in the server. Fetch the member directly before refusing.
                try:
                    member = await guild.fetch_member(user_id)
                except discord.NotFound:
                    member = None
                except discord.Forbidden as exc:
                    raise ScriptError("Could not look up that member; check the bot's server access.") from exc
            if name == "unban":
                try:
                    user = await bot.fetch_user(user_id)
                    await guild.unban(user, reason=reason)
                except discord.NotFound as exc:
                    raise ScriptError("That user is not banned or could not be found.") from exc
                return
            if member is None:
                if name == "ban":
                    try:
                        user = await bot.fetch_user(user_id)
                    except discord.NotFound as exc:
                        raise ScriptError("Could not find that Discord user.") from exc
                    await guild.ban(user, reason=reason, delete_message_seconds=0)
                    return
                raise ScriptError("That member is not currently in this server.")
            if member.id == actor.id or member.id == bot_member.id:
                raise ScriptError("You cannot target yourself or the bot.")
            if guild.owner_id != actor.id and member.top_role >= actor.top_role:
                raise ScriptError("Discord role hierarchy prevents you from targeting that member.")
            if member.top_role >= bot_member.top_role:
                raise ScriptError("The bot's role must be higher than the target member's role.")
            if name == "ban":
                await guild.ban(member, reason=reason, delete_message_seconds=0)
            elif name == "kick":
                await member.kick(reason=reason)
            elif name == "timeout":
                minutes = args[1]
                if not isinstance(minutes, int) or not 1 <= minutes <= 40320:
                    raise ScriptError("timeout duration must be an integer from 1 to 40320 minutes.")
                await member.timeout(discord.utils.utcnow() + timedelta(minutes=minutes), reason=f".exe by {actor.id}")
            else:
                await member.timeout(None, reason=f".exe by {actor.id}")
            return

        if name == "create_role":
            role_name = str(args[0]).strip()
            if not role_name or len(role_name) > 100:
                raise ScriptError("Role name must contain 1 to 100 characters.")

            role_color = discord.Color.default()
            if len(args) >= 2:
                raw_color = str(args[1]).strip()
                if not re.fullmatch(r"#?[0-9A-Fa-f]{6}", raw_color):
                    raise ScriptError('Role color must be a hex color like "#5865F2".')
                role_color = discord.Color(int(raw_color.removeprefix("#"), 16))

            # Keep role permissions explicit and limited; do not allow administrator.
            allowed_role_permissions = {
                "view_channel", "send_messages", "read_message_history",
                "embed_links", "attach_files", "add_reactions", "use_external_emojis",
                "connect", "speak", "stream", "use_voice_activation",
                "manage_messages", "manage_nicknames", "kick_members", "ban_members",
                "moderate_members", "view_audit_log",
            }
            role_permissions = discord.Permissions.none()
            if len(args) >= 3:
                raw_permissions = str(args[2]).strip()
                if raw_permissions:
                    requested = [permission.strip().lower() for permission in raw_permissions.split(",")]
                    if any(not permission for permission in requested):
                        raise ScriptError("Separate role permissions with commas, without empty entries.")
                    requested_permissions = set(requested)
                    unsupported = sorted(requested_permissions - allowed_role_permissions)
                    if unsupported:
                        raise ScriptError(
                            "Unsupported role permission(s): " + ", ".join(unsupported)
                            + ". 'administrator' and other high-risk permissions are not allowed."
                        )
                    # Manage Roles alone must not let a script author manufacture
                    # permissions they do not personally hold, then assign that role
                    # to themselves or another member.
                    if not actor_permissions.administrator:
                        missing = sorted(
                            permission for permission in requested_permissions
                            if not getattr(actor_permissions, permission, False)
                        )
                        if missing:
                            raise ScriptError(
                                "You cannot grant role permission(s) you do not have: "
                                + ", ".join(missing) + "."
                            )
                    for permission in requested_permissions:
                        setattr(role_permissions, permission, True)

            created_role = await guild.create_role(
                name=role_name,
                colour=role_color,
                permissions=role_permissions,
                reason=f".exe by {actor.id}",
            )
            # The @ID form also lets f-strings turn the new role into a mention.
            return f"@{created_role.id}"
        elif name == "delete_role":
            raw = str(args[0])
            role = guild.get_role(_discord_snowflake(raw)) if raw.isdigit() else discord.utils.get(guild.roles, name=raw)
            if role is None:
                raise ScriptError("Could not find that role by ID or exact name.")
            if role.is_default() or role >= bot_member.top_role or (guild.owner_id != actor.id and role >= actor.top_role):
                raise ScriptError("Discord role hierarchy prevents deleting that role.")
            await role.delete(reason=f".exe by {actor.id}")
        elif name == "create_category":
            category_name = str(args[0]).strip()
            if not category_name or len(category_name) > 100:
                raise ScriptError("Category name must contain 1 to 100 characters.")

            overwrites = {}
            if len(args) >= 2 and str(args[1]).strip():
                allowed_channel_permissions = {
                    "view_channel", "send_messages", "read_message_history",
                    "embed_links", "attach_files", "add_reactions", "use_external_emojis",
                    "manage_messages", "manage_channels", "connect", "speak", "stream",
                    "use_voice_activation", "send_messages_in_threads",
                    "create_public_threads", "create_private_threads", "send_polls",
                }
                # Format: "@everyone:view_channel=deny, Moderators:view_channel=allow"
                for entry in str(args[1]).split(","):
                    entry = entry.strip()
                    match = re.fullmatch(r"(.+?):([a-z_]+)=(allow|deny)", entry, re.IGNORECASE)
                    if not match:
                        raise ScriptError(
                            'Category permissions use "role:permission=allow|deny", '
                            'for example "@everyone:view_channel=deny".'
                        )
                    target_name, permission, decision = match.groups()
                    target_name = target_name.strip()
                    permission = permission.lower()
                    decision = decision.lower()
                    if permission not in allowed_channel_permissions:
                        raise ScriptError(f"Unsupported category permission: {permission}.")
                    if (
                        decision == "allow"
                        and not actor_permissions.administrator
                        and not getattr(actor_permissions, permission, False)
                    ):
                        raise ScriptError(
                            f"You cannot grant the '{permission}' channel permission "
                            "because you do not have it yourself."
                        )
                    if target_name == "@everyone":
                        target = guild.default_role
                    elif target_name.isdigit():
                        target = guild.get_role(_discord_snowflake(target_name))
                    else:
                        target = discord.utils.get(guild.roles, name=target_name)
                    if target is None:
                        raise ScriptError(f"Could not find category permission target role: {target_name}.")
                    overwrite = overwrites.setdefault(target, discord.PermissionOverwrite())
                    setattr(overwrite, permission, decision == "allow")

            created_category = await guild.create_category(
                category_name,
                overwrites=overwrites,
                reason=f".exe by {actor.id}",
            )
            return str(created_category.id)
        elif name == "create_channel":
            channel_name = str(args[0]).strip()
            if not channel_name or len(channel_name) > 100:
                raise ScriptError("Channel name must contain 1 to 100 characters.")

            category = None
            if len(args) >= 2 and str(args[1]).strip():
                raw_category = str(args[1]).strip()
                category = guild.get_channel(_discord_snowflake(raw_category)) if raw_category.isdigit() else discord.utils.get(
                    guild.categories, name=raw_category
                )
                if not isinstance(category, discord.CategoryChannel):
                    # A category created by the previous action may not yet be
                    # present in the local guild cache. Refresh once before refusing.
                    try:
                        channels = await guild.fetch_channels()
                        category = next(
                            (
                                channel for channel in channels
                                if isinstance(channel, discord.CategoryChannel)
                                and (
                                    channel.id == _discord_snowflake(raw_category)
                                    if raw_category.isdigit()
                                    else channel.name == raw_category
                                )
                            ),
                            None,
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        category = None
                    if not isinstance(category, discord.CategoryChannel):
                        raise ScriptError(
                            "Category must be an existing category ID or exact name. "
                            "When using a loop, ensure the generated category name matches exactly."
                        )

            if category is not None:
                # A category's overwrites are the ACL boundary inherited by
                # channels created inside it. Do not let a server-level
                # Manage Channels grant bypass a category-specific deny.
                actor_category_permissions = actor.permissions_in(category)
                bot_category_permissions = bot_member.permissions_in(category)
                if not actor_category_permissions.view_channel:
                    raise ScriptError("You cannot create a channel in a category you cannot view.")
                if not actor_category_permissions.manage_channels:
                    raise ScriptError("You need the Discord 'Manage Channels' permission in the selected category.")
                if not bot_category_permissions.view_channel:
                    raise ScriptError("The bot cannot create a channel in a category it cannot view.")
                if not bot_category_permissions.manage_channels:
                    raise ScriptError("The bot needs the Discord 'Manage Channels' permission in the selected category.")

            explicit_overwrites = {}
            if len(args) >= 3 and str(args[2]).strip():
                allowed_channel_permissions = {
                    "view_channel", "send_messages", "read_message_history",
                    "embed_links", "attach_files", "add_reactions", "use_external_emojis",
                    "manage_messages", "manage_channels",
                    "connect", "speak", "stream", "use_voice_activation",
                    "send_messages_in_threads", "create_public_threads",
                    "create_private_threads", "send_polls",
                }
                # Format: "@everyone:view_channel=deny, Moderators:send_messages=allow"
                # Entries target @everyone or an existing role by exact name / ID.
                for entry in str(args[2]).split(","):
                    entry = entry.strip()
                    match = re.fullmatch(r"(.+?):([a-z_]+)=(allow|deny)", entry, re.IGNORECASE)
                    if not match:
                        raise ScriptError(
                            'Channel permissions use "role:permission=allow|deny", '
                            'for example "@everyone:view_channel=deny".'
                        )
                    target_name, permission, decision = match.groups()
                    target_name = target_name.strip()
                    permission = permission.lower()
                    decision = decision.lower()
                    if permission not in allowed_channel_permissions:
                        raise ScriptError(f"Unsupported channel permission: {permission}.")
                    if target_name == "@everyone":
                        target = guild.default_role
                    elif target_name.isdigit():
                        target = guild.get_role(_discord_snowflake(target_name))
                    else:
                        target = discord.utils.get(guild.roles, name=target_name)
                    if target is None:
                        raise ScriptError(f"Could not find channel permission target role: {target_name}.")
                    overwrite = explicit_overwrites.setdefault(target, discord.PermissionOverwrite())
                    setattr(overwrite, permission, decision == "allow")

            # Explicit channel rules modify the category ACLs; they must not erase
            # unrelated inherited restrictions (for example a private category's
            # @everyone:view_channel=deny rule).
            overwrites = _merge_channel_overwrites(
                category.overwrites if category is not None else {},
                explicit_overwrites,
                actor_permissions,
            )

            created_channel = await guild.create_text_channel(
                channel_name,
                category=category,
                overwrites=overwrites,
                reason=f".exe by {actor.id}",
            )
            # The #ID token is resolved to a real Discord channel mention by @send.
            return str(created_channel.id)
        elif name == "delete_channel":
            raw = str(args[0])
            channel = guild.get_channel(_discord_snowflake(raw)) if raw.isdigit() else discord.utils.get(guild.text_channels, name=raw)
            if channel is None:
                raise ScriptError("Could not find that text channel by ID or exact name.")
            if not isinstance(channel, discord.TextChannel):
                raise ScriptError("Only text channels can be deleted with @delete_channel.")
            _ensure_channel_manage_permissions(actor, bot_member, channel)
            await channel.delete(reason=f".exe by {actor.id}")
        elif name == "slowmode":
            seconds = args[0]
            if not isinstance(seconds, int) or not 0 <= seconds <= 21600:
                raise ScriptError("slowmode must be an integer from 0 to 21600 seconds.")
            if not isinstance(ctx.channel, discord.TextChannel):
                raise ScriptError("slowmode only works in a text channel.")
            await ctx.channel.edit(slowmode_delay=seconds, reason=f".exe by {actor.id}")
        elif name == "clear":
            count = args[0]
            if not isinstance(count, int) or not 1 <= count <= 100:
                raise ScriptError("clear accepts an integer from 1 to 100.")
            if not isinstance(ctx.channel, discord.TextChannel):
                raise ScriptError("clear only works in a text channel.")
            await ctx.channel.purge(limit=count, reason=f".exe by {actor.id}")

    # Bound simultaneous executions so one busy server or a single user cannot
    # consume all bot workers with long-running scripts.
    max_concurrent_scripts = 3
    active_script_users: set[int] = set()
    active_script_tasks: dict[int, asyncio.Task] = {}
    active_script_states: dict[int, dict] = {}

    async def _run_source(ctx: commands.Context, source: str) -> bool:
        try:
            instructions = parse_script(source, max_actions=settings.max_script_actions)
            actions = expand_actions(instructions)
        except ScriptError as exc:
            await safe_reply(ctx, f"Syntax error: {exc}", mention_author=False)
            return False

        current_action = {
            "index": 0,
            "name": "not started",
            "completed": 0,
            "in_flight": False,
            "remote_in_flight": False,
        }
        active_script_states[ctx.author.id] = current_action
        runtime_variables: dict[str, str] = {}
        user_input_variables: set[str] = set()
        log.info(".exe script parsed: %d actions (channel=%s actor=%s timeout=%ss)",
                 len(actions), ctx.channel.id, ctx.author.id, settings.script_timeout_seconds)

        script_messages_sent = 0

        async def send_script_message(destination, content: str, **kwargs) -> None:
            nonlocal script_messages_sent
            if script_messages_sent >= settings.max_script_messages:
                raise ScriptError(
                    f"This script reached its message limit ({settings.max_script_messages}). "
                    "Split the work across multiple executions or raise MAX_SCRIPT_MESSAGES in the bot configuration."
                )
            current_action["remote_in_flight"] = True
            await destination.send(content, **kwargs)
            current_action["remote_in_flight"] = False
            script_messages_sent += 1

        async def execute_actions(action_list: list[Instruction] = actions) -> None:
            for index, action in enumerate(action_list, start=1):
                # Re-check whitelist membership at every action boundary. An action
                # already in flight is allowed to settle, but revocation prevents
                # subsequent script actions from starting.
                if not is_owner(ctx.author.id, settings):
                    authorized = await asyncio.to_thread(bot.db.is_whitelisted, ctx.author.id)
                    if not authorized:
                        raise ScriptError(
                            "Your permission to run scripts was revoked during execution. "
                            "No further actions will be started."
                        )
                action_name = (
                    "input" if isinstance(action, InputVariable)
                    else "send" if isinstance(action, SendMessage)
                    else "if" if isinstance(action, IfEquals)
                    else action.name
                )
                current_action.update(index=index, name=action_name, in_flight=True)
                started = time.monotonic()
                log.info(".exe action %d/%d starting: %s (channel=%s actor=%s)",
                         index, len(actions), action_name, ctx.channel.id, ctx.author.id)
                try:
                    if isinstance(action, IfEquals):
                        if action.variable_name is None:
                            raise ScriptError("Invalid deferred condition: missing variable name.")
                        if action.variable_name in runtime_variables:
                            runtime_value = runtime_variables[action.variable_name]
                            expected_value = action.expected
                            if isinstance(expected_value, str):
                                for variable_name, variable_value in runtime_variables.items():
                                    expected_value = expected_value.replace(
                                        f"__EXE_VAR_{variable_name}__", variable_value
                                    )
                            matched = runtime_value == str(expected_value)
                        else:
                            matched = bool(action.matched)
                        branch = action.body if matched else action.else_body
                        await execute_actions(expand_actions(list(branch)))
                    elif isinstance(action, InputVariable):
                        await send_script_message(ctx.channel, action.question)
                        def check(message: discord.Message) -> bool:
                            return message.author.id == ctx.author.id and message.channel.id == ctx.channel.id and not message.author.bot
                        try:
                            answer = await bot.wait_for("message", check=check, timeout=settings.script_timeout_seconds)
                        except asyncio.TimeoutError as exc:
                            raise ScriptError(f"Input '{action.name}' timed out while waiting for your reply.") from exc
                        if len(answer.content) > 1800:
                            raise ScriptError("Input response is too long (maximum 1800 characters).")
                        # User input is plain text and must never trigger role pings.
                        runtime_variables[action.name] = answer.content
                        user_input_variables.add(action.name)
                    elif isinstance(action, SendMessage):
                        target = ctx.channel
                        if action.channel is not None:
                            if ctx.guild is None:
                                raise ScriptError("Target-channel sends only work inside a server.")
                            raw_target = action.channel.removeprefix("#")
                            target = (ctx.guild.get_channel(_discord_snowflake(raw_target)) if raw_target.isdigit()
                                      else discord.utils.get(ctx.guild.text_channels, name=raw_target))
                            if not isinstance(target, discord.TextChannel):
                                raise ScriptError("Could not find the target text channel by ID or exact name.")
                            if not isinstance(ctx.author, discord.Member):
                                raise ScriptError("Could not verify your permissions in the target channel.")
                            actor_channel_permissions = ctx.author.permissions_in(target)
                            if not actor_channel_permissions.view_channel:
                                raise ScriptError("You cannot send to a channel you are not allowed to view.")
                            if not actor_channel_permissions.send_messages:
                                raise ScriptError("You need the 'Send Messages' permission in the target channel.")
                            bot_member = ctx.guild.me
                            if bot_member is None or not bot_member.permissions_in(target).send_messages:
                                raise ScriptError("The bot needs the 'Send Messages' permission in the target channel.")
                        content = action.text
                        for variable_name, variable_value in runtime_variables.items():
                            # Only user-supplied input is untrusted; native action results may
                            # intentionally contain an internal role-ID token for mention resolution.
                            safe_value = (
                                variable_value.replace("@", "@\u200b")
                                if variable_name in user_input_variables
                                else variable_value
                            )
                            content = content.replace(f"__EXE_VAR_{variable_name}__", safe_value)
                        allowed_roles = []
                        if action.role_mentions:
                            if ctx.guild is None:
                                raise ScriptError("Role mentions only work inside a server.")
                            # Match exact role names longest-first, including names with spaces.
                            for role in sorted(ctx.guild.roles, key=lambda item: len(item.name), reverse=True):
                                token = f"@{role.name}"
                                if token not in content:
                                    continue  # cheap substring check before building a regex
                                # Match the whole role token, never a prefix such as @Mod in @Moderator.
                                pattern = re.compile(r"(?<![\w@])" + re.escape(token) + r"(?!\w)")
                                if pattern.search(content):
                                    if not getattr(role, "mentionable", False):
                                        actor_permissions = getattr(ctx.author, "guild_permissions", None)
                                        actor_can_mention = bool(
                                            getattr(actor_permissions, "mention_everyone", False)
                                        )
                                        bot_member = ctx.guild.me
                                        bot_permissions = getattr(bot_member, "guild_permissions", None)
                                        bot_can_mention = bool(
                                            getattr(bot_permissions, "mention_everyone", False)
                                        )
                                        if not actor_can_mention or not bot_can_mention:
                                            raise ScriptError(
                                                f"The role '{role.name}' is not mentionable. "
                                                "The author and bot both need 'Mention Everyone' to ping it."
                                            )
                                    content = pattern.sub(lambda _: role.mention, content)
                                    if role not in allowed_roles:
                                        allowed_roles.append(role)
                            # Numeric IDs are accepted as explicit role references.
                            role_id_pattern = re.compile(r"(?<!\w)@([0-9]{15,22})(?!\d)")
                            def replace_role_id(match: re.Match[str]) -> str:
                                role = ctx.guild.get_role(_discord_snowflake(match.group(1)))
                                if role is None:
                                    return match.group(0)
                                if not getattr(role, "mentionable", False):
                                    actor_permissions = getattr(ctx.author, "guild_permissions", None)
                                    actor_can_mention = bool(
                                        getattr(actor_permissions, "mention_everyone", False)
                                    )
                                    bot_member = ctx.guild.me
                                    bot_permissions = getattr(bot_member, "guild_permissions", None)
                                    bot_can_mention = bool(
                                        getattr(bot_permissions, "mention_everyone", False)
                                    )
                                    if not actor_can_mention or not bot_can_mention:
                                        raise ScriptError(
                                            f"The role '{role.name}' is not mentionable. "
                                            "The author and bot both need 'Mention Everyone' to ping it."
                                        )
                                if role not in allowed_roles:
                                    allowed_roles.append(role)
                                return role.mention
                            content = role_id_pattern.sub(replace_role_id, content)
                        if action.channel_mentions:
                            if ctx.guild is None:
                                raise ScriptError("Channel mentions only work inside a server.")
                            channel_id_pattern = re.compile(r"(?<!\w)#([0-9]{15,22})(?!\d)")
                            def replace_channel_id(match: re.Match[str]) -> str:
                                channel_obj = ctx.guild.get_channel(_discord_snowflake(match.group(1)))
                                if channel_obj is None:
                                    return match.group(0)
                                return channel_obj.mention
                            content = channel_id_pattern.sub(replace_channel_id, content)
                        await send_script_message(
                            target,
                            content,
                            allowed_mentions=discord.AllowedMentions(
                                everyone=False, users=False, roles=allowed_roles, replied_user=False
                            ),
                        )
                    elif isinstance(action, DiscordAction):
                        try:
                            resolved_arguments = []
                            for argument in action.arguments:
                                if isinstance(argument, str):
                                    for variable_name, variable_value in runtime_variables.items():
                                        argument = argument.replace(f"__EXE_VAR_{variable_name}__", variable_value)
                                resolved_arguments.append(argument)
                            action = DiscordAction(action.name, tuple(resolved_arguments), action.result_variable)
                            current_action["remote_in_flight"] = True
                            action_result = await execute_discord_action(ctx, action)
                            current_action["remote_in_flight"] = False
                            if action.result_variable and action_result is not None:
                                runtime_variables[action.result_variable] = action_result
                        except discord.Forbidden as exc:
                            log.warning(
                                "Discord denied .exe action %s in guild %s (channel %s), actor %s, target args %r: %s",
                                action.name, ctx.guild.id if ctx.guild else "DM", ctx.channel.id,
                                ctx.author.id, action.arguments, getattr(exc, "text", str(exc)),
                            )
                            raise ScriptError(
                                f"Discord refused '{action.name}'. Verify the bot's permissions and role hierarchy. "
                                "Check the bot logs for details."
                            ) from exc
                    if isinstance(action, (InputVariable, SendMessage, DiscordAction)):
                        current_action["completed"] = int(current_action["completed"]) + 1
                    current_action["in_flight"] = False
                finally:
                    log.info(".exe action %d/%d finished: %s (elapsed=%.2fs, channel=%s actor=%s)",
                             index, len(actions), action_name, time.monotonic() - started,
                             ctx.channel.id, ctx.author.id)

        try:
            await asyncio.wait_for(execute_actions(), timeout=settings.script_timeout_seconds)
            try:
                await ctx.message.add_reaction("✅")
            except discord.HTTPException as exc:
                # The script has already completed; a missing reaction permission or
                # transient Discord error must not turn a successful run into a failure.
                log.warning(
                    "Could not add .exe success reaction (channel=%s actor=%s status=%s): %s",
                    ctx.channel.id, ctx.author.id, getattr(exc, "status", "unknown"),
                    getattr(exc, "text", str(exc)),
                )
            return True
        except TimeoutError:
            log.warning(
                ".exe script timed out after %ss at action %s/%s; completed=%s (channel=%s actor=%s)",
                settings.script_timeout_seconds, current_action["index"], len(actions),
                current_action["completed"], ctx.channel.id, ctx.author.id,
            )
            await safe_reply(ctx, 
                "Script stopped: execution time limit reached."
                + _partial_execution_note(current_action["completed"])
                + _uncertain_action_note(current_action),
                mention_author=False,
            )
        except ScriptError as exc:
            await safe_reply(ctx, 
                f"Action refused: {exc}{_partial_execution_note(current_action['completed'])}",
                mention_author=False,
            )
        except discord.Forbidden as exc:
            log.warning(
                "Discord denied .exe action outside its action handler in guild %s (channel %s), actor %s: %s",
                ctx.guild.id if ctx.guild else "DM",
                ctx.channel.id,
                ctx.author.id,
                getattr(exc, "text", str(exc)),
            )
            await safe_reply(ctx, 
                "Discord refused this action. Check the bot's effective permissions and role hierarchy; "
                "details were written to the bot log."
                + _partial_execution_note(current_action["completed"]),
                mention_author=False,
            )
        except discord.HTTPException as exc:
            log.warning(
                ".exe script received Discord HTTP error at action %s/%s (channel=%s actor=%s): %s",
                current_action["index"], len(actions), ctx.channel.id, ctx.author.id,
                getattr(exc, "text", str(exc)),
            )
            await safe_reply(ctx, 
                "Discord rejected an action in this script; details were written to the bot log."
                + _partial_execution_note(current_action["completed"])
                + _uncertain_action_note(current_action),
                mention_author=False,
            )
        except Exception:
            log.exception(
                ".exe script failed unexpectedly at action %s/%s (channel=%s actor=%s)",
                current_action["index"], len(actions), ctx.channel.id, ctx.author.id,
            )
            await safe_reply(ctx, 
                "Script failed unexpectedly; details were written to the bot log."
                + _partial_execution_note(current_action["completed"])
                + _uncertain_action_note(current_action),
                mention_author=False,
            )
        return False

    async def run_source(ctx: commands.Context, source: str) -> bool:
        user_id = ctx.author.id
        # Revalidate immediately before reserving an execution slot. Saved-script
        # lookup and other awaited work may have occurred since command entry.
        if not is_owner(user_id, settings):
            authorized = await asyncio.to_thread(bot.db.is_whitelisted, user_id)
            if not authorized:
                await safe_reply(ctx, 
                    "Access denied: your permission to run scripts has been revoked.",
                    mention_author=False,
                )
                return False
        if user_id in active_script_users:
            await safe_reply(ctx, 
                "You already have a script running. Wait for it to finish before starting another.",
                mention_author=False,
            )
            return False
        if len(active_script_users) >= max_concurrent_scripts:
            await safe_reply(ctx, 
                f"The bot is currently running the maximum of {max_concurrent_scripts} scripts. Try again shortly.",
                mention_author=False,
            )
            return False

        # No await occurs between the checks and insertion, so this reservation
        # is atomic with respect to other asyncio tasks on the event loop.
        active_script_users.add(user_id)
        current_task = asyncio.current_task()
        if current_task is not None:
            bot._script_tasks.add(current_task)
            active_script_tasks[user_id] = current_task
        try:
            return await _run_source(ctx, source)
        finally:
            active_script_users.discard(user_id)
            active_script_states.pop(user_id, None)
            if current_task is not None:
                bot._script_tasks.discard(current_task)
                if active_script_tasks.get(user_id) is current_task:
                    active_script_tasks.pop(user_id, None)

    @bot.command(name="exe")
    async def exe_command(ctx: commands.Context, *, script: str = "") -> None:
        """Run a script or use script-storage / owner-only admin commands."""
        cleaned = script.strip()

        # Owner-only access management is handled before the script whitelist check.
        if cleaned.lower().startswith("admin"):
            if not is_owner(ctx.author.id, settings):
                await safe_reply(ctx, 
                    "Access denied: only the configured owner can manage the whitelist.",
                    mention_author=False,
                )
                return

            if cleaned.lower() == "admin list":
                ids = await asyncio.to_thread(bot.db.list_whitelist)
                if not ids:
                    response = "Whitelist is empty."
                else:
                    visible = ids[:50]
                    response = "Whitelisted user IDs: " + ", ".join(map(str, visible))
                    if len(ids) > len(visible):
                        response += f" (and {len(ids) - len(visible)} more)"
                await safe_reply(ctx, response, mention_author=False)
                return

            if cleaned.lower() == "admin backup":
                backup_directory = Path(settings.database_path).expanduser().parent / "backups"
                filename = datetime.now(timezone.utc).strftime("exe-%Y%m%dT%H%M%S-%fZ.sqlite3")
                try:
                    backup_path = await asyncio.to_thread(
                        bot.db.backup, backup_directory / filename
                    )
                except (StorageError, OSError) as exc:
                    log.exception("Owner-requested SQLite backup failed (owner=%s)", ctx.author.id)
                    await safe_reply(ctx, f"Database backup failed: {exc}", mention_author=False)
                    return
                log.info("SQLite backup created: %s (owner=%s)", backup_path, ctx.author.id)
                await safe_reply(ctx, 
                    f"SQLite backup created: backups/{backup_path.name}. "
                    "Copy it off the host or persistent volume for disaster recovery.",
                    mention_author=False,
                )
                return

            match = re.fullmatch(r"admin\s+(add|remove)\s+(\S+)", cleaned, flags=re.IGNORECASE)
            if match:
                operation, raw_user_id = match.groups()
                id_match = _USER_ID.fullmatch(raw_user_id)
                if id_match is None:
                    await safe_reply(ctx, 
                        "Usage: !exe admin add @user or !exe admin remove @user.",
                        mention_author=False,
                    )
                    return
                try:
                    target_id = _discord_snowflake(id_match.group(1) or id_match.group(2))
                except ScriptError:
                    await safe_reply(ctx, 
                        "Usage: !exe admin add @user or !exe admin remove @user.",
                        mention_author=False,
                    )
                    return
                try:
                    if operation.lower() == "add":
                        changed = await asyncio.to_thread(bot.db.add_whitelist, target_id, ctx.author.id)
                        response = (
                            f"User ID {target_id} added to the whitelist."
                            if changed
                            else f"User ID {target_id} is already whitelisted."
                        )
                    else:
                        changed = await asyncio.to_thread(bot.db.remove_whitelist, target_id)
                        response = (
                            f"User ID {target_id} removed from the whitelist."
                            if changed
                            else f"User ID {target_id} was not in the whitelist."
                        )
                except StorageError as exc:
                    response = str(exc)
                await safe_reply(ctx, response, mention_author=False)
                return

            await safe_reply(ctx, 
                "Owner commands: !exe admin add @user, !exe admin remove @user, !exe admin list, !exe admin backup.",
                mention_author=False,
            )
            return

        # Cancellation is deliberately available even after whitelist revocation:
        # it can only stop the caller's own task and cannot start or alter a script.
        if cleaned.lower() == "cancel":
            running_task = active_script_tasks.get(ctx.author.id)
            if running_task is None or running_task.done():
                await safe_reply(ctx, "You do not have a running script to cancel.", mention_author=False)
                return
            # Snapshot the current action before cancellation unwinds its state.
            state = active_script_states.get(ctx.author.id, {})
            completed = int(state.get("completed", 0))
            uncertain = _uncertain_action_note(state)
            running_task.cancel()
            # Wait for cancellation cleanup to release the execution slot.
            await asyncio.gather(running_task, return_exceptions=True)
            await safe_reply(ctx, 
                "Your running script was cancelled."
                + _partial_execution_note(completed)
                + uncertain,
                mention_author=False,
            )
            return

        if not (is_owner(ctx.author.id, settings) or await asyncio.to_thread(bot.db.is_whitelisted, ctx.author.id)):
            await safe_reply(ctx, 
                "Access denied: you are not allowed to use .exe scripts.",
                mention_author=False,
            )
            return

        # Creation stores a validated script; it does not execute it.
        create_match = _CREATE_RE.fullmatch(cleaned)
        if create_match:
            name, source = create_match.groups()
            source = _strip_fence(source)
            try:
                parse_script(source, max_actions=settings.max_script_actions)
                await asyncio.to_thread(bot.db.save_script, ctx.author.id, name, source)
            except (ScriptError, StorageError) as exc:
                await safe_reply(ctx, f"Could not create script: {exc}", mention_author=False)
                return
            await safe_reply(ctx, 
                f"Script `{name}` created and saved. Use `!exe run {name}` to execute it.",
                mention_author=False,
            )
            return

        # List saved scripts owned by the caller.
        if cleaned.lower() == "list":
            names = await asyncio.to_thread(bot.db.list_scripts, ctx.author.id)
            if not names:
                response = 'You have no saved scripts. Create one with !exe create hello :: @send("Hello");.'
            else:
                visible = names[:50]
                response = "Your saved scripts: " + ", ".join(f"`{name}`" for name in visible)
                if len(names) > len(visible):
                    response += f" (and {len(names) - len(visible)} more)"
            await safe_reply(ctx, response, mention_author=False)
            return

        # Saved scripts are scoped to the caller's Discord ID.
        name_match = _NAME_COMMAND_RE.fullmatch(cleaned)
        if name_match:
            operation, name = name_match.groups()
            operation = operation.lower()
            try:
                if operation == "run":
                    source = await asyncio.to_thread(bot.db.get_script, ctx.author.id, name)
                    if source is None:
                        await safe_reply(ctx, 
                            f"No saved script named `{name}` belongs to your account.",
                            mention_author=False,
                        )
                        return
                    await run_source(ctx, source)
                else:
                    deleted = await asyncio.to_thread(bot.db.delete_script, ctx.author.id, name)
                    response = (
                        f"Script `{name}` deleted." if deleted
                        else f"No saved script named `{name}` belongs to your account."
                    )
                    await safe_reply(ctx, response, mention_author=False)
            except StorageError as exc:
                await safe_reply(ctx, str(exc), mention_author=False)
            return

        # A plain !exe message runs the source directly.
        await run_source(ctx, _strip_fence(cleaned))

    @bot.command(name="help_exe")
    async def help_exe(ctx: commands.Context) -> None:
        await safe_reply(ctx, HELP_TEXT, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    return bot


async def run_bot(settings: Settings) -> None:
    bot = build_bot(settings)
    try:
        await bot.start(settings.token)
    finally:
        await bot.close()
