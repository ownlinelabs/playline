#!/usr/bin/env python3
"""Playline friends tracker — squad leaderboards, activity feed, platinums, and trophy face-offs.

  friends.py snapshot   every 2h: each friend's profile, trophy summary, gamelist, trophy titles
                        -> <data>/friends/snaps/<local-date>.json (last run of the day wins)
                        + events.jsonl (diff vs previous run: played / started / trophies / plat /
                        level / passed-you)
                        + plats.json (when each friend earned each platinum)
  friends.py live       every 10 min: online presence -> <data>/friends/live.json

server.py reads these via friends_payload(); none of it goes to the public mirror except
anonymous per-game friend counts and anonymized trophy face-offs. Reuses playline.py's token.
"""
import json, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server as dash

pp, get, norm, API = dash.pp, dash.get, dash.norm, dash.API

FD = pp.DIR / "friends"
SNAPS = FD / "snaps"
PREV = FD / "prev.json"
EVENTS = FD / "events.jsonl"
LIVE = FD / "live.json"
TZ = ZoneInfo(pp.TZ_NAME)
WEEK = 7


def today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def pages(at, url, key, step):
    out, off = [], 0
    while True:
        d = get(at, f"{url}{'&' if '?' in url else '?'}limit={step}&offset={off}")
        out += d.get(key, [])
        off = d.get("nextOffset")
        if not off:
            return out


def friend_ids(at):
    return get(at, f"{API}/userProfile/v1/internal/users/me/friends?limit=1000").get("friends", [])


def avatar(avs, want=("l", "xl", "m", "s")):
    m = {a["size"]: a["url"] for a in avs or []}
    return next((m[k] for k in want if m.get(k)), None)


def one(at, aid):
    pr = get(at, f"{API}/userProfile/v1/internal/users/{aid}/profiles")
    f = {"id": aid, "name": pr.get("onlineId"), "avatar": avatar(pr.get("avatars")), "plus": bool(pr.get("isPlus")),
         "games": {}, "titles": {}}
    try:
        s = get(at, f"{API}/trophy/v1/users/{aid}/trophySummary")
        e = s.get("earnedTrophies", {})
        f.update(level=s.get("trophyLevel"), counts=[e.get(k, 0) for k in ("platinum", "gold", "silver", "bronze")])
    except Exception:
        pass
    try:
        for t in pages(at, f"{API}/gamelist/v2/users/{aid}/titles?categories=ps4_game,ps5_native_game", "titles", 200):
            k = norm(t["name"].strip())
            g = f["games"].setdefault(k, {"n": t["name"].strip(), "h": 0, "last": "", "first": "", "img": None})
            g["h"] = max(g["h"], round(pp.hours(t.get("playDuration")), 2))
            g["last"] = max(g["last"], t.get("lastPlayedDateTime") or "")
            fp = t.get("firstPlayedDateTime") or ""
            if fp and (not g["first"] or fp < g["first"]):
                g["first"] = fp
            g["img"] = g["img"] or dash.pick_img(t, ["GAMEHUB_COVER_ART", "MASTER", "PORTRAIT_BANNER"])
    except Exception as e:
        f["games_err"] = str(e)[:100]
    try:
        for t in pages(at, f"{API}/trophy/v1/users/{aid}/trophyTitles", "trophyTitles", 800):
            k = norm(t["trophyTitleName"].strip())
            e = t.get("earnedTrophies", {})
            cur = f["titles"].get(k)
            row = {"n": t["trophyTitleName"].strip(), "p": t.get("progress", 0), "plat": e.get("platinum", 0),
                   "e": sum(e.values()), "upd": t.get("lastUpdatedDateTime", ""),
                   "tc": [e.get(x, 0) for x in ("platinum", "gold", "silver", "bronze")],
                   "lists": [[t["npCommunicationId"], t["npServiceName"], t.get("lastUpdatedDateTime", ""),
                              t.get("trophyTitlePlatform", "")]]}
            if e.get("platinum"):
                row["pl"] = [[t["npCommunicationId"], t["npServiceName"], t.get("lastUpdatedDateTime", ""),
                              t.get("trophyTitlePlatform", ""), t.get("trophyTitleIconUrl")]]
            if cur:   # PS4 + PS5 lists of one game: keep the best progress, sum earned
                row = {**row, "p": max(row["p"], cur["p"]), "plat": row["plat"] + cur["plat"], "e": row["e"] + cur["e"],
                       "upd": max(row["upd"], cur["upd"]), "tc": [a + b for a, b in zip(row["tc"], cur.get("tc", [0] * 4))],
                       "lists": cur.get("lists", []) + row["lists"]}
                if row.get("pl") or cur.get("pl"):
                    row["pl"] = cur.get("pl", []) + (row.get("pl") or [])
            f["titles"][k] = row
    except Exception as e:
        f["titles_err"] = str(e)[:100]
    return f


