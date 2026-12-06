# FrostyBot

A Discord bot with two jobs:

- **🐝 Bee Swarm Simulator reminders**: button panels that ping you when planters, bosses, stations and timers are ready again.
- **🎬 Video re-uploader**: `/reel` re-posts a Facebook, TikTok, X or Reddit video with an info card.

Type **`/help`** in Discord any time to see the commands you can use.

---

## Commands

### Everyone

| Command | What it does |
|---|---|
| `/help` | Shows what the bot can do and its commands (only you see the reply). |
| `/reel link: [video_only:]` | Downloads a Facebook, TikTok, X or Reddit video and posts it in the channel. Set `video_only: True` to post just the video without the info card. |
| `/my-reminders` | Lists your active reminders, grouped by panel (only you see it). |
| `/set-respawn-time percentage:` | Sets your monster respawn reduction (0–50%) so boss reminders on the Mob Bosses panel are shorter. Reset existing boss reminders afterwards to apply it. |

### Admins (need Administrator)

| Command | What it does |
|---|---|
| `/set-panel` | Posts all Bee Swarm panels in the current channel. |
| `/set-panel-order panels:` | Posts only the panels you list, in your order, comma-separated (e.g. `station_beesmas,station_base,favorite_panel`). |
| `/setup-favorite-panel-frosty` | Posts the Favorites panel. |
| `/set-destination channel:` | Sets the channel where reminder and timer pings are sent (defaults to the current channel). |
| `/dump-panel-config` | Sends you the bot's `panel_config.json` as a backup. |

