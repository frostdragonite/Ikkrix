"""
/help: lists what the bot can do and which slash commands exist.

Commands are grouped by HELP_SECTIONS below. Any slash command that isn't listed
there still shows up (under "Other"), with the description from its decorator,
so new commands never go missing from /help.
"""
import discord
from discord import app_commands
from discord.ext import commands

# (section title, intro text, command names, admin only)
HELP_SECTIONS = [
    (
        "🎬 Videos",
        "Post a **Facebook, TikTok, X or Reddit** video link in chat and I'll re-upload the video "
        "with its info (max 5 minutes). Or use the command:",
        ["reel"],
        False,
    ),
    (
        "🐝 Bee Swarm reminders",
        "Click a button on a panel to start that cooldown. I'll ping you in the reminder channel "
        "when it's ready. Click it again to cancel or reset. On the Periodic Timers panel, buttons "
        "toggle Mondo/Puffshroom pings on or off.",
        ["my-reminders", "set-respawn-time"],
        False,
    ),
    (
        "🛠️ Admin",
        "Server setup (needs Administrator):",
        ["set-panel", "set-panel-order", "setup-favorite-panel-frosty", "set-destination", "dump-panel-config"],
        True,
    ),
]
# Commands that work even where the bot isn't in the server (user-installed app) / in DMs
WORKS_EVERYWHERE = {"reel", "help"}


class HelpCommand(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    def _mention(self, name: str) -> str:
        """Clickable command mention if we know its ID (after sync), else plain /name."""
        mentions = getattr(self.bot, "command_mentions", {}) or {}
        return mentions.get(name, f"`/{name}`")

    def _line(self, name: str, commands_by_name: dict) -> str | None:
        cmd = commands_by_name.get(name)
        if cmd is None:
            return None
        return f"{self._mention(name)} — {cmd.description}"

    def build_embed(self, interaction: discord.Interaction) -> discord.Embed:
        commands_by_name = {c.name: c for c in self.bot.tree.get_commands()}
        in_bot_server = interaction.guild is not None
        is_admin = bool(in_bot_server and interaction.permissions.administrator)

        embed = discord.Embed(
            title=f"{self.bot.user.name if self.bot.user else 'Bot'} — help",
            color=discord.Color.blurple(),
        )
        listed = set()
        for title, intro, names, admin_only in HELP_SECTIONS:
            listed.update(names)
            if not in_bot_server and not WORKS_EVERYWHERE.intersection(names):
                continue
            if admin_only and not is_admin:
                continue
            if not in_bot_server and "reel" in names:
                # The bot can't see messages here, so only the command works
                intro = "Re-post a **Facebook, TikTok, X or Reddit** video (max 5 minutes) with:"
            usable = [n for n in names if in_bot_server or n in WORKS_EVERYWHERE]
            lines = [line for n in usable if (line := self._line(n, commands_by_name))]
            embed.add_field(name=title, value="\n".join([intro, *lines])[:1024], inline=False)

        extra = [
            line for name in sorted(commands_by_name)
            if name not in listed and name != "help"
            and (in_bot_server or name in WORKS_EVERYWHERE)
            and (line := self._line(name, commands_by_name))
        ]
        if extra:
            embed.add_field(name="📋 Other", value="\n".join(extra)[:1024], inline=False)

        if not in_bot_server:
            embed.set_footer(text="Only /reel and /help work here. The other commands work in servers that have the bot.")
        elif not is_admin:
            embed.set_footer(text="Admins can also see the server setup commands.")
        return embed

    @app_commands.command(name="help", description="Show what this bot can do and its commands")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def help(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=self.build_embed(interaction), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(HelpCommand(bot))
