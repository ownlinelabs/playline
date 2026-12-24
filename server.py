#!/usr/bin/env python3
"""Playline dashboard — self-hosted PlayStation Wrapped, trophy hunter, and squad tracker.

  server.py build     pull profile, games, trophies from PSN -> <data>/dash/data.json
  server.py serve     LAN :8790 (dashboard, data.json, /img cache proxy, POST /refresh)
                      + optional public read-only mirror on 127.0.0.1:8791 (forced share mode:
                        strips PSN ID, online status, play timeline, and anonymizes friends)

Reuses the login and helpers in playline.py (same token, never re-auths separately).
Trophy lists are cached per title and only refetched when Sony's lastUpdatedDateTime changes.
"""
import hashlib, json, os, re, sys, threading, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
sys.path.insert(0, str(HERE))
import playline as pp

OUT = pp.DIR / "dash"
CACHE = OUT / "cache"      # per-title trophy json
IMG = OUT / "img"          # resized cover art / icons
DATA = OUT / "data.json"
PORT = int(os.environ.get("PLAYLINE_PORT", "8790"))
PUBLIC_PORT = int(os.environ.get("PLAYLINE_PUBLIC_PORT", "8791"))  # set 0 to disable public mirror
PLAT_MAX_LEFT = int(os.environ.get("PLAYLINE_PLAT_MAX_LEFT", "25"))
TIMELINE_GATE = int(os.environ.get("PLAYLINE_TIMELINE_GATE_DAYS", "7")) * 86400
API = "https://m.np.playstation.com/api"
IMG_HOSTS = ("image.api.playstation.com", "psnobj.prod.dl.playstation.net",
             "psn-rsc.prod.dl.playstation.net", "store.playstation.com",
             "static-resource.np.community.playstation.net")  # friend avatars


def get(at, url):
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {at}", "User-Agent": pp.UA})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(5 * (i + 1))
                continue
            raise
    raise RuntimeError(f"gave up on {url}")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower().replace("™", "").replace("®", ""))


def pick_img(t, kinds):
    imgs = {i.get("type"): i["url"] for i in (t.get("concept") or {}).get("media", {}).get("images", [])}
    for k in kinds:
        if imgs.get(k):
            return imgs[k]
    return t.get("imageUrl")


