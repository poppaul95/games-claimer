# games-claimer

<p align="center">
  <img alt="logo-free-games-claimer" src="https://user-images.githubusercontent.com/493741/214588518-a4c89998-127e-4a8c-9b1e-ee4a9d075715.png" />
</p>

> Customized fork of [P-Adamiec/Free-Games-Claimer-Remaster](https://github.com/P-Adamiec/Free-Games-Claimer-Remaster), originally inspired by [vogler/free-games-claimer](https://github.com/vogler/free-games-claimer). 
>
> ℹ️ **Are you coming from the original Node.js version?**  
> For a comprehensive, file-by-file breakdown of what changed, dropped features, stealth automation upgrades, and architectural differences, **please read [MODIFICATIONS.md](./MODIFICATIONS.md).**

Automatically claims free games on:

- <img alt="logo steam" src="https://store.steampowered.com/favicon.ico" width="20" align="middle" /> **Steam** – via [SteamDB](https://steamdb.info/upcoming/free/) scraping (only *Free to Keep*, not *Play for Free*)
- <img alt="logo epic-games" src="https://github.com/user-attachments/assets/82e9e9bf-b6ac-4f20-91db-36d2c8429cb6" width="20" align="middle" /> **Epic Games Store** – weekly free games
- <img alt="logo prime-gaming" src="https://github.com/user-attachments/assets/7627a108-20c6-4525-a1d8-5d221ee89d6e" width="20" align="middle" /> **Amazon Prime Gaming** – monthly Prime Gaming catalogue + GOG key redemption
- <img alt="logo gog" src="https://github.com/user-attachments/assets/49040b50-ee14-4439-8e3c-e93cafd7c3a5" width="20" align="middle" /> **GOG** – periodic free giveaways

**Gamerpower API** routing to indirect stores:
- <img alt="logo fanatical" src="https://www.fanatical.com/favicon.ico" width="20" align="middle" /> **Fanatical** – auto-bypasses cookie banners and hooks Steam accounts to grab weekly PC drops.
- <img alt="logo itchio" src="https://itch.io/favicon.ico" width="20" align="middle" /> **Itch.io** – DRM-free indie giveaways
- <img alt="logo indiegala" src="https://www.indiegala.com/favicon.ico" width="20" align="middle" /> **IndieGala** – free Steam keys & DRM-free games
- <img alt="logo alienware" src="https://www.alienwarearena.com/favicon.ico" width="20" align="middle" /> **Alienware Arena** – (Notify-only) ARP point giveaways

Runs as a Docker container with a built-in scheduler (every 12 hours). Login via **VNC in browser** or automated credentials.

---

## Quick start

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/) and Docker Compose

> 🟢 **New to Docker on Windows?** Read the step-by-step [**WINDOWS_BEGINNER_GUIDE.md**](./WINDOWS_BEGINNER_GUIDE.md) to set up Docker Desktop, optimize RAM limits, and use Dockhand to deploy this flawlessly.

### 1. Clone and configure

```bash
git clone https://github.com/poppaul95/games-claimer.git
cd games-claimer
cp .env.example .env  # or edit the existing .env
```

Edit `.env` with your credentials:

```ini
# Epic Games
EG_EMAIL=your@email.com
EG_PASSWORD=your_password

# Prime Gaming (Amazon)
PG_EMAIL=your@email.com
PG_PASSWORD=your_password

# GOG
GOG_EMAIL=your@email.com
GOG_PASSWORD=your_password

# Steam
STEAM_USERNAME=your_username
STEAM_PASSWORD=your_password

# Notifications
DISCORD_WEBHOOK=https://discord.com/api/webhooks/...

# Run only specific stores (comma-separated)
# Leave commented to run ALL
# STORES=steam,prime,gog
```

### 2. Build and run

```bash
docker compose up -d --build
```

### 3. Login (first run)

Open **http://localhost:7080** in your browser to access the VNC session.

Each store will wait for you to login manually on the first run if you don't supply credentials. After that, session cookies are natively restored using persistent browser profiles!

### 4. Monitor

To see what the bot is doing in real-time regardless of your current terminal folder, inspect the container directly:
```bash
docker logs -f fgc-remaster
```

---

## Configuration

Options are set via environment variables in `.env`:

| Variable | Default | Description |
|---|---|---|
| `SHOW` | `1` | Show browser window (VNC). |
| `WIDTH` | `1280` | Browser/VNC screen width. |
| `HEIGHT` | `720` | Browser/VNC screen height. |
| `NOVNC_PORT` | `7080` | noVNC web access port. |
| `VNC_IP` | `localhost`| Custom IP/Hostname for VNC notification links. |
| `SCHEDULER_HOURS`| `12` | Hours interval for the built-in scheduler runs. |
| `STORE_TIMEOUT`  | `900` | Per-store execution timeout in seconds (cleans up Chrome and moves to the next store on timeout). |
| `VNC_LOGIN_TIMEOUT`| `180` | Seconds to wait for you to log in via VNC manually. |
| `EG_EMAIL` | | Epic Games login email. |
| `EG_PASSWORD` | | Epic Games login password. |
| `EG_OTPKEY` | | Epic Games 2FA OTP key. |
| `EG_PARENTALPIN` | | Epic Games Parental Controls PIN. |
| `PG_EMAIL` | | Prime Gaming (Amazon) email. |
| `PG_PASSWORD` | | Prime Gaming password. |
| `PG_OTPKEY` | | Prime Gaming 2FA OTP key. |
| `PG_FORCE_CHECK_COLLECTED` | `0` | Force re-check already marked 'claimed' games. |
| `PG_REDEEM` | `0` | Try to redeem keys automatically on external stores. |
| `PG_CLAIMDLC` | `0` | Try claiming DLCs as well (experimental). |
| `GOG_EMAIL` | | GOG login email. |
| `GOG_PASSWORD` | | GOG login password. |
| `GOG_NEWSLETTER` | `0` | Keep newsletter sub after claiming (1 = keep). |
| `GOG_FORCE_REDEEM` | `0` | Force re-redeem old GOG codes from Prime Gaming. |
| `GOG_OTP_ENABLE` | `false`| Use backup codes for GOG 2FA. |
| `GOG_OTP_CODES` | | Comma-separated list of GOG backup codes. |
| `STEAM_USERNAME` | | Steam username. |
| `STEAM_PASSWORD` | | Steam password. |
| `STORES` | *(all)* | Comma-separated list of stores to run. |
| `RESET_DB_GAMES` | `false` | Retroactively erase any database claims recorded within the last 7 days upon execution. Assists in clearing false positives. |
| `FANATICAL_ENABLE`| `false`| Enable Fanatical claiming via GamerPower. |
| `FANATICAL_EMAIL` | | Fanatical account email. |
| `FANATICAL_PASSWORD`| | Fanatical account password. |
| `ALIENWARE_ENABLE`| `false`| Enable Alienware Arena notifications via GamerPower. |
| `ITCHIO_ENABLE`| `false`| Enable Itch.io claiming via GamerPower. |
| `ITCHIO_EMAIL` | | Itch.io account email. |
| `ITCHIO_PASSWORD` | | Itch.io account password. |
| `INDIEGALA_ENABLE`| `false`| Enable IndieGala claiming via GamerPower. |
| `INDIEGALA_EMAIL` | | IndieGala account email. |
| `INDIEGALA_PASSWORD`| | IndieGala account password. |
| `UNKNOWN_STORES_ENABLE`| `false`| Open unsupported external stores for manual claiming via VNC. |
| `BROWSER_DIR` | `data/browser` | Browser profile directory (persists cookies/sessions). |
| `DEBUG` | `0` | Shows verbose actions the bot takes. |
| `DRYRUN`| `0` | Click "claim" buttons but do not submit / perform final purchase. |
| `DISCORD_WEBHOOK` | | Discord webhook URL for notifications. |
| `NOTIFY_SUMMARY` | `1` | Set to 0 to disable game claim summaries. |
| `NOTIFY_ERRORS` | `1` | Set to 0 to disable fatal error alerts. |
| `NOTIFY_CLAIM_FAILS`| `1` | Set to 0 to disable alerts for unclaimable games. |
| `NOTIFY_LOGIN_REQUEST`| `1` | Set to 0 to disable VNC login request pings. |

### Selective module execution

Run only specific stores using accepted module aliases (`steam`, `epic`, `prime`, `gog`, `amazon`):

```bash
# Method 1: Via environment variable (recommended)
# Edit .env: STORES=steam,amazon

# Method 2: Temporary execution via Docker Compose
STORES=epic,gog docker compose up -d

# Method 3: One-off immediate run inside Docker (ignores scheduler)
docker compose run --rm app python main.py steam gog --once
```

---

## Architecture

```
games-claimer/
├── main.py                 # Entry point + scheduler + CLI + run_once_stores.json trigger
├── run-claimer.js          # Home-server wrapper & Discord embed summary reporter
├── docker-compose.yml      # Container configuration
├── Dockerfile              # Ubuntu + Chrome + TurboVNC + xdotool + Python
├── docker-entrypoint.sh    # Lock cleanup, X11 wait, TurboVNC/noVNC startup
├── MODIFICATIONS.md        # Codebase overhaul technical reference
├── WINDOWS_BEGINNER_GUIDE.md
├── .env                    # Your local configuration (gitignored)
├── .env.example            # Configuration template
└── src/
    ├── version.py          # Version string
    ├── core/               # Shared engine components
    │   ├── browser_utils.py# Safe CDP eval, xdotool/JS blocker dismissal, iframe & click helpers
    │   ├── claimer.py      # BaseClaimer & CDP stealth patches
    │   ├── config.py       # Typed configuration loader (.env → Python)
    │   ├── database.py     # SQLAlchemy models, SQLite engine & legacy JSON export
    │   └── notifier.py     # Modular Discord/Apprise webhooks
    └── stores/             # Store-specific claiming modules
        ├── epic.py         # Epic Games Store
        ├── prime.py        # Amazon Prime Gaming
        ├── gog.py          # GOG (+ GOG code redemption from Prime)
        ├── steam.py        # Steam (SteamDB scraping)
        └── gamerpower.py   # GamerPower API (Fanatical, Itch.io, IndieGala, Alienware)
```

### How it works

1. **Scheduler** (`main.py`) runs every `SCHEDULER_HOURS` (default 12 hours), or on-demand via CLI / `data/run_once_stores.json` (including `manual_login` mode).
2. Each store module **starts its own browser** with an isolated profile, recalling session cookies (`--restore-last-session`), with Chrome password manager/passkeys/autofill disabled via managed policy and per-store timeouts (`STORE_TIMEOUT`).
3. **Login detection** checks the page DOM (not just cookies/DB), with automatic space/case normalization for `EG_OTPKEY` and `PG_OTPKEY`.
4. **Stealth & resilience** are handled via `nodriver` CDP patches and `browser_utils.py` (timeout-guarded JS evaluation, `xdotool`/Escape native dialog dismissal, and out-of-process iframe handling).
5. **Game discovery** utilizes specialized scrapers (like reading SteamDB to circumvent typical lists).
6. **Robust Database Storage** verifies historical success in `fgc.db` (SQLite) and exports legacy per-store JSON state (`data/*.json`) for external tooling such as `run-claimer.js`.
7. **Clean Notifications** filter out already-owned/skipped games and dispatch claimed, manual-action, and error summaries based on `.env` settings.

---

## Notifications

Set `DISCORD_WEBHOOK` in `.env` for Discord notifications about claimed games and errors. Use the respective `NOTIFY_...=0` flags to silence notification subsets if they generate too much noise.

For other services, [apprise](https://github.com/caronc/apprise) natively supports sending to Telegram, Slack, Matrix and more – just set the `NOTIFY` variable!

---

## Troubleshooting

| Issue | Solution |
|---|---|
| Store not logging in | Open VNC (`http://localhost:7080`) and login manually. Your credentials or session logic persist beautifully after first login. |
| Steam game not detected | Check that the game is listed on [SteamDB Free](https://steamdb.info/upcoming/free/). |
| GamerPower missing games | Certain platforms (Itch.io, IndieGala, Alienware, Fanatical) require explicit `{STORE}_ENABLE=true` toggles in configuration to activate their respective handlers. |
| Epic captcha | The stealth patches prevent 99% of captchas. EU 'Right of withdrawal' overlays are automatically accepted. If a rigorous manual prompt arrives, solve it once via VNC. |
| False positive claims | Set `RESET_DB_GAMES=true` in your `.env`, reboot the container, and the bot will forget the last 7 days of claims, allowing the logic to try claiming them again. |
| Container crashes on start | Check logs: `docker compose logs app --tail=50`. A clean restart purges `.X1-lock` bugs. |

---

## Credits

- Based on [P-Adamiec/Free-Games-Claimer-Remaster](https://github.com/P-Adamiec/Free-Games-Claimer-Remaster).
- Originally inspired by [vogler/free-games-claimer](https://github.com/vogler/free-games-claimer) – the original Node.js project.

---

## License

[AGPL-3.0](./LICENSE)

---

<p align="center">
<img alt="logo-fgc-remaster" src="logo.png" width="256" />
</p>