TRO = FD / "tro"     # per friend: earned trophies per list, only for shared games
DEFS = FD / "defs"   # trophy definitions for friend-only platform versions


def trophies(at, cur):
    """Per-trophy earned dates for the trophy face-off (#vs= in the dashboard).
    Only lists of games you also have trophies in (dash/lists.json, written by server.py build).
    Refetched only when Sony's lastUpdatedDateTime for that friend's list changes."""
    idx = dash.OUT / "lists.json"
    if not idx.exists():
        return
    mine = json.loads(idx.read_text())
    TRO.mkdir(exist_ok=True); DEFS.mkdir(exist_ok=True)
    n = 0
    for aid, f in cur.items():
        pf = TRO / f"{aid}.json"
        old = json.loads(pf.read_text()) if pf.exists() else {}
        new = {}
        for k, t in f["titles"].items():
            if k not in mine:
                continue
            for cid, svc, upd, plat in t.get("lists", []):
                c = old.get(cid)
                if not c or c.get("upd") != upd:
                    q = f"npCommunicationIds/{cid}/trophyGroups/all/trophies?npServiceName={svc}"
                    try:
                        xs = get(at, f"{API}/trophy/v1/users/{aid}/{q}")["trophies"]
                        if cid not in mine[k] and not (dash.CACHE / f"{cid}.json").exists() and not (DEFS / f"{cid}.json").exists():
                            rate = {x["trophyId"]: x.get("trophyEarnedRate") for x in xs}
                            (DEFS / f"{cid}.json").write_text(json.dumps({str(x["trophyId"]): [
                                x.get("trophyName"), x.get("trophyDetail"), x.get("trophyIconUrl"), x.get("trophyGroupId"),
                                x.get("trophyType"), rate.get(x["trophyId"])] for x in get(at, f"{API}/trophy/v1/{q}")["trophies"]}))
                    except Exception as e:
                        print(f"{datetime.now():%F %T} trophies {aid[-4:]} {cid}: {e}", file=sys.stderr)
                        if c:
                            new[cid] = c
                        continue
                    c = {"k": k, "upd": upd, "pf": plat,
                         "earned": [[x["trophyId"], x.get("earnedDateTime")] for x in xs if x.get("earned")]}
                    n += 1
                    time.sleep(0.25)
                new[cid] = c
        pf.write_text(json.dumps(new, separators=(",", ":")))
    print(f"{datetime.now():%F %T} trophies: {n} lists refetched")


PLATS = FD / "plats.json"   # {accountId: {npCommunicationId: {"k", "upd", "pf", "at"}}}


def plats(at, cur):
    """When each friend earned each platinum (friend-page Platinums panel). One request per
    platted list, refetched only when that list's lastUpdatedDateTime changes."""
    old = json.loads(PLATS.read_text()) if PLATS.exists() else {}
    out, n = {}, 0
    for aid, f in cur.items():
        mine, keep = old.get(aid, {}), {}
        for k, t in f["titles"].items():
            for cid, svc, upd, pf, _icon in t.get("pl", []):
                c = mine.get(cid)
                if not c or c.get("upd") != upd:
                    try:
                        xs = get(at, f"{API}/trophy/v1/users/{aid}/npCommunicationIds/{cid}/trophyGroups/all/trophies?npServiceName={svc}")["trophies"]
                    except Exception as e:
                        print(f"{datetime.now():%F %T} plats {aid[-4:]} {cid}: {e}", file=sys.stderr)
                        if c:
                            keep[cid] = c
                        continue
                    pt = [x for x in xs if x.get("trophyType") == "platinum"] or [x for x in xs if x.get("trophyId") == 0]
                    c = {"k": k, "upd": upd, "pf": pf,
                         "at": pt[0].get("earnedDateTime") if pt and pt[0].get("earned") else None}
                    n += 1
                    time.sleep(0.25)
                keep[cid] = c
        out[aid] = keep
    if out != old:
        PLATS.write_text(json.dumps(out, separators=(",", ":")))
    print(f"{datetime.now():%F %T} plats: {n} lists refetched")


def my_hours():
    """Your current per-game hours, keyed by norm(name)."""
    src = pp.LIVE if pp.LIVE.exists() else max(pp.SNAPS.glob("*.json"), default=None)
    if not src:
        return {}
    d = pp.load(src)
    g = d.get("games", d)
    return {norm(n): h for n, h in g.items() if isinstance(h, (int, float))}


