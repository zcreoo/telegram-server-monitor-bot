# Telegram Server Monitor Bot

A lightweight, **zero-dependency** Python 3 Telegram bot for monitoring one or two Linux servers, viewing live bar-gauge stats, managing Docker containers interactively, opening self-hosted web apps, and receiving proactive watchdog alerts.

- **Stdlib-only Python 3** — no `pip install`, no database, no extra agent daemons on your secondary host
- **Low footprint** — capped at `MemoryMax=64M` in systemd (typically uses ~14 MB RAM)
- **Single-user locked** — ignores every chat except your configured `TG_CHAT_ID`
- **Template-ready** — zero hardcoded IPs, hostnames, usernames, tokens, or personal data

---

## Features

- **Visual server cards** — CPU %, temperature (`hwmon` / `thermal_zone`), RAM usage, multi-disk usage, AC/battery power state (for laptops/UPS), load average, uptime, and running Docker container count with `▓`/`░` bar gauges and `🟢`/`🟡`/`🔴` indicators.
- **Live auto-refresh mode (`Live ON` / `Live OFF`)** — edits the dashboard message in place every 2 seconds (configurable), auto-stops after 5 minutes (`150` ticks), skips identical payloads, and honors Telegram `429 Retry-After` backoff.
- **Interactive Docker controls (`Containers`)** — lists containers across both hosts and opens per-container cards with safe **Start / Stop / Restart** buttons. Uses zero `shell=True`, validates names against `^[a-zA-Z0-9_.-]+$`, and checks the live `docker ps -a` list before running any command.
- **Quick Apps & Copy Links (`Apps`)** — configurable via `apps.json` with separate **Local (LAN)** and **Tailscale** views, clickable `url` buttons that open right inside Telegram's browser, and native one-tap `copy_text` inline buttons for URLs and SMB share paths.
- **Background watchdog alerts** — checks every 30 seconds with a 15-minute cooldown for repeated alerts:
  - Secondary host offline / back online (2 consecutive failures before alerting)
  - Unexpected reboot detection (`boot_id` change)
  - High CPU temperature (`>= 80°C`)
  - High RAM or disk usage (`>= 90%`)
  - AC unplugged / discharging or low battery (`< 40%`)
- **Dual-stack safe** — forces IPv4 resolution in `urllib` to avoid hangs on hosts with broken IPv6 routes to `api.telegram.org`.
- **Single-server or dual-server mode** — leave `SECONDARY_HOST` and `SECONDARY_USER` blank to monitor just the local host.

---

## Architecture

```mermaid
flowchart LR
    TG["Telegram Bot API (IPv4 HTTPS)"] <--> BOT["server-stats-bot.py (Primary Server)"]
    BOT --> LOCAL["Local /proc, /sys & Docker CLI"]
    BOT -->|"SSH BatchMode (optional)"| REMOTE["Secondary Server (/proc, /sys & Docker CLI)"]
    BOT -.-> CFG["server-stats-bot.env & apps.json"]
```

---

## Prerequisites

- **Primary server:** Linux with Python 3.9+, `systemd`, and (optional) `docker`
- **Secondary server (optional):** Linux reachable over LAN or Tailscale with `openssh-server`, Python 3, and (optional) `docker`
- **Telegram:** A bot token from `@BotFather` and your numeric Chat ID

---

## Quick Setup

### 1. Create a Telegram bot and get your Chat ID

