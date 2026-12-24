#!/usr/bin/env python3
"""Playline — self-hosted PlayStation playtime & trophy tracker.

Sony only exposes all-time hours per title, so Playline takes nightly snapshots
and diffs them to compute daily and weekly play totals.

  playline.py init <npsso> <expires_in>   store Sony npsso cookie & mint refresh token
  playline.py snapshot                    nightly snapshot of all-time hours
  playline.py live                        every 10 min: live session + timeline log
  playline.py report [--days N] [--email] print (and optionally email) a summary
  playline.py publish                     push summary to Home Assistant over MQTT (if configured)
"""
import json, os, re, shlex, subprocess, sys, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DIR = Path(os.environ.get("PLAYLINE_DATA_DIR") or os.environ.get("DATA_DIR") or (Path.home() / ".local/share/playline"))
TOKEN = DIR / "token.json"
LIVE = DIR / "live.json"          # today-so-far, never a snapshot
SESSION = DIR / "live-session.json"
TIMELINE = DIR / "timeline"       # one JSONL per local day: what was on at each 10-min live check
NPSSO = DIR / "npsso.json"        # ~60-day login cookie; refresh tokens only last 10 days
SNAPS = DIR / "snapshots"
LASTP = DIR / "lastplayed"        # lastPlayedDateTime per game, one file per snapshot
MQTT = DIR / "mqtt.json"          # optional Home Assistant MQTT credentials
TZ_NAME = os.environ.get("PLAYLINE_TZ") or os.environ.get("TZ") or "UTC"
EMAIL = os.environ.get("PLAYLINE_EMAIL", "")
MAIL_CMD = os.environ.get("PLAYLINE_MAIL_CMD", "msmtp")
MQTT_CMD = os.environ.get("PLAYLINE_MQTT_CMD", "mosquitto_pub")

AUTH = "https://ca.account.sony.com/api/authz/v3/oauth"
CLIENT_ID = "09515159-7237-4370-9b40-3806e67c0891"
BASIC = "MDk1MTUxNTktNzIzNy00MzcwLTliNDAtMzgwNmU2N2MwODkxOnVjUGprYTV0bnRCMktxc1A="
REDIRECT = "com.scee.psxandroid.scecompcall://redirect"
SCOPE = "psn:mobile.v2.core psn:clientapp"
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 PlayStationApp"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def token_request(fields):
    req = urllib.request.Request(
        f"{AUTH}/token", data=urllib.parse.urlencode(fields).encode(),
        headers={"Authorization": f"Basic {BASIC}", "User-Agent": UA,
                 "Content-Type": "application/x-www-form-urlencoded"})
    tok = json.load(urllib.request.urlopen(req, timeout=30))
    tok["refresh_expires_at"] = time.time() + tok.get("refresh_token_expires_in", 0)
    DIR.mkdir(parents=True, exist_ok=True)
    TOKEN.write_text(json.dumps(tok))
    TOKEN.chmod(0o600)
    return tok


def init(npsso, expires_in=None):
    if expires_in:
        DIR.mkdir(parents=True, exist_ok=True)
        NPSSO.write_text(json.dumps({"npsso": npsso, "expires_at": time.time() + expires_in}))
        NPSSO.chmod(0o600)
    q = urllib.parse.urlencode({"access_type": "offline", "client_id": CLIENT_ID,
                                "redirect_uri": REDIRECT, "response_type": "code",
                                "scope": SCOPE})
    req = urllib.request.Request(f"{AUTH}/authorize?{q}",
                                 headers={"Cookie": f"npsso={npsso}", "User-Agent": UA})
    try:
        urllib.request.build_opener(NoRedirect).open(req, timeout=30)
        sys.exit("no redirect from Sony - npsso probably invalid/expired")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
    code = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query).get("code")
    if not code:
        sys.exit(f"no auth code in redirect (npsso bad?): {loc[:200]}")
    tok = token_request({"code": code[0], "redirect_uri": REDIRECT,
                         "grant_type": "authorization_code", "token_format": "jwt"})
    days = (tok["refresh_expires_at"] - time.time()) / 86400
    print(f"ok - refresh token good for {days:.0f} days")