> **Total: 9 slash commands**: 4 for everyone, 5 for admins, plus the bot-owner-only `/set-cookies` (see [Reddit login cookies](#reddit-login-cookies)).
> Only `/reel` and `/help` work outside servers that have the bot (see [User install](#user-install)).

---

## 🎬 Video re-uploader

Use **`/reel link:`** and the bot posts the video file with an info card. The bot does **not** read chat for links, so nothing gets re-posted unless someone asks for it with `/reel`.

| Platform | Links it recognises | Stats shown |
|---|---|---|
| Facebook | `facebook.com/reel/…`, `/share/r/…`, `/share/v/…`, `/watch?v=…`, `…/videos/…`, `fb.watch/…` | Views · Reactions · Comments · Shares |
| TikTok | `tiktok.com/@user/video/…`, `vm.tiktok.com/…`, `vt.tiktok.com/…`, `tiktok.com/t/…` | Views · Likes · Comments · Shares |
| X / Twitter | `x.com/…/status/…`, `twitter.com/…/status/…` | Views · Likes · Reposts · Replies |
| Reddit | `reddit.com/r/…/comments/…`, `reddit.com/r/…/s/…`, `redd.it/…`, `v.redd.it/…` | Upvotes · Comments |

**Info card:** uploader and length (click to open the original post) · caption · stats in short form like 1.3M (missing ones are hidden) · site logo and post time (in each viewer's timezone). Add `video_only: True` to skip the card.

**Limits**
- Videos up to **5 minutes**. Live streams are refused.
- Uploads up to the server's limit: **10 MB**, or **50 MB** on servers boosted enough to allow it. Bigger videos are shrunk with ffmpeg when possible.
- One link per `/reel`.

**Reddit needs a login.** Reddit now refuses all video downloads from logged-out visitors, so Reddit links only work after you give the bot a Reddit account's cookies (see [Reddit login cookies](#reddit-login-cookies)).

**Not supported:** YouTube, Instagram and Threads. YouTube and Instagram often block downloads from servers or need a login, and the downloader has no Threads support yet.

---

## 🐝 Bee Swarm panels

An admin posts the panels with `/set-panel`. Then anyone can click:

| Panel | Buttons |
|---|---|
| Caustic Wax planters | Plastic, Candy, Tacky, Pesticide, Red/Blue Clay, Heat-Treated, Hydroponic, Petal |
| Swirled Wax planters | the planter placements that guarantee Swirled Wax |
| Special planter drops | Super Smoothie, Glue, Stinger, Loaded Dice, Neonberry, Red Extract, Enzyme, Blue Extract, Oil |
| Mob Bosses | King Beetle, Tunnel Bear, Coconut Crab, Stump Snail, Commando Chick, Stickbug (uses your `/set-respawn-time`) |
| Memory Match | Normal, Mega, Night, Extreme, Winter |
| Base stations & dispensers | Wealth Clock, Honey Storm, Special Sprout, Mythic Meteor, Wind Shrine, Sticker Printer, Field Booster, Coconut/Glue/Ant Pass/Robo Pass Dispenser |
| Beesmas stations | Stocking, Beesmas Feast, Snow Bear, Snow Machine, Robo Party Cake, Honeyday Candle, Samovar, Lit Art, Gummy Beacon |
| Periodic Timers | Mondo Chick (:00), Puffshroom (:15/:45), Remind 1 or 2 minutes early. These are toggles, not one-off reminders. |
| Favorites | a mix of the most-used buttons from the panels above |

- **Click a button**: a reminder starts for that cooldown. You get pinged in the reminder channel when it's ready.
- **Click again while it's running**: you can **Cancel** or **Reset** it. Only you can change your own reminders.
- **`/my-reminders`**: see all of them.

---

## Running the bot

### Discord setup (Developer Portal)

1. **Bot** page: enable **Message Content Intent** and **Server Members Intent**.
2. Invite the bot with the `bot` and `applications.commands` scopes and these permissions: *Send Messages*, *Embed Links*, *Attach Files*, *Read Message History*.

#### User install
To use `/reel` and `/help` in servers that **don't** have the bot, or in DMs:
1. Go to **Installation** and tick **User Install** (keep **Guild Install**).
2. Under *Default Install Settings → User Install*, add the scope `applications.commands`.
3. Open the install link and choose **Add to My Apps**.

### Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `DISCORD_BOT_TOKEN` | ✅ | Bot token (`DISCORD_TOKEN` also works). |
| `DATA_DIR` | for hosting | Folder for `panel_config.json` (e.g. `/data` on a Railway volume). |
| `PROXY_URL` | optional | `http://user:pass@host:port` if a video site blocks the server's IP. |
| `COOKIES_TXT` / `COOKIES_FILE` | optional | Login cookies (needed for Reddit). See [Reddit login cookies](#reddit-login-cookies). Without either, the bot also checks `$DATA_DIR/cookies.txt`. |

### Local (Python)
```powershell
python -m venv venv; .\venv\Scripts\pip install -r requirements.txt
```
```powershell
$env:DISCORD_BOT_TOKEN = "your-token"; .\venv\Scripts\python bot.py
```
ffmpeg must be installed for HD videos and shrinking (`winget install Gyan.FFmpeg`).

### Docker (keeps data in `./data`)
Put `DISCORD_BOT_TOKEN=…` in a `.env` file, then:
```powershell
docker compose up -d --build
```
```powershell
docker compose logs -f
```

### Reddit login cookies

Reddit only allows video downloads for logged-in accounts. Use a **spare Reddit account**, not your main one: the cookie gives full access to that account, and automated downloads can get an account flagged.

**Easiest: `/set-cookies` (bot owner only)**
1. Log in to reddit.com in your browser with the spare account.
2. Open dev tools (F12) → **Application** (Chrome/Edge) or **Storage** (Firefox) → **Cookies** → `https://www.reddit.com`.
3. Copy the **Value** of the `reddit_session` cookie.
4. In Discord, run `/set-cookies reddit_session:` and paste it. The reply is only visible to you, and the value is never shown or logged.

Run `/set-cookies` with no value to check whether a login is set, or `/set-cookies reddit_session: clear` to remove it. To update an expired login, just run it again with the new value; no restart needed. The cookie is saved to `$DATA_DIR/cookies.txt`, so on Railway it lives on the `/data` volume.

**Alternatively, a full cookies file:** export reddit.com's cookies in Netscape `cookies.txt` format (e.g. *Get cookies.txt LOCALLY*, current site only) and save it as `data/cookies.txt` (Docker) or `cookies.txt` in the project folder, or paste its contents into a `COOKIES_TXT` variable (Railway). A cookie set with `/set-cookies` takes priority over `COOKIES_TXT`.

Keep cookies secret: never commit them or paste them in a public chat. `cookies.txt` is git-ignored and excluded from the Docker image. Cookies expire eventually; when Reddit links start saying the login doesn't work anymore, export fresh ones.

### Railway
Deploys from the `Dockerfile`. Set `DISCORD_BOT_TOKEN`, add a volume at `/data`, and set `DATA_DIR=/data`. See [DEPLOY.md](DEPLOY.md).

> Only run **one** copy of the bot per token at a time. Two copies cause double video posts and double reminder pings.

---

## Logs

Every slash command and every video download is logged to the console (Docker/Railway logs):

```
2026-12-01 12:30:05 INFO     frostybot.usage /reel link=https://vm.tiktok.com/ZM1/ | by frosty (6064…) | in BSS Club #general
2026-12-01 12:30:09 INFO     frostybot.usage /reel TikTok https://vm.tiktok.com/ZM1/ -> posted (3.1 MB) | by frosty (6064…)
```

---

## Project layout

```
bot.py                 starts the bot, loads everything below
core/                  shared services: config, reminders, admin commands, /help, usage log
panels/                one file per Bee Swarm panel
features/video_links.py  the video re-uploader and /reel
data/                  local Docker data (git-ignored)
```

Adding a feature: drop a new `.py` file with an `async def setup(bot)` into `features/` and it's loaded automatically. Its slash commands also appear in `/help` under "Other".
