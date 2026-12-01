"""
Video re-uploader for Facebook, TikTok, X (Twitter) and Reddit.

When someone posts a supported video link, the bot downloads the video with
yt-dlp and uploads it as a reply with an info embed, then hides the original
link embed. /reel does the same on demand (also usable as a user-installed app).

Requirements: yt-dlp (pip) and ffmpeg (system) for merging HD audio+video and
for shrinking videos that are over the server's upload limit.

Limits: videos up to 5 minutes; uploads up to the server's limit (10 MB, or 50 MB
on boosted servers — read from guild.filesize_limit, capped at 50 MB).

Optional env vars:
    PROXY_URL   e.g. http://user:pass@host:port  (use if a site blocks the host IP)
"""
import asyncio
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone

import discord
import yt_dlp
from discord import app_commands
from discord.ext import commands

from core.usage_log import describe_place, describe_user, log

class Platform:
    def __init__(self, name: str, domain: str, color: int, pattern: str, stats: list,
                 may_have_no_video: bool = False):
        self.name = name
        self.domain = domain
        self.color = color
        # (label shown in the embed, yt-dlp info field) in display order
        self.stats = stats
        self.regex = re.compile(pattern, re.IGNORECASE)
        # X / Reddit links are often text or image posts. When such a link is posted in
        # chat, a failed lookup is ignored silently instead of replying with an error.
        self.may_have_no_video = may_have_no_video

    @property
    def icon_url(self) -> str:
        """Small site logo for the embed footer (Google's public favicon service, PNG)."""
        return f"https://www.google.com/s2/favicons?domain={self.domain}&sz=64"


# Only links that usually point at a video/post, so profile/page links are ignored.
PLATFORMS = [
    Platform(
        "Facebook", "facebook.com", 0x1877F2,
        stats=[("Views", "view_count"), ("Reactions", "like_count"),
               ("Comments", "comment_count"), ("Shares", "repost_count")],
        pattern=r"https?://(?:[\w-]+\.)?"
        r"(?:fb\.watch/[^\s<>]+"
        r"|facebook\.com/(?:reels?/|share/(?:r|v)/|watch/?\?|[^\s<>]+/videos/|video\.php\?)[^\s<>]*)",
    ),
    Platform(
        "TikTok", "tiktok.com", 0xFE2C55,  # TikTok pink (0 would render as "no colour")
        stats=[("Views", "view_count"), ("Likes", "like_count"),
               ("Comments", "comment_count"), ("Shares", "repost_count")],
        pattern=r"https?://(?:(?:www|m)\.)?tiktok\.com/(?:@[\w.-]+/video/\d+|t/\w+)[^\s<>]*"
        r"|https?://(?:vm|vt)\.tiktok\.com/\w+[^\s<>]*",
    ),
    Platform(
        "X", "x.com", 0x14171A,
        stats=[("Views", "view_count"), ("Likes", "like_count"),
               ("Reposts", "repost_count"), ("Replies", "comment_count")],
        pattern=r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/\w+/status/\d+[^\s<>]*",
        may_have_no_video=True,
    ),
    Platform(
        "Reddit", "reddit.com", 0xFF4500,
        stats=[("Upvotes", "like_count"), ("Comments", "comment_count")],
        pattern=r"https?://(?:(?:www|old|new|m|np)\.)?reddit\.com/r/\w+/(?:comments/\w+|s/\w+)[^\s<>]*"
        r"|https?://(?:v\.)?redd\.it/\w+[^\s<>]*",
        may_have_no_video=True,
    ),
]


def find_links(text: str) -> list[tuple[str, "Platform"]]:
    """All supported video links in `text`, in the order they appear, without duplicates."""
    found = []
    for platform in PLATFORMS:
        for m in platform.regex.finditer(text):
            found.append((m.start(), m.group(0).rstrip(TRAILING_PUNCTUATION), platform))
    seen, links = set(), []
    for _, url, platform in sorted(found, key=lambda f: f[0]):
        if url not in seen:
            seen.add(url)
            links.append((url, platform))
    return links

MAX_LINKS_PER_MESSAGE = 3
ERROR_DELETE_AFTER = 20  # seconds
AUDIO_KBPS = 96
MIN_VIDEO_KBPS = 150  # below this the result is too ugly to bother

MAX_DURATION_SECONDS = 5 * 60
# Uploads are capped at 10 MB, or 50 MB on servers whose boost level allows it
# (Discord reports the per-server limit via guild.filesize_limit).
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
DM_UPLOAD_BYTES = 10 * 1024 * 1024
# Safety cap on the raw download before shrinking (a 5-min HD video is well under this).
MAX_RAW_DOWNLOAD_BYTES = 300 * 1024 * 1024

TRAILING_PUNCTUATION = ").,!?;:'\"|*_~]}"