def daily_hours():
    """Per-day hours since tracking began, same math as playline.py publish()."""
    data = [(s.stem, pp.load(s)) for s in sorted(pp.SNAPS.glob("*.json"))]
    daily = []
    for (_, a), (stem, b) in zip(data, data[1:]):
        g = {n: round(h - a.get(n, 0), 1) for n, h in b.items() if h - a.get(n, 0) > 0.05}
        day = (datetime.strptime(stem, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        daily.append({"date": day, "games": g})
    lv = pp.load(pp.LIVE) if pp.LIVE.exists() else None
    if lv and data and lv["at"] > (pp.SNAPS / f"{data[-1][0]}.json").stat().st_mtime:
        a, stem = data[-1][1], data[-1][0]
        g = {n: round(h - a.get(n, 0), 1) for n, h in lv["games"].items() if h - a.get(n, 0) > 0.05}
        daily.append({"date": stem, "live": True, "games": g})
    pp.reattribute(daily, lv)
    return [{"date": d["date"], "hours": d["hours"], "games": d["games"], "live": bool(d.get("live"))} for d in daily]


def build():
    t0 = time.time()
    OUT.mkdir(parents=True, exist_ok=True); CACHE.mkdir(exist_ok=True)
    at = pp.access_token()
    summ = get(at, f"{API}/trophy/v1/users/me/trophySummary")
    prof = get(at, f"{API}/userProfile/v1/internal/users/{summ['accountId']}/profiles")
    pres = get(at, f"{API}/userProfile/v1/internal/users/me/basicPresences?type=primary")["basicPresence"]

    # games (PS4/PS5 only - that's all Sony's gamelist exposes)
    games, off = {}, 0
    while True:
        d = get(at, f"{API}/gamelist/v2/users/me/titles?categories=ps4_game,ps5_native_game&limit=200&offset={off}")
        for t in d.get("titles", []):
            name = t["name"].strip()
            g = games.setdefault(norm(name), {"n": name, "h": 0, "pc": 0, "first": "", "last": "",
                                               "plat": "PS5" if t.get("category") == "ps5_native_game" else "PS4"})
            g["h"] = max(g["h"], round(pp.hours(t.get("playDuration")), 2))
            g["pc"] += t.get("playCount") or 0
            f = t.get("firstPlayedDateTime") or ""
            if f and (not g["first"] or f < g["first"]):
                g["first"] = f
            g["last"] = max(g["last"], t.get("lastPlayedDateTime") or "")
            if t.get("category") == "ps5_native_game":
                g["plat"] = "PS5"
            g.setdefault("cover", pick_img(t, ["GAMEHUB_COVER_ART", "MASTER", "PORTRAIT_BANNER"]))
            g.setdefault("bg", pick_img(t, ["BACKGROUND_LAYER_ART", "GAMEHUB_COVER_ART", "FOUR_BY_THREE_BANNER"]))
        off = d.get("nextOffset")
        if not off:
            break

    # trophy titles
    tts, off = [], 0
    while True:
        d = get(at, f"{API}/trophy/v1/users/me/trophyTitles?limit=800&offset={off}")
        tts += d["trophyTitles"]
        off = d.get("nextOffset")
        if not off:
            break

    trophies, todo, plats, fetched, lists = [], [], [], 0, {}
    for tt in tts:
        name = tt["trophyTitleName"].strip()
        lists.setdefault(norm(name), []).append(tt["npCommunicationId"])   # for the trophy face-off
        g = games.get(norm(name))
        if not g:
            g = games[norm(name)] = {"n": name, "h": None, "pc": 0, "first": "", "last": tt["lastUpdatedDateTime"],
                                     "plat": tt["trophyTitlePlatform"].split(",")[0], "cover": None, "bg": None}
        g["icon"] = tt["trophyTitleIconUrl"]
        g["prog"] = max(g.get("prog", 0), tt["progress"])
        e, df = tt["earnedTrophies"], tt["definedTrophies"]
        g["earned"] = [a + e[k] for a, k in zip(g.get("earned", [0, 0, 0, 0]), ("platinum", "gold", "silver", "bronze"))]
        g["defined"] = [a + df[k] for a, k in zip(g.get("defined", [0, 0, 0, 0]), ("platinum", "gold", "silver", "bronze"))]
        cid, svc = tt["npCommunicationId"], tt["npServiceName"]
        cf = CACHE / f"{cid}.json"
        c = json.loads(cf.read_text()) if cf.exists() else {}
        # v2: "all" keeps unearned trophies + rarity too (for the easy-trophies view)
        if c.get("updated") != tt["lastUpdatedDateTime"] or c.get("v") != 2:
            q = f"trophyGroups/all/trophies?npServiceName={svc}"
            if not c.get("defs") or c.get("v") != 2:
                c["defs"] = {str(x["trophyId"]): [x.get("trophyName"), x.get("trophyDetail"), x.get("trophyIconUrl"), x.get("trophyGroupId")]
                             for x in get(at, f"{API}/trophy/v1/npCommunicationIds/{cid}/{q}")["trophies"]}
            c["all"] = [[x["trophyId"], x["trophyType"], x.get("trophyEarnedRate"), x.get("earnedDateTime"), bool(x.get("earned"))]
                        for x in get(at, f"{API}/trophy/v1/users/me/npCommunicationIds/{cid}/{q}")["trophies"]]
            c["earned"] = [a[:4] for a in c["all"] if a[4]]
            c["updated"], c["v"] = tt["lastUpdatedDateTime"], 2
            cf.write_text(json.dumps(c))
            fetched += 1
            time.sleep(0.25)
        for tid, typ, rate, when in c["earned"]:
            nm, det, ic = c["defs"].get(str(tid), [None, None, None])[:3]
            trophies.append({"g": g["n"], "t": typ[0], "n": nm, "d": det, "i": ic,
                             "r": float(rate) if rate else None, "at": when})
        # unearned trophies with high completion rates on PS4/PS5 (playable on PS5)
        if any(p in tt["trophyTitlePlatform"] for p in ("PS4", "PS5")):
            for tid, typ, rate, _, got in c.get("all", []):
                df = c["defs"].get(str(tid), [None, None, None, None])
                if not got and rate and float(rate) >= 10 and typ != "platinum" and df[3] in ("default", None):
                    nm, det, ic = df[:3]
                    todo.append({"g": g["n"], "t": typ[0], "n": nm, "d": det, "i": ic, "r": float(rate)})

        # platinum chase: per trophy LIST (PS4 and PS5 versions are separate plats), started, plat not earned
        al = c.get("all", [])
        pl = next((a for a in al if a[1] == "platinum"), None)
        if pl and not pl[4] and any(p in tt["trophyTitlePlatform"] for p in ("PS4", "PS5")):
            base = [a for a in al if a[1] != "platinum" and c["defs"].get(str(a[0]), [None] * 4)[3] in ("default", None)]
            left = [a for a in base if not a[4]]
            if len(left) < len(base) and len(left) <= PLAT_MAX_LEFT:
                pd = c["defs"].get(str(pl[0]), [None] * 4)
                rows = []
                for tid, typ, rate, _, _ in sorted(left, key=lambda a: -float(a[2] or 0)):
                    nm, det, ic = c["defs"].get(str(tid), [None, None, None])[:3]
                    rows.append({"g": name, "t": typ[0], "n": nm, "d": det, "i": ic, "r": float(rate) if rate else 0})
                plats.append({"g": g["n"], "tt": name, "pf": tt["trophyTitlePlatform"], "icon": tt["trophyTitleIconUrl"],
                              "done": len(base) - len(left), "total": len(base),
                              "r": float(pl[2]) if pl[2] else None, "pn": pd[0], "pd": pd[1], "pi": pd[2],
                              "hard": min(r["r"] for r in rows) if rows else 100, "left": rows})

    # PS4+PS5 versions are separate trophy lists: drop anything already earned on any version of the game
    got = {(t["g"], t["n"]) for t in trophies}
    todo = [t for t in todo if (t["g"], t["n"]) not in got]

    presence = None
    if pres.get("gameTitleInfoList"):
        presence = pres["gameTitleInfoList"][0].get("titleName")
    out = {
        "built": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "profile": {"id": prof["onlineId"], "about": prof.get("aboutMe"), "plus": prof.get("isPlus"),
                    "avatar": next((a["url"] for a in prof["avatars"] if a["size"] == "xl"), None),
                    "level": summ["trophyLevel"], "tier": summ["tier"], "progress": summ["progress"],
                    "points": summ["trophyPoint"],
                    "counts": [summ["earnedTrophies"][k] for k in ("platinum", "gold", "silver", "bronze")],
                    "playing": presence, "online": pres.get("primaryPlatformInfo", {}).get("onlineStatus")},
        "games": sorted(games.values(), key=lambda g: -(g["h"] or 0)),
        "trophies": sorted(trophies, key=lambda t: t["at"] or ""),
        "todo": sorted(todo, key=lambda t: -t["r"]),
        "plats": sorted(plats, key=lambda p: (len(p["left"]), -p["hard"])),
        "daily": daily_hours(),
    }
    (OUT / "lists.json").write_text(json.dumps(lists))   # norm(game) -> your trophy list ids
    tmp = DATA.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, separators=(",", ":")))
    tmp.replace(DATA)
    print(f"{datetime.now():%F %T} built: {len(games)} games, {len(trophies)} trophies, "
          f"{fetched} titles refetched, {time.time() - t0:.0f}s")


