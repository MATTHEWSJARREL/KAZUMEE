# Moving Kazumee from Railway to Fly.io

This gets the backend onto Fly.io behind **one stable domain, `api.kazumee.app`**.
Every client (dashboard, agent, Google OAuth, Lemon Squeezy webhook) talks to that
domain, so the next host move only means repointing DNS. No agent rebuild, no
re-sending zips to streamers.

> If you don't own `kazumee.app`, replace `api.kazumee.app` everywhere below (and in
> `fly.toml`, `vercel.json`, `kazumee-agent.py` → `DEFAULT_API_URL`) with your
> Fly hostname, e.g. `kazumee-api.fly.dev`.

Allow about 60–90 minutes. Do the steps in order.

---

## 0. Rotate everything Railway had (October breach)

Treat every secret that was in Railway's env as leaked. You'll set **new** values in step 5.

| Secret | Where to rotate | Notes |
|---|---|---|
| Postgres password | New DB in step 2 | Old Railway DB gets deleted at the end |
| `TOKEN_ENCRYPTION_KEY` | Generate new (below) | Encrypts YouTube tokens. Rotating means anyone connected re-clicks **Connect YouTube** once. |
| `GROQ_API_KEY` | console.groq.com → API Keys | Delete the old key |
| `AGENT_SIGNING_KEY` (if set) | Generate new | |
| `SENTRY_DSN` (if set) | Optional | DSNs are low-risk |

Agent tokens are stored as SHA-256 hashes, so a DB leak doesn't expose usable tokens.
To be thorough, regenerate yours in **Settings → Agent Token** after the move.

Generate keys:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"   # TOKEN_ENCRYPTION_KEY
python -c "import secrets; print(secrets.token_urlsafe(48))"                                  # OAUTH_STATE_SECRET
```

---

## 1. Install flyctl and create the app

```bash
# Windows PowerShell
iwr https://fly.io/install.ps1 -useb | iex
fly auth login
fly apps create kazumee-api        # if taken, pick another name and update `app =` in fly.toml
```

## 2. Postgres

Use any managed Postgres. **Neon's free tier** is plenty to start: create a project in
AWS Europe (Frankfurt) — the Fly app runs in `fra` next to it and copy the **pooled** connection string.

Move your data from Railway (run on your PC with Postgres client tools installed):

```bash
pg_dump  "<RAILWAY_DATABASE_URL>" --no-owner --no-acl -Fc -f kazumee.dump
pg_restore --no-owner --no-acl -d "<NEW_DATABASE_URL>" kazumee.dump
```

New billing columns and indexes are added automatically on first boot.

## 3. Clip storage volume

```bash
fly volumes create kazumee_clips --region fra --size 10
```

Existing MP4s on Railway's volume are optional to copy. DB rows survive, and new clips
land on Fly. To keep old ones, `tar` the Railway volume and `fly ssh sftp` it into
`/app/data/clips`.

## 4. Google Cloud: YouTube OAuth client

1. console.cloud.google.com → new project **Kazumee**.
2. **APIs & Services → Library →** enable **YouTube Data API v3**.
3. **OAuth consent screen** → External → app name *Kazumee*, support email, logo,
   homepage `https://kazumee.vercel.app`, privacy policy URL.
   Scope: `.../auth/youtube.readonly`. While in **Testing**, add each streamer's Gmail
   under **Test users** (up to 100).
4. **Credentials → Create credentials → OAuth client ID → Web application**
   - Authorized redirect URI: `https://api.kazumee.app/api/platforms/youtube/callback`
5. Copy the **Client ID** and **Client secret**.

**Before opening to the public:** `youtube.readonly` is a *sensitive* scope, so submit
the consent screen for Google verification (privacy policy, homepage and a short demo
video of the Connect flow). Until then, only test users can connect, and they'll see
an "unverified app" warning they can click through.

### YouTube API quota (read this)

Quota per Google Cloud project: **10,000 units/day**. Kazumee uses:

- `liveBroadcasts.list` (is the streamer live?): **1 unit**, once a minute, only while
  that streamer's agent is online
- `liveChatMessages.list` (read chat): **5 units**, every 15 s while live