class VideoRejected(Exception):
    """The video can't be posted (too long, live, ...). Message is shown to the user."""

    def __init__(self, message: str, no_video: bool = False):
        super().__init__(message)
        self.no_video = no_video  # the link simply has no video (text/image post)


def upload_limit(guild) -> int:
    if guild is None:
        return DM_UPLOAD_BYTES
    return min(guild.filesize_limit, MAX_UPLOAD_BYTES)


def _clean_post_url(url: str) -> str:
    """yt-dlp often reports Facebook posts as m.facebook.com/...&_rdr; link the desktop page instead."""
    url = re.sub(r"^https?://(?:m|mbasic|web)\.facebook\.com/", "https://www.facebook.com/", url)
    return re.sub(r"[?&]_rdr$", "", url)


def _download(url: str, outdir: str, max_bytes: int) -> dict:
    """Blocking: check the video, download it and return info (filepath, title, duration)."""
    opts = {
        "outtmpl": os.path.join(outdir, "%(id)s.%(ext)s"),
        # Prefer a single file under the limit, else <=720p video+audio, else anything.
        "format": (
            f"b[filesize<{max_bytes}]/b[filesize_approx<{max_bytes}]"
            "/bv*[height<=720]+ba/b[height<=720]/bv*+ba/b"
        ),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "max_filesize": MAX_RAW_DOWNLOAD_BYTES,
        "quiet": True,
        "noprogress": True,  # keep download progress bars out of the logs
        "no_warnings": True,
    }
    proxy = os.environ.get("PROXY_URL")
    if proxy:
        opts["proxy"] = proxy

    with yt_dlp.YoutubeDL(opts) as ydl:
        # Look first, download second, so long videos are rejected before any bytes are fetched.
        info = ydl.extract_info(url, download=False)
        if info.get("entries") is not None:  # playlist-style result: take the first video
            entries = [e for e in info["entries"] if e]
            if not entries:
                raise VideoRejected("no video found at that link.", no_video=True)
            info = entries[0]

        if info.get("is_live") or info.get("live_status") == "is_live":
            raise VideoRejected("it's a live stream.")
        duration = info.get("duration")
        if not duration:
            raise VideoRejected("couldn't tell how long the video is.", no_video=True)
        if duration > MAX_DURATION_SECONDS:
            raise VideoRejected(
                f"it's {int(duration // 60)}:{int(duration % 60):02d} long "
                f"(max {MAX_DURATION_SECONDS // 60} minutes)."
            )

        info = ydl.process_ie_result(info, download=True)

    downloads = info.get("requested_downloads") or []
    if not downloads or not os.path.exists(downloads[0].get("filepath", "")):
        raise VideoRejected("the video was too large to download.")
    return {
        "filepath": downloads[0]["filepath"],
        "title": info.get("title") or "",
        "description": info.get("description") or "",
        "duration": duration,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "uploader_id": info.get("uploader_id") or "",
        "channel": info.get("channel") or "",  # TikTok: display name (uploader = @handle)
        "uploader_url": info.get("uploader_url") or info.get("channel_url") or "",
        "webpage_url": _clean_post_url(info.get("webpage_url") or url),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "repost_count": info.get("repost_count"),
        "timestamp": info.get("timestamp"),
        "upload_date": info.get("upload_date"),
    }


# ---------------------------------------------------------------------------
# Embed
# ---------------------------------------------------------------------------
# Facebook titles look like: "25K views · 852 reactions | caption | Uploader"
_TITLE_COUNT_RE = {
    "views": re.compile(r"([\d.,]+\s*[KMB]?)\s*views?\b", re.IGNORECASE),
    "reactions": re.compile(r"([\d.,]+\s*[KMB]?)\s*(?:reactions?|likes?)\b", re.IGNORECASE),
}


# Facebook-only: info fields that can be recovered from the title when missing
_TITLE_FALLBACK = {"view_count": "views", "like_count": "reactions"}


def _short_count(n: int) -> str:
    """1270614 -> '1.3M', 68000 -> '68K', 12500 -> '12.5K', 852 -> '852'."""
    units = ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K"))
    for i, (size, suffix) in enumerate(units):
        if n >= size:
            value = round(n / size, 1 if n / size < 100 else 0)
            if value >= 1000 and i > 0:  # e.g. 999,999 rounds to 1000K -> show 1M
                size, suffix = units[i - 1]
                value = round(n / size, 1)
            return f"{value:.1f}".rstrip("0").rstrip(".") + suffix
    return str(n)


def _count_text(value, title: str, field: str, use_title: bool):
    """The real count if yt-dlp has it, else (Facebook) one pulled from the title, else None.
    Always in short form (1.3M, 68K) so exact and title-derived counts look the same."""
    if isinstance(value, int):
        return _short_count(value)
    if use_title and field in _TITLE_FALLBACK:
        m = _TITLE_COUNT_RE[_TITLE_FALLBACK[field]].search(title or "")
        if m:
            return m.group(1).replace(" ", "").upper()
    return None


