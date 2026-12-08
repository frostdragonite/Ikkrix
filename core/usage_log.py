"""
Usage logging: prints a line to the console (docker/Railway logs) whenever someone
uses a slash command, e.g.

    2026-12-01 12:30:05 INFO     frostybot.usage /reel link=https://vm.tiktok.com/ZM1/ | by frosty (6064...) | in My Server #general

Other features log through the same logger: `from core.usage_log import log`.
"""
import logging

import discord
from discord.ext import commands

log = logging.getLogger("frostybot.usage")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s %(message)s", "%Y-%m-%d %H:%M:%S"
    ))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False


# Commands whose option values are secrets (e.g. login cookies): logged without them.
SECRET_OPTION_COMMANDS: set[str] = set()


def describe_user(user: discord.abc.User) -> str:
    return f"{user.name} ({user.id})"


def describe_place(guild: discord.Guild | None, guild_id: int | None, channel) -> str:
    """Where something happened: server + channel, DM, or a server the bot isn't in."""
    channel_name = getattr(channel, "name", None)
    if guild is not None:
        return f"{guild.name} #{channel_name}" if channel_name else guild.name
    if guild_id is not None:
        # User-installed app used in a server the bot isn't a member of
        return f"server {guild_id} (bot not in server, user install)"
    if isinstance(channel, discord.GroupChannel) or getattr(channel, "type", None) == discord.ChannelType.group:
        return "group DM"
    return "DM"


def _flatten_options(options: list | None) -> list[str]:
    """Turn raw interaction options into ['name=value', ...], following subcommands."""
    parts = []
    for opt in options or []:
        if "options" in opt:  # subcommand / group
            parts.append(opt["name"])
            parts.extend(_flatten_options(opt["options"]))
        elif "value" in opt:
            value = str(opt["value"])
            parts.append(f"{opt['name']}={value[:200]}")
    return parts


class UsageLog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type is not discord.InteractionType.application_command:
            return
        data = interaction.data or {}
        name = data.get("name", "?")
        if name in SECRET_OPTION_COMMANDS:
            command = f"/{name} (options hidden)"
        else:
            command = " ".join([f"/{name}", *_flatten_options(data.get("options"))])
        log.info(
            "%s | by %s | in %s",
            command,
            describe_user(interaction.user),
            describe_place(interaction.guild, interaction.guild_id, interaction.channel),
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(UsageLog(bot))