def access_token():
    tok = json.loads(TOKEN.read_text())
    if tok["refresh_expires_at"] - time.time() < 2 * 86400:
        init(json.loads(NPSSO.read_text())["npsso"])
        tok = json.loads(TOKEN.read_text())
    n = json.loads(NPSSO.read_text())
    if n["expires_at"] - time.time() < 7 * 86400:
        warn_expiry(n["expires_at"])
    tok = token_request({"refresh_token": tok["refresh_token"], "grant_type": "refresh_token",
                         "scope": SCOPE, "token_format": "jwt"})
    return tok["access_token"]


def warn_expiry(expires_at):
    flag = DIR / "expiry-warned"
    if flag.exists() and time.time() - flag.stat().st_mtime < 3 * 86400:
        return
    left = (expires_at - time.time()) / 86400
    body = (f"Your PSN login cookie expires in {left:.0f} days. Sign in at playstation.com, "
            "open https://ca.account.sony.com/api/v1/ssocookie and run: "
            "playline.py init <npsso> <expires_in>")
    if EMAIL:
        mail("Playline: PSN login expires soon", body)
    else:
        print(f"WARNING: {body}", file=sys.stderr)
    flag.touch()


def hours(iso):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", iso or "")
    if not m:
        return 0.0
    h, mi, s = (float(x or 0) for x in m.groups())
    return h + mi / 60 + s / 3600


def fetch_titles(at):
    games, last, offset = {}, {}, 0
    while True:
        url = ("https://m.np.playstation.com/api/gamelist/v2/users/me/titles"
               f"?categories=ps4_game,ps5_native_game&limit=200&offset={offset}")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {at}", "User-Agent": UA})
        d = json.load(urllib.request.urlopen(req, timeout=30))
        for t in d.get("titles", []):
            name = t["name"].strip()
            games[name] = max(games.get(name, 0), round(hours(t.get("playDuration")), 2))
            last[name] = max(last.get(name, ""), t.get("lastPlayedDateTime") or "")
        offset = d.get("nextOffset")
        if not offset:
            break
    return games, last


def iso_ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def live():
    """Sony only bumps playDuration when a session ends, so add the running session's
    elapsed time ourselves (presence says what's on; lastPlayedDateTime is when it started)."""
    at = access_token()
    games, last = fetch_titles(at)
    req = urllib.request.Request(
        "https://m.np.playstation.com/api/userProfile/v1/internal/users/me/basicPresences?type=primary",
        headers={"Authorization": f"Bearer {at}", "User-Agent": UA})
    titles = json.load(urllib.request.urlopen(req, timeout=30))["basicPresence"].get("gameTitleInfoList") or []
    playing = titles[0]["titleName"].strip() if titles else None
    raw = dict(games)  # Sony-credited only, before the in-progress session is added
    if playing and last.get(playing):
        sess = json.loads(SESSION.read_text()) if SESSION.exists() else {}
        if sess.get("title") != playing or sess.get("start") != last[playing]:
            sess = {"title": playing, "start": last[playing], "base": games.get(playing, 0)}
            SESSION.write_text(json.dumps(sess))
        elapsed = (time.time() - iso_ts(sess["start"])) / 3600
        # anything Sony has already credited since the session began is not double-counted
        extra = min(12, max(0, elapsed - (games.get(playing, 0) - sess["base"])))
        games[playing] = round(games.get(playing, 0) + extra, 2)
    else:
        SESSION.unlink(missing_ok=True)
    log_timeline(playing, last.get(playing) if playing else None, raw)
    LIVE.write_text(json.dumps({"at": time.time(), "playing": playing, "games": games, "last": last}))
    if MQTT.exists():
        publish()