_lock = threading.Lock()
_state = {"running": False, "error": None}


def refresh_bg():
    if not _lock.acquire(blocking=False):
        return
    _state.update(running=True, error=None)
    try:
        build()
    except Exception as e:
        _state["error"] = str(e)[:300]
    finally:
        _state["running"] = False
        _lock.release()


def sessions():
    """Play sessions from playline.py's 10-min timeline log: [{g, s, e}] in unix seconds.
    Consecutive checks with the same title (and same Sony session start) join; the start is
    Sony's lastPlayedDateTime when it's within 20 min before the first sighting. Sessions
    under 10 min are dropped. Returns None until TIMELINE_GATE seconds of history exist."""
    recs = []
    for f in sorted(pp.TIMELINE.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            try:
                recs.append(json.loads(line))
            except ValueError:
                pass
    if not recs:
        return None
    recs.sort(key=lambda r: r["t"])
    if time.time() - recs[0]["t"] < TIMELINE_GATE and not (pp.TIMELINE / ".force").exists():
        return None
    out, cur = [], None
    for r in recs:
        p, st = r.get("playing"), r.get("start")
        if p and cur and cur["g"] == p and r["t"] - cur["e"] <= 1500 and (not st or not cur["st"] or st == cur["st"]):
            cur["e"] = r["t"]
            continue
        if cur:
            out.append(cur)
            cur = None
        if p:
            s0 = r["t"]
            if st:
                try:
                    ts = pp.iso_ts(st)
                    if 0 <= r["t"] - ts <= 1200:
                        s0 = ts
                except ValueError:
                    pass
            cur = {"g": p, "s": int(s0), "e": int(r["t"]), "st": st}
    if cur:
        out.append(cur)
    return [{"g": x["g"], "s": x["s"], "e": x["e"]} for x in out if x["e"] - x["s"] >= 600]


FD = pp.DIR / "friends"   # written by friends.py (snapshot every 2h, live every 10 min)


def friends_payload(games, daily):
    """Friends block for the LAN data.json. Weekly hours = latest snapshot minus the one from 7 days
    ago (or the oldest we have, flagged partial). Never sent to the public copy."""
    snaps = sorted((FD / "snaps").glob("*.json"))
    if not snaps:
        return None
    cur = json.loads(snaps[-1].read_text())
    want = (datetime.strptime(snaps[-1].stem, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d")
    older = [x for x in snaps if x.stem <= want]
    bfile = older[-1] if older else snaps[0]
    base = json.loads(bfile.read_text())["friends"] if bfile != snaps[-1] else None
    live = json.loads((FD / "live.json").read_text())["p"] if (FD / "live.json").exists() else {}
    mine = {norm(g["n"]) for g in games if g.get("h")}
    ids, out, by_game, into = list(cur["friends"]), [], {}, {}
    pf_ = FD / "plats.json"
    plat_dates = json.loads(pf_.read_text()) if pf_.exists() else {}
    cut60 = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S")
    for i, aid in enumerate(ids):
        f, lv = cur["friends"][aid], live.get(aid, {})
        gs = f["games"]
        wk = None
        if base is not None:
            b = base.get(aid, {}).get("games", {})
            wk = round(sum(max(0, g["h"] - b[k]["h"]) if k in b else g["h"] for k, g in gs.items()
                           if k in b or (g["first"] or "") >= bfile.stem), 1)
        recent = sorted((g for g in gs.values() if g["last"]), key=lambda g: g["last"], reverse=True)[:8]
        top = sorted(gs.values(), key=lambda g: g["h"], reverse=True)[:10]
        pd, pls = plat_dates.get(aid, {}), []
        for k, t in f["titles"].items():
            if not t.get("plat"):
                continue
            g, pl = gs.get(k, {}), t.get("pl", [])
            got = [c for c in pl if pd.get(c[0], {}).get("at")]
            pls.append({"n": t["n"], "h": g.get("h") or None,
                        "img": g.get("img") or next((c[4] for c in pl if c[4]), None),
                        "at": min((pd[c[0]]["at"] for c in got), default=None),
                        "pf": sorted({c[3] for c in (got or pl)})})
        pls.sort(key=lambda x: x["at"] or "", reverse=True)
        out.append({"id": aid, "name": f["name"], "avatar": f["avatar"], "plus": f["plus"], "level": f.get("level"),
                    "counts": f.get("counts"), "on": lv.get("on", False), "game": lv.get("game"), "pf": lv.get("pf"),
                    "lastOn": lv.get("last"), "wk": wk, "tot": round(sum(g["h"] for g in gs.values()), 1),
                    "ngames": len(gs), "recent": recent, "top": top, "plats": pls})
        for k in set(gs) | set(f["titles"]):
            g, t = gs.get(k, {}), f["titles"].get(k, {})
            if g.get("h") or t.get("e"):
                by_game.setdefault(k, []).append([i, g.get("h", 0), t.get("p"), g.get("last") or t.get("upd", ""), t.get("plat", 0)])
            if k not in mine and g.get("last", "") >= cut60 and g.get("h", 0) >= 1:
                x = into.setdefault(k, {"n": g["n"], "img": g["img"], "who": [], "last": ""})
                x["who"].append([i, g["h"]]); x["last"] = max(x["last"], g["last"])
    ev = []
    if (FD / "events.jsonl").exists():
        for line in (FD / "events.jsonl").read_text().splitlines()[-400:]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("f") in cur["friends"]:
                e["f"] = ids.index(e["f"]); ev.append(e)
    ev.sort(key=lambda e: e["t"], reverse=True)
    since = bfile.stem if base is not None else snaps[0].stem
    my_wk = round(sum(d["hours"] for d in daily if d["date"] > since), 1) if base is not None else None
    return {"list": out, "byGame": by_game, "feed": ev[:60], "since": since, "partial": not older,
            "myWk": my_wk, "into": sorted(into.values(), key=lambda x: -sum(h for _, h in x["who"]))[:12]}


def _defs(cid):
    f = CACHE / f"{cid}.json"
    if f.exists():
        return json.loads(f.read_text()).get("defs", {})
    f = FD / "defs" / f"{cid}.json"
    return json.loads(f.read_text()) if f.exists() else {}


def versus(name):
    """Trophy face-off for one game: every trophy on your lists for it, and who in
    the squad has each and when. PS4/PS5 versions merge by trophy name. Friend indexes match
    friends_payload() (latest snapshot order). Earned data comes from friends.py's tro/ cache."""
    k = norm(name)
    idx = OUT / "lists.json"
    mine = json.loads(idx.read_text()).get(k, []) if idx.exists() else []
    if not mine:
        return None
    rows, pos = [], {}

    def keys(cid, df):
        """tid -> merge key. Duplicate names in one list get #2, #3... so they only
        merge with the matching occurrence across PS4/PS5 versions."""
        seen, out = {}, {}
        for tid in sorted(df, key=lambda x: int(x) if str(x).isdigit() else 0):
            n = norm((df[tid] or [None])[0])
            if not n:
                out[str(tid)] = f"{cid}:{tid}"
                continue
            seen[n] = seen.get(n, 0) + 1
            out[str(tid)] = n if seen[n] == 1 else f"{n}#{seen[n]}"
        return out

    def slot(key, mk):
        if key not in pos:
            pos[key] = len(rows)
            rows.append(mk())
        return rows[pos[key]]

    for cid in mine:
        cf = CACHE / f"{cid}.json"
        if not cf.exists():
            continue
        c = json.loads(cf.read_text())
        df = c.get("defs", {})
        ks = keys(cid, df)
        for tid, typ, rate, when, got in c.get("all", []):
            nm, det, ic, grp = ((df.get(str(tid)) or []) + [None] * 4)[:4]
            r = slot(ks.get(str(tid), f"{cid}:{tid}"), lambda: {"n": nm, "d": det, "i": ic, "t": typ[0], "r": float(rate) if rate else None,
                                                  "dlc": grp not in ("default", None), "me": None, "who": {}})
            if got and when and (not r["me"] or when < r["me"]):
                r["me"] = when
    people = []
    snaps = sorted((FD / "snaps").glob("*.json"))
    cur = json.loads(snaps[-1].read_text())["friends"] if snaps else {}
    for i, aid in enumerate(cur):
        t = cur[aid]["titles"].get(k)
        if not t:
            continue
        tf = FD / "tro" / f"{aid}.json"
        tro = json.loads(tf.read_text()) if tf.exists() else {}
        synced = False
        for cid, _svc, _upd, _pf in t.get("lists", []):
            c = tro.get(cid)
            if not c:
                continue
            synced = True
            df = _defs(cid)
            ks = keys(cid, df)
            for tid, when in c["earned"]:
                d = ((df.get(str(tid)) or []) + [None] * 6)[:6]
                r = slot(ks.get(str(tid), f"{cid}:{tid}"), lambda: {"n": d[0], "d": d[1], "i": d[2], "t": (d[4] or "bronze")[0],
                                                       "r": float(d[5]) if d[5] else None, "dlc": d[3] not in ("default", None),
                                                       "me": None, "who": {}, "theirs": True})
                w = r["who"].get(i)
                if w is None or (when and (not w or when < w)):
                    r["who"][i] = when or ""
        people.append({"f": i, "p": t["p"], "plat": t["plat"], "e": t["e"], "tc": t.get("tc"), "synced": synced})
    return {"g": name, "rows": rows, "people": people}


def anon_vs(v):
    """Public / share-mode face-off: friends become Friend 1..N ranked per game (so numbers
    don't line up across games), with account IDs and friend earned dates stripped server-side.
    The first-in-squad crown is computed first, then friend timestamps are dropped."""
    if not v:
        return v
    cnt = {p["f"]: sum(1 for r in v["rows"] if p["f"] in r["who"]) for p in v["people"]}
    order = sorted(v["people"], key=lambda p: (-cnt[p["f"]], -(p["p"] or 0)))
    new = {p["f"]: j for j, p in enumerate(order)}
    for r in v["rows"]:
        c = ([("me", r["me"])] if r["me"] else []) + [(new[i], w) for i, w in r["who"].items() if w]
        r["fw"] = min(c, key=lambda x: x[1])[0] if len(c) > 1 else None
        r["who"] = {new[i]: "" for i in r["who"]}
    v["people"] = [{"f": new[p["f"]], "name": f"Friend {new[p['f']] + 1}", "p": p["p"], "plat": p["plat"], "e": p["e"],
                    "tc": p["tc"], "synced": p["synced"]} for p in order]
    v["anon"] = True
    return v


_vsi = {"key": None, "set": set()}


def vs_icons():
    """Trophy icon URLs the public /img may serve for the face-off (all trophies on your lists +
    friend-only versions). Keeps /img from being an open proxy."""
    idx, dd = OUT / "lists.json", FD / "defs"
    key = (idx.stat().st_mtime if idx.exists() else 0, len(list(dd.glob("*.json"))) if dd.exists() else 0)
    if key != _vsi["key"]:
        out = set()
        cids = {c for cs in json.loads(idx.read_text()).values() for c in cs} if idx.exists() else set()
        for cid in cids:
            out |= {d[2] for d in _defs(cid).values() if d and len(d) > 2 and d[2]}
        for f in dd.glob("*.json") if dd.exists() else ():
            out |= {d[2] for d in json.loads(f.read_text()).values() if d and len(d) > 2 and d[2]}
        _vsi.update(key=key, set=out)
    return _vsi["set"]


def vs_body(q, anon):
    try:
        v = versus(q.get("g", [""])[0])
        if anon:
            v = anon_vs(v)
    except Exception as e:
        print(f"vs failed: {e}", file=sys.stderr)
        v = None
    return json.dumps(v, separators=(",", ":")).encode()


_fresh = {"key": None, "body": None, "obj": None}
_fresh_lock = threading.Lock()


def fresh_data():
    """data.json with `daily` recomputed from local snapshots + live.json (no Sony calls), so
    "today so far" tracks the 10-min live cron instead of the nightly build. Cached on mtimes."""
    snaps = sorted(pp.SNAPS.glob("*.json"))
    key = (DATA.stat().st_mtime, pp.LIVE.stat().st_mtime if pp.LIVE.exists() else 0,
           snaps[-1].stat().st_mtime if snaps else 0, len(snaps),
           max((f.stat().st_mtime for f in FD.glob("*.json*")), default=0),
           max((f.stat().st_mtime for f in (FD / "snaps").glob("*.json")), default=0))
    with _fresh_lock:
        if key != _fresh["key"]:
            d = json.loads(DATA.read_text())
            try:
                d["daily"] = daily_hours()
                ss = sessions()
                if ss is not None:
                    d["sessions"] = ss
                lv = pp.load(pp.LIVE) if pp.LIVE.exists() else None
                if lv:
                    d["profile"]["playing"] = lv.get("playing")
            except Exception as e:
                print(f"fresh daily failed, serving built copy: {e}", file=sys.stderr)
            try:
                fr = friends_payload(d["games"], d.get("daily", []))
                if fr:
                    d["friends"] = fr
            except Exception as e:
                print(f"friends payload failed: {e}", file=sys.stderr)
            _fresh.update(key=key, obj=d, body=json.dumps(d, separators=(",", ":")).encode())
        return _fresh


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype, cache=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self.send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8", "no-cache")
        if u.path == "/data.json":
            if not DATA.exists():
                return self.send(503, b'{"error":"not built yet"}', "application/json")
            return self.send(200, fresh_data()["body"], "application/json", "no-cache")
        if u.path == "/vs" and type(self) is H:   # LAN: full names/dates unless share mode asks for anon
            q = urllib.parse.parse_qs(u.query)
            return self.send(200, vs_body(q, q.get("anon") == ["1"]), "application/json", "no-cache")
        if u.path == "/status":
            return self.send(200, json.dumps(_state).encode(), "application/json", "no-cache")
        if u.path.startswith("/fonts/"):
            f = (STATIC / "fonts" / Path(u.path).name)
            if f.is_file():
                return self.send(200, f.read_bytes(), "font/woff2", "max-age=31536000")
        if u.path == "/img":
            return self.img(urllib.parse.parse_qs(u.query))
        self.send(404, b"not found", "text/plain")

    def img(self, q):
        src, w = q.get("u", [""])[0], q.get("w", [""])[0]
        host = urllib.parse.urlparse(src).hostname or ""
        if host not in IMG_HOSTS or (w and not w.isdigit()):
            return self.send(400, b"bad image", "text/plain")
        src = src.replace("http://", "https://", 1)
        if w and host == "image.api.playstation.com":
            src += ("&" if "?" in src else "?") + f"w={w}"
        IMG.mkdir(parents=True, exist_ok=True)
        f = IMG / hashlib.sha1(src.encode()).hexdigest()
        if not f.exists():
            try:
                req = urllib.request.Request(src, headers={"User-Agent": pp.UA})
                body = urllib.request.urlopen(req, timeout=20).read()
            except Exception:
                return self.send(502, b"fetch failed", "text/plain")
            f.write_bytes(body)
        body = f.read_bytes()
        ctype = "image/png" if body[:4] == b"\x89PNG" else "image/jpeg"
        self.send(200, body, ctype, "max-age=2592000")

    def do_POST(self):
        if self.path == "/refresh":
            threading.Thread(target=refresh_bg, daemon=True).start()
            return self.send(202, b'{"ok":true}', "application/json")
        self.send(404, b"not found", "text/plain")


_pub = {"mtime": 0, "body": b"", "urls": set()}


def public_data():
    f = fresh_data()
    m = f["key"]
    if m != _pub["mtime"]:
        d = json.loads(f["body"])
        d["public"] = True
        d.pop("sessions", None)      # when-you're-home timeline stays LAN-only
        fr = d.pop("friends", None)  # friends' names/hours/presence stay LAN-only; public gets anonymous counts
        if fr:
            d["fcount"] = {k: len(v) for k, v in fr["byGame"].items()}
        d["profile"].update(id=None, about=None, playing=None, online=None)
        urls = {d["profile"]["avatar"]}
        for g in d["games"]:
            urls |= {g.get("cover"), g.get("bg"), g.get("icon")}
        for t in d["trophies"]:
            urls.add(t.get("i"))
        _pub.update(mtime=m, body=json.dumps(d, separators=(",", ":")).encode(), urls=urls - {None})
    return _pub


class PublicH(H):
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/data.json":
            if not DATA.exists():
                return self.send(503, b"{}", "application/json")
            return self.send(200, public_data()["body"], "application/json", "max-age=300")
        if u.path == "/vs":   # always anonymous here
            return self.send(200, vs_body(urllib.parse.parse_qs(u.query), True), "application/json", "max-age=300")
        if u.path == "/img":
            src = urllib.parse.parse_qs(u.query).get("u", [""])[0]
            if DATA.exists() and src not in public_data()["urls"] and src not in vs_icons():
                return self.send(403, b"no", "text/plain")
        if u.path in ("/", "/index.html", "/data.json", "/img") or u.path.startswith("/fonts/"):
            return super().do_GET()
        self.send(404, b"not found", "text/plain")

    def do_POST(self):
        self.send(403, b"read-only", "text/plain")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "build":
        build()
    elif cmd == "serve":
        if PUBLIC_PORT > 0:
            threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", PUBLIC_PORT), PublicH).serve_forever, daemon=True).start()
        print(f"Playline serving LAN on :{PORT}" + (f" and public read-only mirror on 127.0.0.1:{PUBLIC_PORT}" if PUBLIC_PORT > 0 else ""))
        ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
    else:
        sys.exit(__doc__)