def diff(prev, cur, my_prev, my_now, now):
    ev = []
    for aid, f in cur.items():
        p = prev.get(aid)
        if not p:
            continue
        who = {"f": aid}
        for k, g in f["games"].items():
            pg = p["games"].get(k)
            if not pg:
                if g["h"] > 0 or g["last"]:
                    ev.append({**who, "t": g["first"] or now, "k": "started", "g": g["n"]})
                continue
            if g["last"] and g["last"] != pg["last"]:
                gained = round(g["h"] - pg["h"], 1)
                ev.append({**who, "t": g["last"], "k": "played", "g": g["n"], "h": gained if gained > 0 else None})
            mp, mn = my_prev.get(k), my_now.get(k)
            if mn and mp is not None and pg["h"] <= mp and g["h"] > mn and mn >= 1:
                ev.append({**who, "t": now, "k": "passed", "g": g["n"], "h": round(g["h"], 1), "jh": round(mn, 1)})
            elif mn and mp is not None and pg["h"] >= mp and mn > g["h"] and g["h"] >= 1:
                ev.append({**who, "t": now, "k": "youpassed", "g": g["n"], "h": round(g["h"], 1), "jh": round(mn, 1)})
        for k, t in f["titles"].items():
            pt = p["titles"].get(k)
            if not pt:
                if t["e"]:
                    ev.append({**who, "t": t["upd"] or now, "k": "trophies", "g": t["n"], "n": t["e"]})
                continue
            if t["plat"] > pt["plat"]:
                ev.append({**who, "t": t["upd"] or now, "k": "plat", "g": t["n"]})
            if t["e"] > pt["e"]:
                ev.append({**who, "t": t["upd"] or now, "k": "trophies", "g": t["n"], "n": t["e"] - pt["e"]})
        if f.get("level") and p.get("level") and f["level"] > p["level"]:
            ev.append({**who, "t": now, "k": "level", "n": f["level"]})
    return ev


def seed(cur, now):
    """First run: recent activity straight from lastPlayed dates, so the feed isn't empty."""
    cut = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    ev = []
    for aid, f in cur.items():
        for g in f["games"].values():
            if g["last"] and g["last"] >= cut:
                ev.append({"f": aid, "t": g["last"], "k": "played", "g": g["n"], "seed": True})
    return ev


def snapshot():
    FD.mkdir(parents=True, exist_ok=True); SNAPS.mkdir(exist_ok=True)
    at = pp.access_token()
    cur = {}
    for aid in friend_ids(at):
        try:
            cur[aid] = one(at, aid)
        except Exception as e:
            print(f"{datetime.now():%F %T} friend {aid[-4:]}: {e}", file=sys.stderr)
    if not cur:
        return
    try:
        trophies(at, cur)
    except Exception as e:   # never let the face-off cache break the snapshot/feed
        print(f"{datetime.now():%F %T} trophies failed: {e}", file=sys.stderr)
    try:
        plats(at, cur)
    except Exception as e:   # same: the Platinums panel can never break the snapshot
        print(f"{datetime.now():%F %T} plats failed: {e}", file=sys.stderr)
    now = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%SZ")
    mn = my_hours()
    if PREV.exists():
        pv = json.loads(PREV.read_text())
        ev = diff(pv["friends"], cur, pv.get("me", {}), mn, now)
    else:
        ev = seed(cur, now)
    if ev:
        with EVENTS.open("a") as fh:
            for e in sorted(ev, key=lambda e: e["t"]):
                fh.write(json.dumps(e) + "\n")
    blob = json.dumps({"at": now, "friends": cur, "me": mn}, separators=(",", ":"))
    (SNAPS / f"{today()}.json").write_text(blob)
    PREV.write_text(blob)
    print(f"{datetime.now():%F %T} snapshot {len(cur)} friends, {len(ev)} events")


def live():
    FD.mkdir(parents=True, exist_ok=True)
    at = pp.access_token()
    ids = friend_ids(at)
    out = {}
    for i in range(0, len(ids), 50):
        d = get(at, f"{API}/userProfile/v1/internal/users/basicPresences?type=primary&accountIds={','.join(ids[i:i+50])}")
        for p in d.get("basicPresences", []):
            pi = p.get("primaryPlatformInfo") or {}
            gl = p.get("gameTitleInfoList") or []
            out[p["accountId"]] = {"on": pi.get("onlineStatus") == "online", "pf": pi.get("platform"),
                                   "game": gl[0].get("titleName") if gl else None,
                                   "last": pi.get("lastOnlineDate") or p.get("lastAvailableDate")}
    LIVE.write_text(json.dumps({"at": time.time(), "p": out}))


if __name__ == "__main__":
    {"snapshot": snapshot, "live": live}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: sys.exit(__doc__))()