def log_timeline(playing, start, raw):
    """Append this check to timeline/<local-date>.jsonl: presence + session start, and any game
    whose Sony-credited hours rose since the last check (catches play presence missed).
    Display-side, sessions under 10 min are filtered out. Never let logging break live()."""
    try:
        TIMELINE.mkdir(parents=True, exist_ok=True)
        prev_f = TIMELINE / "last-raw.json"
        prev = json.loads(prev_f.read_text()) if prev_f.exists() else {}
        gained = {n: round(h - prev[n], 2) for n, h in raw.items() if n in prev and h - prev[n] >= 0.01}
        now = time.time()
        rec = {"t": int(now), "playing": playing}
        if start:
            rec["start"] = start
        if gained:
            rec["gained"] = gained
        day = datetime.fromtimestamp(now, ZoneInfo(TZ_NAME)).strftime("%Y-%m-%d")
        with open(TIMELINE / f"{day}.jsonl", "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        prev_f.write_text(json.dumps(raw))
    except Exception as e:
        print(f"{datetime.now():%F %T} timeline log failed: {e}", file=sys.stderr)


def snapshot():
    games, last = fetch_titles(access_token())
    SNAPS.mkdir(parents=True, exist_ok=True)
    LASTP.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    (SNAPS / f"{day}.json").write_text(json.dumps(games, indent=1, sort_keys=True))
    (LASTP / f"{day}.json").write_text(json.dumps(last, indent=1, sort_keys=True))
    if MQTT.exists():
        publish()
    return games


def load(path):
    return json.loads(path.read_text())


def report(days=7, email=False):
    snaps = sorted(SNAPS.glob("*.json"))
    if not snaps:
        sys.exit("no snapshots yet")
    now = load(snaps[-1])
    total = sum(now.values())
    cutoff = (datetime.strptime(snaps[-1].stem, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    base = [s for s in snaps if s.stem <= cutoff]
    lines = []
    if base:
        old = load(base[-1])
        diff = {g: h - old.get(g, 0) for g, h in now.items() if h - old.get(g, 0) > 0.05}
        span = (datetime.strptime(snaps[-1].stem, "%Y-%m-%d") - datetime.strptime(base[-1].stem, "%Y-%m-%d")).days
        wk = sum(diff.values())
        lines.append(f"Last {span} days: {wk:.1f} h  ({wk / span:.1f} h/day) - {verdict(wk)}")
        for g, h in sorted(diff.items(), key=lambda x: -x[1]):
            lines.append(f"  {h:6.1f} h  {g}")
    else:
        lines.append(f"Not enough history for a {days}-day number yet (first snapshot {snaps[0].stem}).")
    lines.append("")
    lines.append(f"All time: {total:.0f} h across {len(now)} games")
    for g, h in sorted(grouped(now).items(), key=lambda x: -x[1])[:10]:
        lines.append(f"  {h:6.0f} h  {g}")
    text = "\n".join(lines)
    print(text)
    if email:
        mail("Playline weekly playtime", text)


def grouped(games):
    """All-time view: roll Call of Duty titles into one franchise total."""
    out = {}
    for n, h in games.items():
        k = "Call of Duty (all)" if n.lower().startswith("call of duty") else n
        out[k] = out.get(k, 0) + h
    return out


def verdict(wk):
    return ("full-time job" if wk >= 35 else "part-time job" if wk >= 15
            else "side hustle" if wk >= 5 else "casual")


def play_day(iso):
    """Tracker day a lastPlayedDateTime falls in (days run snapshot to snapshot, 10:00 UTC)."""
    return (datetime.fromisoformat(iso.replace("Z", "+00:00")) - timedelta(hours=10)).strftime("%Y-%m-%d")


def reattribute(daily, lv):
    """Sony sometimes credits a session hours or days late (console offline, slow sync), so a
    plain snapshot diff can dump old play onto today. Move any gain for a game not played that
    day back to the day it was last played; drop it if that day is older than our history."""
    idx = {d["date"]: d for d in daily}
    for d in daily:
        if d.get("live"):
            last = (lv or {}).get("last")
        else:
            f = LASTP / ((datetime.strptime(d["date"], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d") + ".json")
            last = load(f) if f.exists() else None
        if not last:
            continue
        for n in list(d["games"]):
            day = play_day(last[n]) if last.get(n) else None
            if day and day < d["date"]:
                h = d["games"].pop(n)
                if day in idx:
                    t = idx[day]["games"]
                    t[n] = round(t.get(n, 0) + h, 1)
    for d in daily:
        d["games"] = dict(sorted(d["games"].items(), key=lambda x: -x[1]))
        d["hours"] = round(sum(d["games"].values()), 1)


def publish():
    """Optional retained MQTT state + discovery for Home Assistant (sensor.psn_playtime_week)."""
    if not MQTT.exists():
        sys.exit(f"MQTT not configured ({MQTT} missing)")
    data = [(s.stem, load(s)) for s in sorted(SNAPS.glob("*.json"))]
    if not data:
        return
    daily = []
    for (_, a), (stem, b) in zip(data, data[1:]):
        g = {n: round(h - a.get(n, 0), 1) for n, h in b.items() if h - a.get(n, 0) > 0.05}
        day = (datetime.strptime(stem, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        daily.append({"date": day, "hours": round(sum(g.values()), 1),
                      "games": dict(sorted(g.items(), key=lambda x: -x[1]))})
    lv = load(LIVE) if LIVE.exists() else None
    playing = None
    if lv and data and lv["at"] > (SNAPS / f"{data[-1][0]}.json").stat().st_mtime:
        a, stem = data[-1][1], data[-1][0]
        g = {n: round(h - a.get(n, 0), 1) for n, h in lv["games"].items() if h - a.get(n, 0) > 0.05}
        daily.append({"date": stem, "hours": round(sum(g.values()), 1), "live": True,
                      "games": dict(sorted(g.items(), key=lambda x: -x[1]))})
        playing = lv["playing"]
    reattribute(daily, lv)
    yesterday = next((d["hours"] for d in reversed(daily) if not d.get("live")), 0)
    week = daily[-7:]
    wk_games = {}
    for d in week:
        for n, h in d["games"].items():
            wk_games[n] = round(wk_games.get(n, 0) + h, 1)
    wk = round(sum(d["hours"] for d in week), 1)
    now = data[-1][1]
    state = {
        "week_hours": wk, "week_days": len(week), "verdict": verdict(wk),
        "avg_per_day": round(wk / len(week), 1) if week else 0,
        "yesterday": yesterday,
        "today": daily[-1]["hours"] if daily and daily[-1].get("live") else 0,
        "playing": playing,
        "week_games": [{"name": n, "hours": h} for n, h in sorted(wk_games.items(), key=lambda x: -x[1])],
        "daily": daily[-14:],
        "all_time_hours": round(sum(now.values())), "game_count": len(now),
        "top": [{"name": n, "hours": round(h)} for n, h in sorted(grouped(now).items(), key=lambda x: -x[1])[:10]],
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    config = {"name": "PSN playtime week", "unique_id": "psn_playtime_week",
              "default_entity_id": "sensor.psn_playtime_week", "object_id": "psn_playtime_week",
              "state_topic": "psn/playtime/state",
              "value_template": "{{ value_json.week_hours }}",
              "json_attributes_topic": "psn/playtime/state",
              "unit_of_measurement": "h", "state_class": "measurement", "icon": "mdi:sony-playstation"}
    cred = json.loads(MQTT.read_text())
    base_cmd = shlex.split(MQTT_CMD)
    if cred.get("host"):
        base_cmd += ["-h", str(cred["host"])]
    if cred.get("port"):
        base_cmd += ["-p", str(cred["port"])]
    for topic, msg in (("homeassistant/sensor/psn_playtime_week/config", config),
                       ("psn/playtime/state", state)):
        subprocess.run(base_cmd + ["-r", "-u", cred["user"], "-P", cred["password"], "-t", topic, "-s"],
                       input=json.dumps(msg).encode(), check=True)


def mail(subject, body):
    if not EMAIL:
        print(f"[email skipped — set PLAYLINE_EMAIL] {subject}\n{body}", file=sys.stderr)
        return
    msg = f"To: {EMAIL}\nSubject: {subject}\nContent-Type: text/plain; charset=utf-8\n\n{body}\n"
    subprocess.run(shlex.split(MAIL_CMD) + [EMAIL], input=msg.encode(), check=True)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["init"] and len(a) == 3:
        init(a[1], int(a[2]))
    elif a[:1] == ["snapshot"]:
        snapshot()
    elif a[:1] == ["live"]:
        live()
    elif a[:1] == ["publish"]:
        publish()
    elif a[:1] == ["report"]:
        days = int(a[a.index("--days") + 1]) if "--days" in a else 7
        report(days, "--email" in a)
    else:
        sys.exit(__doc__)