1. Message [`@BotFather`](https://t.me/BotFather) on Telegram and send `/newbot`.
2. Choose a display name and username ending in `bot`, then save the **HTTP API token**.
3. Open your new bot in Telegram and tap **Start** (Telegram blocks bots from messaging you first).
4. Get your numeric Chat ID (for example, message `@userinfobot`, or inspect `https://api.telegram.org/bot<TOKEN>/getUpdates` after sending `/start`).

### 2. Prepare a Linux user with Docker access

Use a dedicated non-root user (or your normal server user) added to the `docker` group so container listing and controls work without `sudo`:

```bash
sudo usermod -aG docker YOUR_LINUX_USER
```

> **Security note:** Membership in the `docker` group grants root-equivalent access on that host. Only run this bot locked to your private `TG_CHAT_ID`.

### 3. (Optional) Configure passwordless SSH to your secondary server

On your **primary server**, as `YOUR_LINUX_USER`:

```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
ssh-copy-id -p 22 YOUR_SECONDARY_USER@YOUR_SECONDARY_HOST
```

Test non-interactive access (the bot runs with `BatchMode=yes`):

```bash
ssh -o BatchMode=yes -o ConnectTimeout=5 YOUR_SECONDARY_USER@YOUR_SECONDARY_HOST "python3 --version && docker ps --format '{{.Names}}'"
```

Make sure `YOUR_SECONDARY_USER` is also in the `docker` group on the secondary server if you want Docker stats and Start/Stop/Restart controls there.

### 4. Install the bot and configuration templates

```bash
git clone https://github.com/zcreoo/telegram-server-monitor-bot.git
cd telegram-server-monitor-bot

sudo install -m 755 server-stats-bot.py /usr/local/bin/server-stats-bot.py
sudo cp server-stats-bot.env.example /etc/server-stats-bot.env
sudo chmod 600 /etc/server-stats-bot.env
sudo chown YOUR_LINUX_USER:YOUR_LINUX_USER /etc/server-stats-bot.env

# Optional: Quick Apps & SMB links panel
sudo cp apps.example.json /etc/server-stats-bot-apps.json
sudo chmod 644 /etc/server-stats-bot-apps.json
```

Edit `/etc/server-stats-bot.env` with your bot token, Chat ID, server labels, IPs, and optional SSH details:

```bash
sudo nano /etc/server-stats-bot.env
```

Edit `/etc/server-stats-bot-apps.json` with your own LAN/Tailscale URLs and SMB paths (keep URLs starting with `http://` or `https://` — Telegram rejects placeholder strings in `url` buttons):

```bash
sudo nano /etc/server-stats-bot-apps.json
```

### 5. Install and start the systemd service

```bash
sudo cp server-stats-bot.service.example /etc/systemd/system/server-stats-bot.service
sudo sed -i 's/YOUR_LINUX_USER/your-actual-user/g' /etc/systemd/system/server-stats-bot.service

sudo systemctl daemon-reload
sudo systemctl enable --now server-stats-bot.service
sudo systemctl status server-stats-bot.service --no-pager
```

View live logs:

```bash
sudo journalctl -u server-stats-bot.service -f
```

Send `/start` to your bot in Telegram!

---

## Configuration Reference

### Environment variables (`/etc/server-stats-bot.env`)

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `TG_BOT_TOKEN` | Yes | — | Bot API token from `@BotFather` |
| `TG_CHAT_ID` | Yes | — | Authorized Telegram numeric Chat ID |
| `PRIMARY_NAME` | No | `server1` | Display name (also enables `/<name>` command) |
| `PRIMARY_IP` | No | *(blank)* | Optional IP label shown in the card header |
| `PRIMARY_ICON` | No | `🗄` | Emoji icon for the primary host |
| `PRIMARY_DISK_PATHS` | No | `/` | Comma-separated mount paths (e.g. `/,/mnt/storage`) |
| `SECONDARY_NAME` | No | `server2` | Display name for the secondary host |
| `SECONDARY_HOST` | No | *(blank)* | SSH host or IP (LAN or Tailscale). Leave blank for single-server mode |
| `SECONDARY_USER` | No | *(blank)* | SSH username on the secondary host |
| `SECONDARY_IP` | No | `SECONDARY_HOST` | Optional IP label shown in the card header |
| `SECONDARY_SSH_PORT` | No | `22` | SSH port on the secondary host |
| `SECONDARY_ICON` | No | `💻` | Emoji icon for the secondary host |
| `SECONDARY_DISK_PATHS` | No | `/` | Comma-separated mount paths on the secondary host |
| `BOT_TIMEZONE` | No | `UTC` | IANA timezone for card timestamps (e.g. `Asia/Kolkata`, `America/New_York`) |
| `APPS_CONFIG` | No | `/etc/server-stats-bot-apps.json` | Path to Quick Apps & SMB JSON file |
| `GATEWAY_IP` | No | *(blank)* | Optional custom router/gateway LAN IP (e.g. if your router doesn't use `.1`) |
| `TG_FORCE_IPV4` | No | `true` | Force IPv4 for Telegram API calls; set `false` for dual-stack IPv4/IPv6 fallback |
| `LIVE_REFRESH_SEC` | No | `2` | Live auto-refresh interval in seconds (min `1.5`) |
| `LIVE_MAX_TICKS` | No | `150` | Max edits before live mode auto-stops |
| `LIVE_MAX_SEC` | No | `305` | Max duration (seconds) before live mode auto-stops |
| `WATCHDOG_INTERVAL_SEC` | No | `30` | Watchdog polling interval in seconds |
| `ALERT_COOLDOWN_SEC` | No | `900` | Cooldown per alert type in seconds (`900` = 15 min) |
| `ALERT_CPU_TEMP_C` | No | `80` | CPU temperature alert threshold (`°C`) |
| `ALERT_RAM_PCT` | No | `90` | RAM usage alert threshold (`%`) |
| `ALERT_DISK_PCT` | No | `90` | Disk usage alert threshold (`%`) |
| `ALERT_BAT_LOW_PCT` | No | `40` | Low battery alert threshold (`%`) |

### Apps JSON schema (`/etc/server-stats-bot-apps.json`)

```json
{
  "notes": "Optional footer note displayed on Copy Links cards.",
  "apps": [
    {
      "name": "Media Server",
      "label": "🎬 Media Server",
      "host": "server2",
      "lan_url": "http://YOUR_SERVER2_LAN_IP:8096",
      "ts_url": "https://your-server2.your-tailnet.ts.net",
      "note": "Optional short note"
    }
  ],
  "smb": [
    {
      "name": "SMB Media",
      "host": "server2",
      "lan_path": "\\\\YOUR_SERVER2_LAN_IP\\Media",
      "ts_path": "\\\\YOUR_SERVER2_TAILSCALE_IP\\Media",
      "note": "user: <smb-user>"
    }
  ]
}
```

---

## Commands & Buttons

| Command | Action |
| --- | --- |
| `/start`, `/status` | Combined dashboard for both servers (or primary only in single-server mode) |
| `/primary` (or `/<PRIMARY_NAME>`) | Primary server stats card |
| `/secondary` (or `/<SECONDARY_NAME>`) | Secondary server stats card |
| `/containers` | List all Docker containers with clickable Start / Stop / Restart controls |
| `/apps`, `/links` | Open the Quick Apps chooser (**Local (LAN)**, **Tailscale**, **Copy Links**) |

---

## Security Notes

- Keep `/etc/server-stats-bot.env` at mode `0600` and never commit real `.env` or `apps.json` files (`.gitignore` excludes them by default).
- Every incoming message and button callback verifies `str(chat_id) == TG_CHAT_ID`.
- Container actions never invoke a shell (`subprocess.run([...])` argument list), reject names outside `^[a-zA-Z0-9_.-]+$`, and double-check live `docker ps -a` output before executing.
- SSH uses `BatchMode=yes` and `StrictHostKeyChecking=accept-new`.
- If you ever suspect your bot token leaked, revoke and rotate it immediately in `@BotFather` (`/revoke`).

---

## Troubleshooting

- **Bot logs `getUpdates error` / `[Errno 113] No route to host`:** Check outbound HTTPS to `api.telegram.org:443`. If you changed your router's LAN IP (custom `GATEWAY_IP`), update the static default route (`default via ...`) and DNS in `/etc/netplan/*.yaml` on each server and run `sudo netplan apply`. If IPv6 works while IPv4 is down, set `TG_FORCE_IPV4=false` to allow dual-stack fallback.
- **Telegram `429 Retry-After` warnings in Live mode:** Normal when editing cards very frequently; the bot automatically backs off using Telegram's `retry_after` value. Increase `LIVE_REFRESH_SEC` to `3`–`5` if you see frequent rate limits.
- **Secondary server shows `OFFLINE`:** Test the exact `ssh -o BatchMode=yes ...` command as `YOUR_LINUX_USER` (not `root`) to confirm the SSH key and `known_hosts` exist for that user.
- **Containers missing or actions fail:** Verify `YOUR_LINUX_USER` belongs to the `docker` group and restart the service (`sudo systemctl restart server-stats-bot.service`).
- **Timestamps stay in `UTC`:** Install your distro's `tzdata` package and double-check `BOT_TIMEZONE` uses a valid IANA name (e.g. `Asia/Kolkata`).
- **Telegram rejects `Apps` buttons (`Bad Request: inline keyboard button URL`):** Ensure every `lan_url` and `ts_url` in `apps.json` starts with `http://` or `https://` and has no spaces or placeholder brackets.

---

## License

MIT — see [LICENSE](LICENSE).
