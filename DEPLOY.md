# Deploying (Railway, Render, Fly.io, etc.)

Config is stored in `panel_config.json`. On many hosts, redeploy = fresh filesystem, so that file would be lost unless you use **persistent storage**. The bot respects the **`DATA_DIR`** env var: when set, it reads/writes `panel_config.json` inside that directory.

| Host | Persistent storage | What to do |
|------|---------------------|------------|
| **Railway** | Volume | Create volume, mount at `/data`, set `DATA_DIR=/data` |
| **Render** | Persistent disk | Add disk, set mount path (e.g. `/data`), set `DATA_DIR=/data` |
| **Fly.io** | Volume | Create volume, mount at e.g. `/data`, set `DATA_DIR=/data` |
| **VPS** (DigitalOcean, Linode, etc.) | Server disk is persistent | Optional: set `DATA_DIR` to a path you prefer; otherwise the default path in the app dir is fine |
| **Heroku** | No local disk | Use a database or external store instead; the volume approach does not apply |

## Option: Railway volume

1. **Create a volume** in your Railway project (Dashboard → your service → Variables → Volumes, or New → Volume). Mount path: `/data`.

2. **Set env var** in the same service:
   ```bash
   DATA_DIR=/data
   ```

3. The bot will read/write `panel_config.json` from `/data`, which persists across redeploys.

**First deploy:** The file won’t exist yet. Set up your panels as usual (e.g. slash commands); the bot will create `/data/panel_config.json` when it first saves.

**Existing config:** When `DATA_DIR` is set, the bot only ever reads `DATA_DIR/panel_config.json` — the `panel_config.json` in the repo is ignored. If that file doesn't exist yet, the bot starts with an empty config. To start with your current data on the server, copy the file into the volume once (e.g. via a one-off command or by pasting content into a file in `/data`), or just reconfigure panels after the first deploy.

**Corrupted config:** Saves are atomic (written to `panel_config.json.tmp`, then swapped in), so a crash mid-save can't leave a broken file. If the file is ever unreadable anyway, the bot refuses to use it instead of overwriting it, and saves a copy as `panel_config.json.corrupt-<timestamp>` next to it. Fix or restore the file and restart.

## Local Docker / own server

`docker compose up -d --build` runs the bot with `./data` mounted as `/data` (`DATA_DIR=/data`), so data persists between runs. See `docker-compose.yml`.

### Auto-update on Windows

`update.bat` checks GitHub for new commits on `master`; if there are any, it pulls them and rebuilds the bot. Schedule it once (use the real path):

```powershell
schtasks /create /tn "FrostyBot Update" /tr "C:\path\to\Ikkrix\update.bat" /sc minute /mo 10
```

It only runs while someone is signed in and Docker Desktop is running. To turn it off: `schtasks /delete /tn "FrostyBot Update"`.

---

## Alternative: database

For multiple instances or more structure, you can later move config to a database (e.g. Railway PostgreSQL) and change `core/config_service.py` to read/write there instead of the JSON file.

---

## Video downloader (`features/video_links.py`)

Re-uploads Facebook, TikTok and X (Twitter) videos (max 5 minutes, 10 MB / 50 MB on boosted servers) with an info embed. Only on request with `/reel link:` (the bot doesn't read chat for links). Also usable as a user-installed app: enable *User Install* under Installation in the Developer Portal and add it with an OAuth2 URL Generator link (*User Install*, scope `applications.commands`).

- The repo now has a `Dockerfile`, so Railway builds from it (this is what installs **ffmpeg**). Env vars and the `/data` volume work exactly as before.
- Downloaded videos go to a temp folder and are deleted after upload — they never touch the volume.
- Bot permissions needed in the channel: *Send Messages*, *Embed Links*, *Attach Files*.
- If Facebook starts blocking Railway's IP (errors like "login required" / "rate limit"), set `PROXY_URL=http://user:pass@host:port` to a residential proxy.
- If downloads break after a Facebook change, just redeploy — the build installs the newest yt-dlp.
