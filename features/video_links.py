"""
Video re-uploader for Facebook, TikTok, X (Twitter) and Reddit.

Only on request: /reel link: downloads the video with yt-dlp and posts it with an
info embed (also usable as a user-installed app). The bot does NOT read chat
messages for links, so nothing gets re-posted unless someone asks for it.

Requirements: yt-dlp (pip) and ffmpeg (system) for merging HD audio+video and
for shrinking videos that are over the server's upload limit.

Limits: videos up to 5 minutes; uploads up to the limit Discord gives the
interaction (10 MB, or 50 MB on boosted servers), capped at 50 MB.

Optional env vars:
    PROXY_URL     e.g. http://user:pass@host:port  (use if a site blocks the host IP)
    COOKIES_TXT   contents of a Netscape cookies.txt (e.g. a Reddit login; Reddit
                  now refuses all anonymous video downloads). Alternatively put the
                  file at $DATA_DIR/cookies.txt, or point COOKIES_FILE at it.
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

from core.usage_log import describe_user, log


class Platform:
    def __init__(self, name: str, domain: str, color: int, pattern: str, stats: list):
        self.name = name
        self.domain = domain
        self.color = color
        # (label shown in the embed, yt-dlp info field) in display order
        self.stats = stats
        self.regex = re.compile(pattern, re.IGNORECASE)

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
    ),
    Platform(
        "Reddit", "reddit.com", 0xFF4500,
        stats=[("Upvotes", "like_count"), ("Comments", "comment_count")],
        pattern=r"https?://(?:(?:www|old|new|m|np)\.)?reddit\.com/r/\w+/(?:comments/\w+|s/\w+)[^\s<>]*"
        r"|https?://(?:v\.)?redd\.it/\w+[^\s<>]*",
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

ERROR_DELETE_AFTER = 20  # seconds
AUDIO_KBPS = 96
MIN_VIDEO_KBPS = 150  # below this the result is too ugly to bother

MAX_DURATION_SECONDS = 5 * 60
# Uploads are capped at 10 MB, or 50 MB where the server's boost level allows it
# (Discord reports the limit on each interaction).
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
DM_UPLOAD_BYTES = 10 * 1024 * 1024
# Safety cap on the raw download before shrinking (a 5-min HD video is well under this).
MAX_RAW_DOWNLOAD_BYTES = 300 * 1024 * 1024

TRAILING_PUNCTUATION = ").,!?;:'\"|*_~]}"


class VideoRejected(Exception):
    """The video can't be posted (too long, live, ...). Message is shown to the user."""


def _cookie_source_file() -> str:
    return os.environ.get("COOKIES_FILE") or os.path.join(os.environ.get("DATA_DIR", "."), "cookies.txt")


def _cookie_copy(outdir: str) -> str | None:
    """
    Optional login cookies for sites that need them (Reddit). Taken from the COOKIES_TXT
    env var, or else from the cookies file. yt-dlp rewrites its cookie file after each
    run, so it gets a throwaway copy inside the download's temp folder; the original is
    never modified, and the copy is deleted with the folder.
    """
    parts = []
    text = os.environ.get("COOKIES_TXT")
    if text:
        parts.append(text.replace("\\n", "\n") if "\n" not in text else text)
    src = _cookie_source_file()
    if os.path.isfile(src):
        # The file goes last so cookies set with /set-cookies win over the env var.
        with open(src, encoding="utf-8") as f:
            parts.append(f.read())
    if not parts:
        return None
    body = "\n".join(line for part in parts for line in part.splitlines()
                     if line.strip() and not line.startswith("# Netscape"))
    dest = os.path.join(outdir, "cookies.txt")
    with open(dest, "w", encoding="utf-8") as f:
        f.write("# Netscape HTTP Cookie File\n" + body + "\n")
    return dest


def has_cookies() -> bool:
    return bool(os.environ.get("COOKIES_TXT")) or os.path.isfile(_cookie_source_file())


# --- /set-cookies: store just the Reddit login cookie, no file needed --------------
REDDIT_COOKIE = "reddit_session"
COOKIE_DAYS = 180  # how long the stored cookie line claims to be valid (Reddit decides really)