def _caption_from_title(title: str) -> str:
    """Strip the 'views · reactions' prefix and '| Uploader' suffix from a Facebook title."""
    parts = [p.strip() for p in (title or "").split("|")]
    if len(parts) >= 3:
        return " | ".join(parts[1:-1])
    if len(parts) == 2:
        return parts[1] if _TITLE_COUNT_RE["views"].search(parts[0]) else parts[0]
    return "" if _TITLE_COUNT_RE["views"].search(parts[0]) else parts[0]


def _uploader_from_title(title: str) -> str:
    parts = [p.strip() for p in (title or "").split("|")]
    return parts[-1] if len(parts) >= 2 else ""


def build_embed(info: dict, platform: "Platform") -> discord.Embed:
    """
    Author:  Uploader • 0:42      (clicking it opens the original post)
    Body:    caption
    Fields:  per-platform stats (e.g. Views | Likes | ...), missing ones hidden
    Footer:  [icon] Platform • <post time, shown in each viewer's timezone by Discord>
    """
    title = info.get("title", "")
    is_facebook = platform.name == "Facebook"
    duration = int(info.get("duration") or 0)

    uploader = (
        (info.get("channel") if platform.name == "TikTok" else "")  # display name, not @handle
        or info.get("uploader")
        or (_uploader_from_title(title) if is_facebook else "")
        or (f"@{info['uploader_id']}" if info.get("uploader_id") else "")
        or platform.name
    )
    if is_facebook:
        caption = info.get("description") or _caption_from_title(title)
    else:
        caption = info.get("description") or title
    caption = caption.strip()
    if len(caption) > 1500:
        caption = caption[:1497] + "…"

    embed = discord.Embed(description=caption or None, color=platform.color)
    embed.set_author(
        name=f"{uploader} • {duration // 60}:{duration % 60:02d}",
        url=info.get("webpage_url") or None,
    )
    # Stats: only the ones the site actually gave us. All inline; with 4 stats an empty
    # spacer goes after every 2nd one so they show as 2 + 2 instead of 3 + 1.
    stats = [
        (label, text) for label, field in platform.stats
        if (text := _count_text(info.get(field), title, field, is_facebook)) is not None
    ]
    for i, (label, text) in enumerate(stats):
        embed.add_field(name=label, value=text, inline=True)
        if len(stats) == 4 and i in (1, 3):
            embed.add_field(name="​", value="​", inline=True)

    # Footer: a real timestamp renders as "Today at 11:18" etc. in each viewer's timezone.
    # With only a date (no time) we show the date as text rather than invent a time.
    timestamp, upload_date = info.get("timestamp"), str(info.get("upload_date") or "")
    if timestamp:
        embed.timestamp = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
        embed.set_footer(text=platform.name, icon_url=platform.icon_url)
    elif len(upload_date) == 8:
        embed.set_footer(
            text=f"{platform.name} • Posted {upload_date[6:8]}/{upload_date[4:6]}/{upload_date[0:4]}",
            icon_url=platform.icon_url,
        )
    else:
        embed.set_footer(text=platform.name, icon_url=platform.icon_url)
    return embed


async def _shrink(src: str, dst: str, duration: float, max_bytes: int) -> bool:
    """Re-encode src to fit in max_bytes. Returns True on success."""
    if not shutil.which("ffmpeg") or not duration:
        return False
    total_kbps = (max_bytes * 0.92 * 8 / 1000) / duration  # 8% headroom for container
    video_kbps = int(total_kbps - AUDIO_KBPS)
    if video_kbps < MIN_VIDEO_KBPS:
        return False

    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-loglevel", "error", "-i", src,
        "-vf", "scale='min(720,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
        "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k",
        "-movflags", "+faststart", dst,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    return proc.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) <= max_bytes


def _mb(path: str) -> str:
    try:
        return f"({os.path.getsize(path) / 1024 / 1024:.1f} MB)"
    except OSError:
        return ""


def _short_error(e: Exception) -> str:
    msg = str(e).replace("ERROR: ", "").strip()
    return (msg[:180] + "…") if len(msg) > 180 else (msg or type(e).__name__)


class PostError(Exception):
    """Something the user should be told (already worded for them)."""

    def __init__(self, message: str, no_video: bool = False):
        super().__init__(message)
        self.no_video = no_video  # lookup failed / link has no video