That's roughly **1,200 units per live streaming hour**, so the free quota covers about
**8 live hours per day across all streamers combined**. Fine for the first 2–3
streamers. Before onboarding more, request a quota increase (**IAM & Admin → Quotas**,
YouTube Data API v3 → *Apply for higher quota*; it's free but involves a compliance review).
After the increase you can also lower `YOUTUBE_POLL_INTERVAL` to 5–8 s for faster clips.

## 5. Lemon Squeezy

1. **Store → Products → New product** ×2, both **Subscription**, monthly:
   - *Kazumee Creator*: $9
   - *Kazumee Pro*: $19
2. Open each product and copy its **Variant ID**.
3. **Settings → API → New API key**.
4. **Settings → Webhooks → +**
   - URL: `https://api.kazumee.app/api/billing/webhook`
   - Signing secret: any long random string (save it)
   - Events: all `subscription_*` events
5. Your **Store ID** is under Settings → Stores.

Test mode works end to end with test cards; flip the store to live when ready.

## 6. Secrets on Fly

```bash
fly secrets set \
  DATABASE_URL="postgresql://...neon.../neondb?sslmode=require" \
  TOKEN_ENCRYPTION_KEY="<new fernet key>" \
  OAUTH_STATE_SECRET="<new random>" \
  YOUTUBE_CLIENT_ID="<...>.apps.googleusercontent.com" \
  YOUTUBE_CLIENT_SECRET="<...>" \
  LEMONSQUEEZY_API_KEY="<...>" \
  LEMONSQUEEZY_STORE_ID="<...>" \
  LEMONSQUEEZY_VARIANT_CREATOR="<variant id>" \
  LEMONSQUEEZY_VARIANT_PRO="<variant id>" \
  LEMONSQUEEZY_WEBHOOK_SECRET="<signing secret>" \
  GROQ_API_KEY="<new key>"
```

Also set where the dashboard lives and where Google sends users back (change these later
when you move from the Vercel preview / `fly.dev` to production / `api.kazumee.app`):

```bash
fly secrets set \
  FRONTEND_URL="https://kazumee.vercel.app" \
  FRONTEND_ORIGINS="https://kazumee.vercel.app" \
  YOUTUBE_REDIRECT_URI="https://api.kazumee.app/api/platforms/youtube/callback"
```

`FRONTEND_ORIGINS` takes a comma-separated list (e.g. production + a preview URL).

Optional tuning (plain env, no redeploy logic needed):
`PLAN_FREE_MONTHLY_CLIPS` (default 20), `PLAN_CREATOR_MONTHLY_CLIPS` (300),
`PLAN_PRO_MONTHLY_CLIPS` (-1 = unlimited), `YOUTUBE_POLL_INTERVAL` (15).

## 7. Deploy

```bash
fly deploy
fly logs          # wait for: "Application startup complete" and "[CHAT→POLLER] Cold-start backlog skip enabled"
curl https://kazumee-api.fly.dev/api/health
```

**Keep it at exactly one machine.** The connected-agent registry lives in memory.
`fly.toml` pins `min_machines_running = 1` and disables auto-stop. Never run
`fly scale count 2` until the registry moves to Redis.

## 8. Domain

```bash
fly certs add api.kazumee.app
```

Add the DNS records it prints (usually a `CNAME api → kazumee-api.fly.dev`), then
`fly certs show api.kazumee.app` until it says **Issued**.

## 9. Frontend (Vercel)

Project → Settings → Environment Variables:
`REACT_APP_API_URL = https://api.kazumee.app` (Production + Preview), then **Redeploy**.
`vercel.json` already defaults to that domain.

## 10. Agent

Rebuild **once** so the default URL becomes `api.kazumee.app` (same build steps as before:
python.org 3.11 venv, `pip install -r requirements-agent.txt pyinstaller`,
`rm -rf build dist KazumeeAgent.spec`, PyInstaller `--onedir --windowed`, zip the **whole**
`dist/KazumeeAgent` folder).

Streamers on the old zip can switch without a new download by adding
`"api_url": "https://api.kazumee.app"` to `%USERPROFILE%\.kazumee_agent_config.json`.

**OBS tip for streamers:** set **Settings → Output → Replay Buffer → Maximum Replay
Time to 60–90 s**. Chat reacts a few seconds after the moment and Kazumee polls chat
every 15 s, so a 20 s buffer can miss the start of the play.

## 11. Verify live (the checklist that matters)

1. Sign in on kazumee.vercel.app → **Settings → Connections → Connect YouTube** →
   pick your channel → you're back on Settings with "YouTube connected!".
2. Start KazumeeAgent (tray goes green) with OBS open.
3. Go live (unlisted is fine). Within ~1 minute, Connections shows **LIVE · watching chat**
   and `fly logs` shows `[YOUTUBE] Streamer N: LIVE detected`.
4. Spam chat from a second account (or a friend): watch for
   `[CHAT→DETECTOR] fed N` → `[MOMENT] DETECTED streamer=N` → `CLIP CREATED`.
5. The clip appears on the dashboard **without refreshing**.
6. **Plan & Billing → Upgrade to Creator** → pay with a Lemon Squeezy test card → you're
   returned to Settings and the plan flips to Creator within a few seconds.
7. End the stream; within a minute Connections returns to "Connected · waiting for stream".

## 12. Shut Railway down

Once step 11 passes: delete the Railway service **and** its Postgres + volume.