def _is_reddit_session_line(line: str) -> bool:
    fields = line.split("\t")
    return len(fields) == 7 and fields[0].lstrip(".").endswith("reddit.com") and fields[5] == REDDIT_COOKIE


def set_reddit_session(value: str | None) -> None:
    """Replace (or with None, remove) the reddit_session cookie in the cookies file,
    keeping any other cookies in it. Written atomically."""
    path = _cookie_source_file()
    lines = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            lines = [l.rstrip("\n") for l in f
                     if l.strip() and not l.startswith("# Netscape") and not _is_reddit_session_line(l.rstrip("\n"))]
    if value:
        expires = int(datetime.now(timezone.utc).timestamp()) + COOKIE_DAYS * 86400
        lines.append("\t".join([".reddit.com", "TRUE", "/", "TRUE", str(expires), REDDIT_COOKIE, value]))
    if not lines:
        if os.path.isfile(path):
            os.remove(path)
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n")
    os.replace(tmp, path)


def reddit_session_updated() -> float | None:
    """Unix time the stored Reddit cookie was last set, or None if there isn't one."""
    path = _cookie_source_file()
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        if any(_is_reddit_session_line(l.rstrip("\n")) for l in f):
            return os.path.getmtime(path)
    return None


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
    cookies = _cookie_copy(outdir)
    if cookies:
        opts["cookiefile"] = cookies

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
            raise PostError(f"Can't post that video: {e}") from e
        except Exception as e:
            if "authentication is required" in str(e) or "login" in str(e).lower():
                hint = ("the bot's saved login doesn't work for it anymore (cookies expired?)"
                        if has_cookies() else
                        "the site needs a logged-in account, and the bot has no login cookies set up")
                raise PostError(f"Couldn't grab that video: {hint}.") from e
            raise PostError(f"Couldn't grab that video: {_short_error(e)}") from e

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

    # ------------------------------------------------------------------
    # /set-cookies: bot owner only. Paste the reddit_session cookie value
    # so /reel can download Reddit videos. The value is never echoed or logged.
    # ------------------------------------------------------------------
    @app_commands.command(name="set-cookies", description="(Bot owner) Set the Reddit login used by /reel")
    @app_commands.describe(
        reddit_session="Your reddit_session cookie value. Leave empty to see status, or type 'clear' to remove it",
    )
    @app_commands.default_permissions(administrator=True)  # hidden from regular members in servers
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def set_cookies(self, interaction: discord.Interaction, reddit_session: str | None = None):
        if not await self.bot.is_owner(interaction.user):
            await interaction.response.send_message("❌ Only the bot owner can use this.", ephemeral=True)
            log.warning("/set-cookies refused | by %s", describe_user(interaction.user))
            return

        if reddit_session is None:
            updated = reddit_session_updated()
            status = (f"✅ Reddit login is set (updated <t:{int(updated)}:R>)." if updated
                      else "❌ No Reddit login set, so Reddit links won't work.")
            if os.environ.get("COOKIES_TXT"):
                status += "\nℹ️ The `COOKIES_TXT` variable is also set; a cookie set here takes priority."
            await interaction.response.send_message(status, ephemeral=True)
            return

        value = reddit_session.strip()
        if value.lower() == "clear":
            set_reddit_session(None)
            log.info("/set-cookies -> Reddit login cleared | by %s", describe_user(interaction.user))
            await interaction.response.send_message("🗑️ Reddit login removed.", ephemeral=True)
            return

        if value.startswith(f"{REDDIT_COOKIE}="):  # pasted as name=value
            value = value[len(REDDIT_COOKIE) + 1:]
        value = value.split(";")[0].strip()
        if len(value) < 20 or any(c in value for c in "\t\n "):
            await interaction.response.send_message(
                "❌ That doesn't look like a `reddit_session` cookie value. Copy the **Value** column of the "
                "`reddit_session` cookie for reddit.com from your browser's dev tools.",
                ephemeral=True,
            )
            return

        set_reddit_session(value)
        log.info("/set-cookies -> Reddit login updated | by %s", describe_user(interaction.user))
        await interaction.response.send_message(
            "✅ Reddit login saved. Try a Reddit link with /reel.\n"
            "-# It's stored on the bot's server only and never shown or logged.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(VideoLinks(bot))
