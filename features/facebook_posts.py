"""
/fb link: shows a Facebook post (text + photo) as an embed, for links where
Discord's own preview only says "Log in or sign up to view".

How: Facebook gives its link-preview crawler (user agent "facebookexternalhit")
the post's Open Graph tags (author/group, text, first photo) without a login.
The bot fetches the page the same way, builds the card itself, and re-uploads
the photo (Facebook's image links expire after a few days).

Only public posts work. For videos and reels use /reel.

Optional env var: PROXY_URL (same as /reel), if Facebook blocks the host's IP.
"""
import html
import io
import os
import re

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from core.usage_log import describe_user, log

FB_COLOR = 0x1877F2
FB_ICON = "https://www.google.com/s2/favicons?domain=facebook.com&sz=64"
# Keep it this short: with the "(+http://…externalhit_uatext.php)" suffix Facebook hands out
# lookaside.fbsbx.com photo links, which often answer with a login page instead of the photo.
CRAWLER_UA = "facebookexternalhit/1.1"
ERROR_DELETE_AFTER = 20  # seconds
MAX_TEXT = 4000  # embed description limit is 4096
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
TIMEOUT = aiohttp.ClientTimeout(total=20)

LINK_RE = re.compile(
    r"https?://(?:[\w-]+\.)*(?:facebook\.com|fb\.com|fb\.me|fb\.watch)/[^\s<>]+", re.IGNORECASE
)
_META_RE = re.compile(
    r'<meta\s+(?:property|name)="((?:og|twitter):[\w:]+)"\s+content="([^"]*)"', re.IGNORECASE
)
# What Facebook serves instead of a post when it wants a login
_LOGIN_WALL = ("log in or sign up", "log into facebook", "เข้าสู่ระบบ")


class FbError(Exception):
    """Shown to the user as-is."""


def find_link(text: str) -> str | None:
    m = LINK_RE.search(text or "")
    return m.group(0).rstrip(").,!?;:'\"|*_~]}") if m else None


def parse_post(page: str) -> dict:
    """Pull author, text, photo and canonical URL out of a post page's Open Graph tags."""
    meta = {}
    for key, value in _META_RE.findall(page):
        meta.setdefault(key.lower(), html.unescape(value).replace("\ufffd", "").strip())

    title = meta.get("og:title") or meta.get("twitter:title") or ""
    text = meta.get("og:description") or meta.get("twitter:description") or ""
    image = meta.get("og:image") or meta.get("twitter:image") or ""
    # The login wall has no og:url (and is in whatever language Facebook picks for the IP)
    url = meta.get("og:url", "")
    if (not url or "/login" in url or not (text or image)
            or any(w in title.lower() for w in _LOGIN_WALL)):
        raise FbError("Facebook wouldn't show that post without a login. It's probably not public "
                      "(friends-only, a private group, or deleted).")

    # Titles look like "Group or Page | post text… | Facebook", or just "Person's Name"
    # for a post on someone's profile.
    parts = [p.strip() for p in re.sub(r"\s*\|\s*Facebook$", "", title).split(" | ")]
    if len(parts) >= 2:
        author = parts[0]
        text = text or parts[-1]
    else:
        author = parts[0] if parts[0] != text else ""
    return {
        "author": author,
        "text": text,
        "image": image,
        "url": url,
    }


def build_embed(post: dict, link: str, image_name: str | None) -> discord.Embed:
    text = post["text"]
    if len(text) > MAX_TEXT:
        text = text[: MAX_TEXT - 1] + "…"
    embed = discord.Embed(description=text or None, color=FB_COLOR)
    embed.set_author(name=(post["author"] or "Facebook post")[:256], url=post["url"] or link)
    if image_name:
        embed.set_image(url=f"attachment://{image_name}")
    embed.set_footer(text="Facebook", icon_url=FB_ICON)
    return embed


def _photo_urls(image: str) -> list[str]:
    """The full-size photo first: og:image carries ctp=p600x600, which shrinks it to ~600 px."""
    full = re.sub(r"&ctp=p\d+x\d+", "", image)
    return [full, image] if full != image else [image]


async def _read_capped(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    data = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        data += chunk
        if len(data) > limit:
            raise FbError("That page is too big to read.")
    return bytes(data)


class FacebookPosts(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _fetch(self, session: aiohttp.ClientSession, url: str, limit: int) -> tuple[bytes, str]:
        async with session.get(url, proxy=os.environ.get("PROXY_URL") or None,
                               allow_redirects=True) as resp:
            if resp.status >= 400:
                raise FbError(f"Facebook answered with an error ({resp.status}).")
            return await _read_capped(resp, limit), resp.headers.get("Content-Type", "")

    @app_commands.command(name="fb", description="Show a Facebook post (text and photo) as an embed")
    @app_commands.describe(link="Facebook post or photo link (for videos and reels use /reel)")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def fb(self, interaction: discord.Interaction, link: str):
        url = find_link(link)
        if not url:
            await interaction.response.send_message("❌ That doesn't look like a Facebook link.",
                                                    ephemeral=True)
            return
        await interaction.response.defer(thinking=True)

        try:
            async with aiohttp.ClientSession(timeout=TIMEOUT,
                                             headers={"User-Agent": CRAWLER_UA}) as session:
                page, _ = await self._fetch(session, url, MAX_PAGE_BYTES)
                post = parse_post(page.decode("utf-8", errors="replace"))

                photo, no_photo = None, "no photo in the post"
                if post["image"]:
                    for image_url in _photo_urls(post["image"]):
                        try:
                            data, ctype = await self._fetch(session, image_url, MAX_IMAGE_BYTES)
                            if not ctype.startswith("image/"):  # a login page, not the photo
                                raise FbError(f"photo link gave {ctype or 'no content type'}")
                            ext = "png" if "png" in ctype else "webp" if "webp" in ctype else "jpg"
                            photo = (data, f"photo.{ext}")
                            break
                        except (FbError, aiohttp.ClientError, TimeoutError) as e:
                            no_photo = str(e) or type(e).__name__  # still post the text

            embed = build_embed(post, url, photo[1] if photo else None)
            if photo:
                await interaction.followup.send(
                    embed=embed, file=discord.File(io.BytesIO(photo[0]), filename=photo[1]))
            else:
                await interaction.followup.send(embed=embed)
            log.info("/fb %s -> posted %s | by %s", url,
                     "with photo" if photo else f"without photo ({no_photo})",
                     describe_user(interaction.user))
            return
        except FbError as e:
            error = f"⚠️ {e}"
        except (aiohttp.ClientError, TimeoutError) as e:
            error = f"⚠️ Couldn't reach Facebook: {type(e).__name__}"
        except discord.HTTPException as e:
            error = f"⚠️ Posting failed: {e.text or e}"
        log.info("/fb %s -> failed: %s | by %s", url, error.lstrip("⚠️ "),
                 describe_user(interaction.user))

        try:
            msg = await interaction.edit_original_response(content=error)
            await msg.delete(delay=ERROR_DELETE_AFTER)
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(FacebookPosts(bot))