class VideoLinks(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._sem = asyncio.Semaphore(2)  # at most 2 downloads at once

    # ------------------------------------------------------------------
    # Shared: download + fit to size. Returns (info, path) inside `tmp`.
    # ------------------------------------------------------------------
    async def _prepare(self, url: str, tmp: str, limit: int):
        try:
            info = await asyncio.to_thread(_download, url, tmp, limit)
        except VideoRejected as e:
            raise PostError(f"Can't post that video: {e}", no_video=e.no_video) from e
        except Exception as e:
            raise PostError(f"Couldn't grab that video: {_short_error(e)}", no_video=True) from e

        path = info["filepath"]
        if os.path.getsize(path) > limit:
            small = os.path.join(tmp, "small.mp4")
            if not await _shrink(path, small, info["duration"], limit):
                raise PostError(
                    f"Video is {os.path.getsize(path) / 1024 / 1024:.1f} MB, over the "
                    f"{limit / 1024 / 1024:.0f} MB upload limit, and couldn't be shrunk enough."
                )
            path = small
        return info, path

    # ------------------------------------------------------------------
    # Automatic: links posted in servers that have the bot
    # ------------------------------------------------------------------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        links = find_links(message.content)
        if not links:
            return

        uploaded_any = False
        for url, platform in links[:MAX_LINKS_PER_MESSAGE]:
            if await self._handle_url(message, url, platform):
                uploaded_any = True

        if uploaded_any:
            try:
                await message.edit(suppress=True)  # needs Manage Messages for others' messages
            except discord.HTTPException:
                pass

    async def _handle_url(self, message: discord.Message, url: str, platform: Platform) -> bool:
        limit = upload_limit(message.guild)
        who = f"by {describe_user(message.author)} | in {describe_place(message.guild, message.guild.id if message.guild else None, message.channel)}"
        async with self._sem, message.channel.typing():
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                try:
                    info, path = await self._prepare(url, tmp, limit)
                    video = discord.File(path, filename="video.mp4")
                    try:
                        await message.reply(embed=build_embed(info, platform), file=video, mention_author=False)
                    finally:
                        video.close()  # release the file so the temp folder can be deleted (Windows)
                    log.info("video %s %s -> posted %s | %s", platform.name, url, _mb(path), who)
                except PostError as e:
                    # X/Reddit links are often text/image posts: stay quiet rather than
                    # reply "no video" to every tweet someone shares.
                    if e.no_video and platform.may_have_no_video:
                        log.info("video %s %s -> ignored (no video) | %s", platform.name, url, who)
                    else:
                        log.info("video %s %s -> failed: %s | %s", platform.name, url, e, who)
                        await message.reply(f"⚠️ {e}", mention_author=False, delete_after=ERROR_DELETE_AFTER)
                    return False
                except discord.HTTPException as e:
                    log.warning("video %s %s -> upload failed: %s | %s", platform.name, url, e, who)
                    await message.reply(
                        f"⚠️ Upload failed: {e.text or e}",
                        mention_author=False,
                        delete_after=ERROR_DELETE_AFTER,
                    )
                    return False
        return True

    # ------------------------------------------------------------------
    # /reel: works in servers with the bot, and anywhere else when a user
    # has installed the app to their account (User Install).
    # ------------------------------------------------------------------
    @app_commands.command(name="reel", description="Download a Facebook, TikTok, X or Reddit video and post it here")
    @app_commands.describe(
        link="Facebook, TikTok, X (Twitter) or Reddit video link",
        video_only="Post just the video, without the info card (default: False)",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reel(self, interaction: discord.Interaction, link: str, video_only: bool = False):
        links = find_links(link)
        if not links:
            await interaction.response.send_message(
                "❌ That doesn't look like a Facebook, TikTok, X or Reddit video link.", ephemeral=True
            )
            return
        url, platform = links[0]

        await interaction.response.defer(thinking=True)  # downloading takes longer than 3 seconds
        limit = min(interaction.filesize_limit or DM_UPLOAD_BYTES, MAX_UPLOAD_BYTES)

        async with self._sem:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                try:
                    info, path = await self._prepare(url, tmp, limit)
                    video = discord.File(path, filename="video.mp4")
                    try:
                        if video_only:
                            await interaction.followup.send(file=video)
                        else:
                            await interaction.followup.send(embed=build_embed(info, platform), file=video)
                    finally:
                        video.close()  # release the file so the temp folder can be deleted (Windows)
                    log.info("/reel %s %s -> posted %s | by %s", platform.name, url, _mb(path),
                             describe_user(interaction.user))
                    return
                except PostError as e:
                    error = f"⚠️ {e}"
                except discord.HTTPException as e:
                    error = f"⚠️ Upload failed: {e.text or e}"
        log.info("/reel %s %s -> failed: %s | by %s", platform.name, url, error.lstrip("⚠️ "),
                 describe_user(interaction.user))

        # Replace the "thinking…" message with the error, then clean it up.
        try:
            msg = await interaction.edit_original_response(content=error)
            await msg.delete(delay=ERROR_DELETE_AFTER)
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(VideoLinks(bot))
