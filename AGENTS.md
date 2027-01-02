# AGENTS.md — Playline

Part of **Ownline Labs** — local-first apps you actually own.

## Overview
Self-hosted PlayStation playtime tracker, year-in-review (`#wrapped=YYYY`), trophy hunter, and squad leaderboard.

- **Backend:** `server.py` (default port `8790`, public port `8791`), `playline.py` (snapshot/diff tracker), `friends.py` (squad leaderboard)
- **Frontend:** `static/index.html` (with local fonts in `static/fonts/`)
- **Deployment:** `Dockerfile`, `docker-compose.yml`, `contrib/playline.service`, `contrib/crontab.example`, `.env.example`
- **Gallery:** `docs/index.html` (`https://ownlinelabs.github.io/playline/`)

## Core Rules
- **Zero third-party Python dependencies.** Stick strictly to the Python standard library.
- **Keep frontend self-contained.** Do not introduce a Node build step or external CDN fonts/scripts.
- **Never commit secrets or tokens.** Use `.env` (documented in `.env.example`) for PlayStation NPSSO tokens and configuration.
- **Preserve historical snapshots.** Changes to snapshot/diff logic must not corrupt existing playtime history or break late-credit reattribution.
- **Org links:** Point repo and GitHub Pages URLs to `ownlinelabs`.

## Verification
Run the smoke tests before committing:

```bash
python3 -m unittest discover -s tests -v
```
