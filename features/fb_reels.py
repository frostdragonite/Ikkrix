"""
Facebook reel/video re-uploader.

When someone posts a Facebook reel / video / share link, the bot downloads the
video with yt-dlp and uploads it as a reply, then hides the original link embed.

Requirements: yt-dlp (pip) and ffmpeg (system) for merging HD audio+video and
for shrinking videos that are over the server's upload limit.

Limits: videos up to 5 minutes; uploads up to the server's limit (10 MB, or 50 MB
on boosted servers — read from guild.filesize_limit, capped at 50 MB).

Optional env vars:
    PROXY_URL   e.g. http://user:pass@host:port  (use if Facebook blocks the host IP)
"""
import asyncio
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone

import discord
import yt_dlp
from discord.ext import commands

# Only links that usually point at a video, so profile/page links are ignored.
FB_VIDEO_RE = re.compile(
    r"https?://(?:[\w-]+\.)?"
    r"(?:fb\.watch/[^\s<>]+"
    r"|facebook\.com/(?:reels?/|share/(?:r|v)/|watch/?\?|[^\s<>]+/videos/|video\.php\?)[^\s<>]*)",
    re.IGNORECASE,
)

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


def upload_limit(guild) -> int:
    if guild is None:
        return DM_UPLOAD_BYTES
    return min(guild.filesize_limit, MAX_UPLOAD_BYTES)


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
                raise VideoRejected("no video found at that link.")
            info = entries[0]

        if info.get("is_live") or info.get("live_status") == "is_live":
            raise VideoRejected("it's a live stream.")
        duration = info.get("duration")
        if not duration:
            raise VideoRejected("couldn't tell how long the video is.")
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
        "uploader_url": info.get("uploader_url") or info.get("channel_url") or "",
        "webpage_url": info.get("webpage_url") or url,
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "timestamp": info.get("timestamp"),
        "upload_date": info.get("upload_date"),
    }


# ---------------------------------------------------------------------------
# Embed
# ---------------------------------------------------------------------------
FB_BLUE = 0x1877F2
# Facebook titles look like: "25K views · 852 reactions | caption | Uploader"
_TITLE_COUNT_RE = {
    "views": re.compile(r"([\d.,]+\s*[KMB]?)\s*views?\b", re.IGNORECASE),
    "reactions": re.compile(r"([\d.,]+\s*[KMB]?)\s*(?:reactions?|likes?)\b", re.IGNORECASE),
}


def _count_text(value, title: str, kind: str) -> str:
    """Use the real count if yt-dlp has it, else pull it out of the title, else '—'."""
    if isinstance(value, int):
        return f"{value:,}"
    m = _TITLE_COUNT_RE[kind].search(title or "")
    return m.group(1).replace(" ", "") if m else "—"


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


def build_embed(info: dict) -> discord.Embed:
    """
    Author:  Uploader • 0:42      (links to the uploader's page when known)
    Title:   original post        (links to the Facebook post)
    Body:    caption
    Fields:  Views | Reactions
    Footer:  Facebook • <post time, shown in each viewer's timezone by Discord>
    """
    title = info.get("title", "")
    uploader = info.get("uploader") or _uploader_from_title(title) or "Facebook"
    duration = int(info.get("duration") or 0)

    caption = (info.get("description") or _caption_from_title(title)).strip()
    if len(caption) > 1500:
        caption = caption[:1497] + "…"

    embed = discord.Embed(
        title="original post",
        url=info.get("webpage_url"),
        description=caption or None,
        color=FB_BLUE,
    )
    embed.set_author(
        name=f"{uploader} • {duration // 60}:{duration % 60:02d}",
        url=info.get("uploader_url") or None,
    )
    embed.add_field(name="Views", value=_count_text(info.get("view_count"), title, "views"))
    embed.add_field(name="Reactions", value=_count_text(info.get("like_count"), title, "reactions"))

    # Footer: a real timestamp renders as "Today at 11:18" etc. in each viewer's timezone.
    # With only a date (no time) we show the date as text rather than invent a time.
    timestamp, upload_date = info.get("timestamp"), str(info.get("upload_date") or "")
    if timestamp:
        embed.timestamp = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
        embed.set_footer(text="Facebook")
    elif len(upload_date) == 8:
        embed.set_footer(text=f"Facebook • Posted {upload_date[6:8]}/{upload_date[4:6]}/{upload_date[0:4]}")
    else:
        embed.set_footer(text="Facebook")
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


def _short_error(e: Exception) -> str:
    msg = str(e).replace("ERROR: ", "").strip()
    return (msg[:180] + "…") if len(msg) > 180 else (msg or type(e).__name__)


class FacebookReels(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._sem = asyncio.Semaphore(2)  # at most 2 downloads at once

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        urls = list(dict.fromkeys(
            m.group(0).rstrip(TRAILING_PUNCTUATION) for m in FB_VIDEO_RE.finditer(message.content)
        ))
        if not urls:
            return

        uploaded_any = False
        for url in urls[:MAX_LINKS_PER_MESSAGE]:
            if await self._handle_url(message, url):
                uploaded_any = True

        if uploaded_any:
            try:
                await message.edit(suppress=True)  # needs Manage Messages for others' messages
            except discord.HTTPException:
                pass

    async def _handle_url(self, message: discord.Message, url: str) -> bool:
        limit = upload_limit(message.guild)

        async with self._sem, message.channel.typing():
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    info = await asyncio.to_thread(_download, url, tmp, limit)
                except VideoRejected as e:
                    await message.reply(
                        f"⚠️ Can't post that video: {e}",
                        mention_author=False,
                        delete_after=ERROR_DELETE_AFTER,
                    )
                    return False
                except Exception as e:
                    await message.reply(
                        f"⚠️ Couldn't grab that video: {_short_error(e)}",
                        mention_author=False,
                        delete_after=ERROR_DELETE_AFTER,
                    )
                    return False

                path = info["filepath"]
                if os.path.getsize(path) > limit:
                    small = os.path.join(tmp, "small.mp4")
                    if await _shrink(path, small, info["duration"], limit):
                        path = small
                    else:
                        await message.reply(
                            f"⚠️ Video is {os.path.getsize(path) / 1024 / 1024:.1f} MB, over the "
                            f"{limit / 1024 / 1024:.0f} MB upload limit, and couldn't be shrunk enough.",
                            mention_author=False,
                            delete_after=ERROR_DELETE_AFTER,
                        )
                        return False

                try:
                    await message.reply(
                        embed=build_embed(info),
                        file=discord.File(path, filename="video.mp4"),
                        mention_author=False,
                    )
                except discord.HTTPException as e:
                    await message.reply(
                        f"⚠️ Upload failed: {e.text or e}",
                        mention_author=False,
                        delete_after=ERROR_DELETE_AFTER,
                    )
                    return False
        return True


async def setup(bot: commands.Bot):
    await bot.add_cog(FacebookReels(bot))
