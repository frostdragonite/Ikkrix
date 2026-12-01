"""
Facebook reel/video re-uploader.

When someone posts a Facebook reel / video / share link, the bot downloads the
video with yt-dlp and uploads it as a reply, then hides the original link embed.

Requirements: yt-dlp (pip) and ffmpeg (system) for merging HD audio+video and
for shrinking videos that are over the server's upload limit.

Optional env vars:
    PROXY_URL   e.g. http://user:pass@host:port  (use if Facebook blocks the host IP)
"""
import asyncio
import os
import re
import shutil
import tempfile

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


def _download(url: str, outdir: str, max_bytes: int) -> dict:
    """Blocking: download the video and return info (filepath, title, duration)."""
    opts = {
        "outtmpl": os.path.join(outdir, "%(id)s.%(ext)s"),
        # Prefer a single file under the limit, else <=720p video+audio, else anything.
        "format": (
            f"b[filesize<{max_bytes}]/b[filesize_approx<{max_bytes}]"
            "/bv*[height<=720]+ba/b[height<=720]/bv*+ba/b"
        ),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    proxy = os.environ.get("PROXY_URL")
    if proxy:
        opts["proxy"] = proxy

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    return {
        "filepath": info["requested_downloads"][0]["filepath"],
        "title": info.get("title") or info.get("description") or "",
        "duration": info.get("duration"),
    }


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
        urls = list(dict.fromkeys(m.group(0) for m in FB_VIDEO_RE.finditer(message.content)))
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
        limit = message.guild.filesize_limit if message.guild else 10 * 1024 * 1024

        async with self._sem, message.channel.typing():
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    info = await asyncio.to_thread(_download, url, tmp, limit)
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
                            f"⚠️ Video is {os.path.getsize(path) / 1e6:.1f} MB, over this server's "
                            f"{limit / 1e6:.0f} MB upload limit, and couldn't be shrunk enough.",
                            mention_author=False,
                            delete_after=ERROR_DELETE_AFTER,
                        )
                        return False

                lines = info["title"].strip().splitlines()
                title = lines[0][:200] if lines else None
                try:
                    await message.reply(
                        content=title,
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
