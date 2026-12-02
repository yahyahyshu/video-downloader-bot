# Video downloader Telegram bot

Send a link → pick a quality → the bot sends the video back.

Built for yahya: YouTube, TikTok, Facebook, X/Twitter, Instagram (anything yt-dlp supports).

## How it works

- `bot.py` — long polling on the Telegram Bot API, stdlib only. No pip deps beyond the `yt-dlp` binary.
- Sends the link: the bot runs `yt-dlp -J` to list real formats, shows buttons for the heights that fit
  under the upload cap with an estimated size, then downloads that exact format and uploads it.
- `/start` or `/help` — usage text.

## Limits you cannot code around

- **50 MB per file.** Telegram's own FAQ: "Bots can currently send files of any type of up to 50 MB
  in size." Long videos at 1080p will not fit. The bot hides qualities that are estimated too big and
  refuses anything over the cap after download. Raising this needs a self-hosted Bot API server.
- **Datacenter IPs get refused by YouTube and TikTok.** YouTube returns "Sign in to confirm you're not
  a bot" on every player client from a cloud IP. Fix: put a `cookies.txt` in place (see below) from a
  logged-in account. Without it, expect Facebook / X / Instagram to work and YouTube to mostly fail.
- **ffmpeg merging** (separate video + audio streams) is needed for most YouTube/Instagram qualities.
  On a small instance that is the memory-heavy step; the bot caps at one download at a time per chat.

## Environment

| var | default | meaning |
|---|---|---|
| `BOT_TOKEN` | required | token from @BotFather |
| `PORT` | 7860 | tiny health endpoint so the host sees a live web service |
| `COOKIES_FILE` | `/data/cookies.txt` (optional) | Netscape cookies file, used for the hosts in `COOKIES_PLATFORMS` |
| `COOKIES_PLATFORMS` | `youtube,tiktok,instagram,facebook` | which hosts get the cookies |
| `WORK_DIR` | `/tmp/dlwork` | temp downloads |
| `INFO_TIMEOUT` / `DL_TIMEOUT` | 90 / 900 | seconds |

## Deploy (Docker)

```
docker build -t dlbot .
docker run -d --restart=always -e BOT_TOKEN=... -p 7860:7860 dlbot
```

On Northflank (free Sandbox, always-on, no sleeping): new service → build from this repo/Dockerfile →
add `BOT_TOKEN` as a secret → deploy. The free Sandbox covers up to $20/month of resources across 2
services, so keep the instance small (0.25–0.5 vCPU, 512 MB–1 GB).

Render free is **not** a good home for this: 750 free instance hours per workspace per month, and the
WhatsApp relay already uses nearly all of them; a second always-on service would get both suspended.

## Cookies (the only way YouTube works from a server)

Export cookies for youtube.com from a logged-in account (browser extension "Get cookies.txt"), save as
Netscape format, mount at `COOKIES_FILE`. Use a throwaway account, not a main one: scraping can get the
account flagged. Cookies expire, so expect to refresh them every few weeks.
