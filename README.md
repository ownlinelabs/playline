# Playline

> **Part of [Ownline Labs](https://github.com/ownlinelabs)** — *Local-first apps you actually own.*

**[View Full-Screen Screenshot Gallery](https://jackberrycarter.github.io/playline/)**

A self-hosted PlayStation playtime tracker, year-in-review dashboard, trophy
hunter, and squad leaderboard — running on your own hardware with zero
subscriptions, zero third-party cloud tracking, and zero external Python
dependencies.

## Why this exists

Sony only exposes all-time hours per game and a once-a-year marketing recap.
I wanted to know how much I was actually playing each week ("is this a hobby
or a part-time job?"), compare trophies and hours with my squad, and see which
platinums and easy trophies were actually within reach — all running locally
on my own server.

I'm not a professional programmer — this was built by directing AI coding
assistants through a long series of conversations: I described what I wanted,
tested it against my real PlayStation library, caught the edge cases in Sony's
API, and kept iterating.

## What it does

- **Daily & weekly playtime tracking** — takes nightly snapshots of your
  all-time hours and diffs them (with late-credit reattribution so offline
  console syncs land on the right day), plus 10-minute live tracking that
  counts the session currently in progress and builds a "when you played"
  session timeline.
- **Game-of-the-day dynamic theming** — samples the cover art of whatever
  game you played most today and recolors the entire dashboard around its
  palette; individual game pages wear their own cover art theme.
- **PlayStation Wrapped story mode (`#wrapped=YYYY`)** — 11 auto-advancing
  Spotify-Wrapped-style year-in-review slides with keyboard/tap navigation and
  a one-screen summary card.
- **Day, week, and game drill-downs** — single-screen breakdowns with
  game-art pie/donut slices, daily activity heatmaps, hourly and weekday
  charts, and per-game trophy grids.
- **Easy Trophies (`#easy`) & Platinum Chase (`#plat`)** — surfaces unearned
  base-game trophies with high global completion rates (deduped across PS4/PS5
  versions) and lists every started platinum within striking distance, with
  quick guide/walkthrough links.
- **Trophy detail cards** — click any trophy anywhere in the app for rarity
  rank, earned timestamp, "Day N of playing", same-day trophies, and guide
  searches.
- **The Squad (friends)** — live online presence, weekly and all-time
  leaderboards with verdict tiers (*casual*, *side hustle*, *part-time job*,
  *full-time job*), squad activity feed (started, platted, leveled up, passed
  you in hours), friend Platinums panel, and a **Trophy Face-Off (`#vs=`)**
  matrix comparing every trophy across the squad with first-to-earn crowns.
- **Built-in Share Mode & optional read-only public mirror** — press `S` (or
  expose the dedicated loopback port `8791`) for a privacy-safe view that
  strips your PSN ID, online status, play timeline, and friend usernames
  server-side while keeping anonymous per-game friend counts and anonymized
  `Friend 1..N` trophy face-offs.
- **Optional extras** — Monday email playtime report and Home Assistant MQTT
  sensor publishing.

## Running it

Needs Python 3.9+ (standard library only — no `pip install`, no build step) or
Docker.

### 1. Authenticate with Sony

Sign in at [playstation.com](https://www.playstation.com), then open
`https://ca.account.sony.com/api/v1/ssocookie` in the same browser. Copy the
`npsso` string and `expires_in` seconds, then run:

```bash
python3 playline.py init <your-npsso> <expires_in>
```

Your `npsso` cookie lasts about 60 days; Playline automatically refreshes
short-lived OAuth tokens from it and warns you a week before renewal is due.

### 2. Pull initial data & start the dashboard

```bash
python3 playline.py snapshot
python3 server.py build
python3 friends.py snapshot     # optional: squad & trophy face-off
python3 server.py serve
```

Visit `http://<host>:8790` for the full LAN dashboard. If you want a read-only
public mirror behind a reverse proxy or tunnel, point it at
`127.0.0.1:8791` (set `PLAYLINE_PUBLIC_PORT=0` to disable it).

### Running with Docker

```bash
cp .env.example .env
docker compose up -d --build
docker compose exec playline python3 playline.py init <npsso> <expires_in>
docker compose exec playline python3 playline.py snapshot
docker compose exec playline python3 server.py build
```

See `contrib/crontab.example` and `contrib/playline.service` for scheduling
the 10-minute live check, nightly snapshot, 2-hour squad refresh, and nightly
dashboard rebuild.

## Privacy & security

**There is no login on the LAN port (`8790`).** Keep it on your LAN or behind
a VPN like Tailscale. Only the separate read-only mirror (`127.0.0.1:8791`) is
designed to sit behind a public reverse proxy or tunnel — it strips your PSN
ID, online presence, session timeline, and friend identities server-side, and
locks down `/img` so it cannot be used as an open image proxy.

## Under the hood

Three stdlib-only Python files (`playline.py`, `server.py`, `friends.py`), one
self-contained vanilla HTML/CSS/JS frontend (`static/index.html`), and
vendored fonts (`static/fonts/`) with zero external CDNs.

## The Ownline Labs Suite

Local-first, self-hosted apps built to run on hardware you own — no subscriptions, no cloud lock-in.

| App | Domain | What it does |
|---|---|---|
| **[Cashline](https://github.com/jackberrycarter/cashline)** | Money | Household cash-flow register, envelope budget, bank sync & AI Coach |
| **[Lifeline](https://github.com/jackberrycarter/lifeline)** | Health | Nutrition, weight & workout tracker with label scanning & AI Coach |
| **[Homeline](https://github.com/jackberrycarter/homeline)** | Home | Home Assistant live-wallpaper dashboard & local private voice stack |
| **[Streamline](https://github.com/jackberrycarter/streamline)** | Media | Self-managing Plex media autopilot, curation & safe space reclaimer |
| **Playline** *(this app)* | Gaming | PlayStation playtime tracker, trophy face-offs & squad leaderboard |

## License

MIT — see `LICENSE`.
