#!/usr/bin/env python3
"""NHL '26 Predictor: simulates the rest of the season and the playoffs
from NHL scores, ESPN betting lines and MoneyPuck expected goals, with the
NHL's real tiebreakers (nhl-playoff-web's engine). Pages: playoff odds,
tonight's games that move the race, the projected bracket, power ratings.

Run: python server.py  (serves http://127.0.0.1:8943/)
Stdlib only."""

import json
import math
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import nhl_data as D
import nhl_sim as S
import viewcodec as VC

NE = D.NE
PORT = 8943
LIVE_POLL = 60             # tonight's scores
FULL_POLL = 30 * 60        # whole schedule
LINES_POLL = 10 * 60       # betting lines
SLOW_POLL = 30 * 60        # MoneyPuck (feeds the ratings) and Sagarin
SIMS = 10000
# The simulations run on GitHub (nhl-playoff-picture-data, every 5 minutes) and
# this app shows them. If GitHub hasn't checked in for REMOTE_STALE, this PC
# simulates on its own until it does.
REMOTE = True
REMOTE_STALE = 30 * 60
VC.REPO = "cdav23/nhl-playoff-picture-data"
PAGE_REFRESH = 60
RARE_UPSET = 0.05          # below this upset chance the "if the underdog wins" seasons are too few
MIN_SWING = 0.5
DIV_WEIGHT = 0.5           # a division title counts half as much as a playoff berth in importance

ROOT = Path(__file__).resolve().parent
KICKOFF_FILE = ROOT / "data" / "puckdrop.json"
IMPORTANCE_FILE = ROOT / "tools" / "importance_2025_26.json"
DIV_SHORT = {"A": "ATL", "M": "MET", "C": "CEN", "P": "PAC"}

# ---------- state ----------

class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.view = None
        self.updated = None
        self.checked = None
        self.error = None
        self.source = None

    def store(self, view=None, error=None, when=None, source=None):
        with self.lock:
            if view is not None:
                self.view = view
                if source is not None:
                    self.updated = when or datetime.now()
                    self.source = source
            self.checked = datetime.now()
            self.error = error

    def snapshot(self):
        with self.lock:
            return self.view, self.updated, self.error, self.checked


state = State()


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default

# ---------- the model run ----------

PREGAME_FILE = Path(__file__).resolve().parent / "data" / "pregame.json"


def _load_pregame():
    """The last run's pregame odds, so puck-drop snapshots survive a restart
    (and the GitHub build, a fresh process every run)."""
    try:
        p = json.loads(PREGAME_FILE.read_text(encoding="utf-8"))
        p["pending"] = set(p.get("pending") or [])
        return p
    except (OSError, ValueError):
        return {"make": None, "pending": set()}


def _save_pregame():
    try:
        PREGAME_FILE.parent.mkdir(parents=True, exist_ok=True)
        PREGAME_FILE.write_text(json.dumps(dict(_pregame, pending=sorted(_pregame["pending"]))), encoding="utf-8")
    except OSError:
        traceback.print_exc()


_pregame = _load_pregame()


def record_puck_drops(games, make):
    """Save the last pre-game odds for each game that has just started (a
    game already under way when the predictor starts gets none)."""
    kick = load_json(KICKOFF_FILE, {})
    changed = False
    for g in games:
        gid = str(g["id"])
        started = g["live"] or g["completed"]
        if started and gid not in kick and gid in _pregame["pending"]:
            kick[gid] = {"saved": datetime.now().strftime("%Y-%m-%dT%H:%M"),
                         "make": {t: round(p, 1) for t, p in _pregame["make"].items() if p >= 0.05}}
            if gid in _pregame.get("swing", {}):
                kick[gid]["swing"] = _pregame["swing"][gid]
            if gid in _pregame.get("div", {}):
                kick[gid]["div"] = _pregame["div"][gid]
            changed = True
    if changed:
        KICKOFF_FILE.parent.mkdir(parents=True, exist_ok=True)
        KICKOFF_FILE.write_text(json.dumps(kick), encoding="utf-8")
    _pregame["make"] = dict(make)
    _pregame["pending"] = {str(g["id"]) for g in games if not g["live"] and not g["completed"]}
    return kick


def back_to_backs(games):
    played = {(t, g["date"]) for g in games for t in (g["home"], g["away"])}
    yday = lambda d: (date.fromisoformat(d) - timedelta(days=1)).isoformat()
    return {g["id"]: ((g["home"], yday(g["date"])) in played, (g["away"], yday(g["date"])) in played) for g in games}


def _moves(sw, now, teams, a_key, b_key):
    out = []
    for t in teams:
        ih, ia = sw[a_key].get(t, 0.0), sw[b_key].get(t, 0.0)
        d = ih - ia
        if abs(d) >= MIN_SWING:
            ph, pa = ih / 100.0, ia / 100.0
            se = 100.0 * ((ph * (1 - ph) / sw["n_home"] + pa * (1 - pa) / sw["n_away"]) ** 0.5)
            out.append((t, d, now.get(t, 0.0), ih, ia, abs(d) >= 2.0 * max(se, 0.25)))
    return out


def game_swing(sim, gid, p, teams):
    """(playoff-odds lines for the card, leverage, too lopsided to measure).
    Leverage = playoff swings + DIV_WEIGHT x division-title swings (those
    beyond sampling noise), times how uncertain the game is."""
    sw = sim["swing"].get(gid)
    rare = min(p, 1.0 - p) < RARE_UPSET
    if rare or not sw or not sw["n_home"] or not sw["n_away"]:
        return [], 0.0, rare
    deltas = _moves(sw, sim["make"], teams, "if_home", "if_away")
    div_moves = _moves(sw, sim["div"], teams, "div_if_home", "div_if_away")
    swing = sum(abs(x[1]) for x in deltas if x[5]) + DIV_WEIGHT * sum(abs(x[1]) for x in div_moves if x[5])
    return sorted(deltas, key=lambda x: (not x[5], -abs(x[1]))), swing * 4.0 * p * (1.0 - p), False


# ---------- movement baselines ----------
# Odds before an earlier cut-off, from the same ratings with every game from
# the cut-off on treated as unplayed. Kept in data/baselines.json so a restart
# shows the same arrows; recomputed when the cut-off moves.
BASE_FILE = ROOT / "data" / "baselines.json"
BASE_VERSION = 4


def unplayed(g):
    x = dict(g)
    x.update(outcome=None, completed=False, live=False, state="pre", home_score=0, away_score=0)
    return x


def baseline_make(key, make_fn):
    """{team: playoff chance} for a baseline key, computed once per key."""
    store = load_json(BASE_FILE, {})
    kind = key.split("|")[0]
    hit = store.get(kind)
    if hit and hit.get("key") == key:
        return hit["make"]
    make = make_fn()
    store[kind] = {"key": key, "make": make}
    BASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    BASE_FILE.write_text(json.dumps(store), encoding="utf-8")
    return make


def move_cell(v, t, kind):
    """Change in the playoff chance (percentage points) since a baseline:
    colored arrow for the recent one, small gray for the season."""
    base = (v.get("base") or {}).get(kind)
    if not base:
        return ""
    d = v["sim"]["make"].get(t, 0.0) - base.get(t, 0.0)
    if abs(d) < 0.5:
        return '<span class="zero">&ndash;</span>'
    arrow, n = ("&#9650;", d) if d > 0 else ("&#9660;", -d)
    if kind == "season":
        return f'<span class="szn">{arrow}{n:.0f}</span>'
    return f'<span class="mv {"up" if d > 0 else "down"}">{arrow}{n:.0f}</span>'



def baselines(src, r, home, mu):
    """Before yesterday's games and before the season."""
    games, today = src["games"], src["today"]
    yday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()

    def make_before(day):
        gs = [unplayed(g) if (g["date"] or "") >= day else g for g in games]
        return S.Season(src["teams"], gs, r, home, mu, {}, {}, back_to_backs(gs)).run(SIMS)["make"]
    first = min((g["date"] for g in games if g["date"]), default=today)
    return {"day": baseline_make(f"day|{src['season']}|{yday}|v{BASE_VERSION}", lambda: make_before(yday)),
            "season": baseline_make(f"season|{src['season']}|v{BASE_VERSION}", lambda: make_before(first)),
            "yday": yday}


def build_view(src):
    teams, games, today = src["teams"], src["games"], src["today"]
    r, home = S.fit(games, teams, src["mp"], src["prior"])
    mu = S.league_mu(games)
    lines = {g["id"]: src["lines"][(g["home"], g["away"])] for g in games
             if g["date"] == today and not g["completed"] and not g["live"] and (g["home"], g["away"]) in src["lines"]}
    live = {gid: v for gid, v in src["live"].items()}
    season = S.Season(teams, games, r, home, mu, lines, live, back_to_backs(games))
    tonight = [g for g in games if g["date"] == today]
    sim = season.run(SIMS, watch=[g["id"] for g in tonight if not g["completed"]])
    kickoff = record_puck_drops(games, sim["make"])
    swings = []
    for g in tonight:
        if g["completed"]:
            continue
        p = season.p[g["id"]]
        deltas, leverage, rare = game_swing(sim, g["id"], p, teams)
        swings.append({"game": g, "p_home": p * 100.0, "rare": rare, "leverage": leverage, "deltas": deltas})
    # Each upcoming game's own swings, frozen at the start so a final can show
    # this game's effect alone.
    _pregame["swing"] = {str(s["game"]["id"]): [[t, round(ih, 1), round(ia, 1), bool(ok)] for t, _d, _n, ih, ia, ok in s["deltas"]]
                         for s in swings if s["deltas"] and not s["game"].get("live")}
    _pregame["div"] = {}
    for sg in swings:
        sw = sim["swing"].get(sg["game"]["id"])
        if sg["rare"] or sg["game"].get("live") or not sw or not sw["n_home"] or not sw["n_away"]:
            continue
        dm = _moves(sw, sim["div"], teams, "div_if_home", "div_if_away")
        if dm:
            _pregame["div"][str(sg["game"]["id"])] = [[t, round(n, 1), round(ih, 1), round(ia, 1), bool(ok)] for t, _d, n, ih, ia, ok in dm]
    _save_pregame()
    recs = NE.Records(teams, games)
    snap = NE.snapshot(recs, teams)
    labels = {}
    for conf in NE.CONFERENCES:
        for t, lab in snap["conf"][conf]["labels"].items():
            labels[t] = lab if lab.startswith("WC") else DIV_SHORT.get(lab[:-1], lab[:-1]) + lab[-1]
    return {
        "teams": teams, "games": games, "today": today, "sim": sim, "swings": swings, "kickoff": kickoff,
        "tonight": tonight, "ratings": r, "home": home, "mu": mu, "power": sorted(teams, key=lambda t: -r[t]),
        "pos": labels, "rec": recs, "mp": src["mp"], "sagarin": src["sagarin"], "sag_date": src["sag_date"],
        "live": src["live"], "lines": lines, "season": src["season"],
        "base": baselines(src, r, home, mu), "p": dict(season.p),
    }


def fingerprint(src):
    g = tuple((x["id"], x["home_score"], x["away_score"], x["state"]) for x in src["games"])
    return hash((g, json.dumps(src["live"], sort_keys=True, default=str), json.dumps(sorted(src["lines"].items()), default=str),
                 json.dumps(src["mp"], sort_keys=True), src["today"]))


def merge_live(games, board):
    """Tonight's scoreboard into the schedule: state, scores, and
    (period, clock, home lead) for games under way."""
    by_id = {g["id"]: g for g in games}
    live = {}
    for gid, info in board.items():
        g = by_id.get(gid)
        if g is None:
            continue
        p = info["game"]
        for k in ("state", "completed", "live", "home_score", "away_score", "last", "tv"):
            if p.get(k) is not None or k in ("last",):
                g[k] = p.get(k) if p.get(k) is not None else g.get(k)
        g["period"], g["clock"], g["intermission"] = info.get("period"), info.get("clock"), info.get("intermission")
        if g["live"]:
            live[gid] = (info.get("period") or 1, "00:00" if info.get("intermission") else (info.get("clock") or "20:00"),
                         (g["home_score"] or 0) - (g["away_score"] or 0))
    return live


class Remote:
    """The latest view GitHub published, and whether GitHub is keeping up."""
    def __init__(self):
        self.sha, self.view, self.alive_at, self.asked = None, None, None, 0.0

    def refresh(self):
        if time.time() - self.asked > 5 * 60:
            # the last run that finished cleanly, built or skipped (GitHub's API allows 60 calls an hour)
            self.asked = time.time()
            ran = VC.last_good_run()
            if ran:
                self.alive_at = ran
        sha = VC.heads().get("feed")
        if sha and sha != self.sha:
            status = json.loads(VC.at(sha, "status.json"))
            info = (status.get("views") or {}).get("nhl")
            if info and (self.view or (None, None))[1] != info["built"]:
                self.view = (VC.loads(VC.at(sha, "view_nhl.json.gz")), info["built"])
            if "nhl" in (status.get("picks") or []):
                take_picks(json.loads(VC.at(sha, "picks.json")))
            self.sha = sha

    def alive(self):
        if self.alive_at is None:
            return False
        return (datetime.now(timezone.utc) - self.alive_at).total_seconds() < REMOTE_STALE


remote = Remote()


def take_picks(theirs):
    """GitHub keeps the Track Record log; games only this PC logged (while
    covering for GitHub) are kept too."""
    mine = load_json(PICKS_FILE, {})
    merged = dict(theirs)
    for k, e in mine.items():
        if k not in merged:
            merged[k] = e
        elif "hs" in e and "hs" not in merged[k]:
            merged[k] = dict(merged[k], hs=e["hs"], **{"as": e["as"]})
    if merged != mine:
        PICKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        PICKS_FILE.write_text(json.dumps(merged), encoding="utf-8")


def with_scores(v, src):
    """GitHub's model with this PC's latest scores (checked every minute)."""
    games = src["games"]
    by_id = {g["id"]: g for g in games}
    swings = [dict(s, game=by_id.get(s["game"]["id"], s["game"])) for s in v["swings"]]
    return dict(v, games=games, live=src["live"], tonight=[g for g in games if g["date"] == src["today"]],
                swings=swings, rec=NE.Records(v["teams"], games))


def poll_loop():
    src = {}
    last = {"full": 0.0, "lines": 0.0, "slow": 0.0}
    last_key = None
    shown = None
    while True:
        if REMOTE:
            try:
                remote.refresh()
            except Exception as e:
                print("github check failed:", e, flush=True)
        try:
            now = time.time()
            today = NE.eastern_today()
            if "season" not in src:
                season, *_ = NE.fetch_season_info()
                src["season"] = season
                src["teams"] = NE.fetch_teams(today)
                prev = str(int(str(season)[:4]) - 1) + str(season)[:4]
                prev_games = [g for g in NE.fetch_schedule(src["teams"], prev) if g["completed"]]
                prev_r, _ = S.fit(prev_games, src["teams"], D.fetch_moneypuck(int(prev[:4])), {})
                src["prior"] = {t: S.CARRY * prev_r.get(t, 0.0) for t in src["teams"]}
            if now - last["full"] > FULL_POLL or "games" not in src or src.get("today") != today:
                src["teams"].update(NE.fetch_teams(today))
                src["games"] = NE.fetch_schedule(src["teams"], src["season"])
                last["full"] = now
            src["today"] = today
            src["live"] = merge_live(src["games"], NE.fetch_scoreboard(today))
            if now - last["lines"] > LINES_POLL or "lines" not in src:
                src["lines"] = D.fetch_lines(today, src["teams"])
                last["lines"] = now
            if now - last["slow"] > SLOW_POLL or "mp" not in src:
                src["mp"] = D.fetch_moneypuck(int(str(src["season"])[:4]))
                src["sagarin"], src["sag_home"], src["sag_date"] = D.fetch_sagarin(src["teams"])
                last["slow"] = now
            rv = remote.view if REMOTE and remote.alive() else None
            if rv is not None:
                # GitHub's simulations, with tonight's scores from here between its builds
                if shown != rv[1]:
                    shown = rv[1]
                    when = datetime.fromisoformat(rv[1]).astimezone().replace(tzinfo=None)
                    state.store(view=with_scores(rv[0], src), when=when, source="GitHub")
                else:
                    state.store(view=with_scores(rv[0], src))
                last_key = None          # GitHub goes quiet: simulate here at once
            else:
                shown = None
                key = fingerprint(src)
                if key != last_key:
                    view = build_view(src)
                    state.store(view=view, source="this PC (GitHub delayed)" if REMOTE else "this PC")
                    log_picks(pick_rows(view), PICKS_FILE)
                    last_key = key
                else:
                    state.store()
        except Exception as exc:
            traceback.print_exc()
            state.store(error=str(exc))
        time.sleep(LIVE_POLL)

# ---------- html helpers ----------

def esc(s):
    return escape(str(s))


def nick(v, t):
    return v["teams"][t]["nick"]


def logo(v, t, size=20):
    url = v["teams"][t].get("logo")
    return f'<img class="logo" src="{esc(url)}" width="{size}" height="{size}" alt="">' if url else '<span class="logo"></span>'


def pct(x, digits=0):
    if x is None:
        return "&ndash;"
    if 99.5 <= x < 100:
        return "&gt;99%"
    if 0 < x < 0.5:
        return "&lt;1%"
    # halves round up, as the GDN apps do (Python's format rounds them to even)
    q = 10 ** digits
    return f"{math.floor(round(x * q, 6) + 0.5) / q:.{digits}f}%"


def heat(x):
    if not x:
        return ""
    a = min(1.0, x / 100.0) * 0.85 + 0.08
    return f'style="background:rgba(22,163,74,{a:.2f});color:{"#fff" if x > 55 else "inherit"}"'


def rec(v, t):
    r = v["rec"].rec[t]
    return f'{r["w"]}-{r["l"]}-{r["otl"]}'


def pts(v, t):
    return v["rec"].rec[t]["pts"]


def full_rec(v, t):
    return f"{rec(v, t)}, {pts(v, t)} pts"


def pos_tag(v, t):
    p = v["pos"].get(t)
    if not p:
        return ""
    conf = "Eastern" if v["teams"][t]["conf"] == "E" else "Western"
    what = f"{conf} wild card {p[2]}" if p.startswith("WC") else f"{p[:3]} division, {p[3]}{'st' if p[3] == '1' else ('nd' if p[3] == '2' else 'rd')}"
    return f'<span class="prk" title="{esc(what)}, if the season ended today">{p}</span>'


def team_cell(v, t, logo_first=True):
    name = (f'<span class="tn"><span class="tline">{pos_tag(v, t)}{esc(nick(v, t))}</span>'
            f'<small class="trec">{full_rec(v, t)}</small></span>')
    return f"{logo(v, t)}{name}" if logo_first else f"{name}{logo(v, t)}"


def fmt_time(g):
    try:
        dt = datetime.fromisoformat((g.get("start") or "").replace("Z", "+00:00")).astimezone()
        return dt.strftime("%I:%M %p").lstrip("0")
    except Exception:
        return ""


def status_text(g):
    if g["live"]:
        per = g.get("period") or 1
        name = {1: "1st", 2: "2nd", 3: "3rd", 4: "OT", 5: "SO"}.get(per, f"{per}OT")
        clock = "INT" if g.get("intermission") else (g.get("clock") or "")
        return f"{clock} {name}".strip() if per < 5 else "Shootout"
    return fmt_time(g)


def line_text(v, g):
    p = v["lines"].get(g["id"])
    if p is None:
        return ""
    fav, q = (g["home"], p) if p >= 0.5 else (g["away"], 1 - p)
    return f'{v["teams"][fav]["abbr"]} {q * 100:.0f}%'


def hexcol(c):
    c = (c or "#555555").lstrip("#")
    return "#" + (c if len(c) == 6 else "555555")


def div_tag(v, g):
    h, a = v["teams"][g["home"]], v["teams"][g["away"]]
    return f'<span class="dtag">{DIV_SHORT.get(h["div"], h["div"])}</span>' if h["div"] == a["div"] else ""

# ---------- importance ----------

IMPORTANCE_TIERS = [(95, "Platinum", "t-plat"), (80, "Gold", "t-gold"), (50, "Silver", "t-silv"), (1, "Bronze", "t-brnz")]
IMPORTANCE_LEGEND = " ".join(f'<span class="imp {c}">{n} {lo}+</span>' for lo, n, c in IMPORTANCE_TIERS)
# NHL importance = the share of 2025-26's games this one out-ranks (1-100),
# from tools/importance_2025_26.py replaying 2025-26 with this same formula.
IMPORTANCE_CUTS = load_json(IMPORTANCE_FILE, {}).get("cuts")


def importance(leverage):
    if IMPORTANCE_CUTS:
        return 1 + sum(1 for c in IMPORTANCE_CUTS if leverage > c)
    return max(1, min(100, round(100 * (1 - math.exp(-leverage / 40.0)))))   # until the replay has run


def importance_badge(leverage, rank):
    score = importance(leverage)
    name, cls = next((n, c) for lo, n, c in IMPORTANCE_TIERS if score >= lo)
    return f'<span class="imp {cls}" title="{name} &middot; importance {score}/100 &middot; #{rank} tonight">{score}</span>'

# ---------- pages ----------

def pos_strip(v, t):
    sd = v["sim"]["pos"].get(t, {})
    cells = []
    for k, lab in (("1", "Div 1st"), ("2", "Div 2nd"), ("3", "Div 3rd"), ("WC1", "WC1"), ("WC2", "WC2")):
        p = sd.get(k, 0.0)
        a = 0.0 if p < 0.5 else min(1.0, p / 60.0) * 0.9 + 0.1
        cells.append(f'<span class="sc" style="background:rgba(22,163,74,{a:.2f})" title="{lab}: {pct(p, 1)}">{(k if len(k) == 1 else "W" + k[2]) if p >= 0.5 else ""}</span>')
    return '<span class="strip">' + "".join(cells) + "</span>"


def render_odds(v):
    sim = v["sim"]
    out = []
    for conf, name in (("E", "Eastern"), ("W", "Western")):
        rows = []
        order = sorted((t for t in v["teams"] if v["teams"][t]["conf"] == conf), key=lambda t: (-sim["make"][t], -sim["avg_pts"][t]))
        for t in order:
            rows.append(f"""<tr class="{'in-field' if t in v['pos'] else ''}">
  <td class="team">{logo(v, t)}{pos_tag(v, t)}<span class="nm">{esc(nick(v, t))}</span><span class="cf">{DIV_SHORT.get(v['teams'][t]['div'], '')}</span></td>
  <td>{rec(v, t)}</td><td class="num">{pts(v, t)}</td><td class="num">{sim['avg_pts'][t]:.0f}</td>
  <td class="num" {heat(sim['make'][t])}>{pct(sim['make'][t])}</td><td class="chg">{move_cell(v, t, "day")}</td><td class="chg">{move_cell(v, t, "season")}</td>
  <td class="num" {heat(sim['div'][t])}>{pct(sim['div'][t])}</td>
  <td class="num" {heat(sim['pres'][t])}>{pct(sim['pres'][t])}</td>
  <td>{pos_strip(v, t)}</td>
  <td class="num" {heat(sim['conf'][t])}>{pct(sim['conf'][t])}</td>
  <td class="num" {heat(sim['cup'][t])}>{pct(sim['cup'][t])}</td>
</tr>""")
        out.append(f"""<h3 class="conf-h">{name} Conference</h3>
<table class="odds"><thead><tr><th class="l">Team</th><th>Rec</th><th>Pts</th><th>Proj Pts</th><th>Playoffs</th><th title="Change in the playoff chance since the start of yesterday (percentage points)">Day</th><th title="Change since before the season (percentage points)">Szn</th><th>Division</th><th>Presidents'</th><th>Div 1/2/3, WC1/2</th><th>Conf Title</th><th>Cup</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>""")
    return f"""<div class="title-row"><h2>Playoff odds</h2></div>
<p class="note">Day = change in the playoff chance since the start of yesterday (before yesterday&rsquo;s games); Szn = since before the season (same ratings, later games treated as unplayed). From {sim['n']:,} simulations of the rest of the season and the playoffs, with the NHL's real tiebreakers. Shaded rows hold a playoff spot today (ATL/MET/CEN/PAC 1&ndash;3 = top three in the division, WC = wild cards). The strip shows the chance of each playoff spot: division 1st, 2nd, 3rd, then wild card 1 and 2 (darker = likelier; hover for the chance). Presidents' = best record in the league.</p>
<div class="two">{''.join(out)}</div>"""


def render_tonight(v, sort="importance"):
    by_time = sort == "time"
    cards, lopsided = [], []
    ranked = sorted((s for s in v["swings"] if not (s["rare"] and not s["game"]["live"])), key=lambda s: -s["leverage"])
    rank = {id(s): i + 1 for i, s in enumerate(ranked)}
    pct_ = lambda x: pct(x)
    order_key = (lambda s: (s["game"].get("start") or "", -s["leverage"])) if by_time else \
        (lambda s: (not s["game"]["live"], -s["leverage"], s["game"].get("start") or ""))
    for s in sorted(v["swings"], key=order_key):
        g = s["game"]
        live = g["live"]
        if s["rare"] and not live and not by_time:
            lopsided.append(s)
            continue
        h, a = g["home"], g["away"]
        ph = s["p_home"]
        status = f'<span class="live"><span class="blip"></span>{esc(status_text(g))}</span>' if live else esc(status_text(g))
        kick = (v["kickoff"].get(str(g["id"])) or {}).get("make") if live else None
        nowcls = lambda t, m: "" if kick is None else ("up" if m - kick.get(t, 0.0) >= 0.5 else ("down" if m - kick.get(t, 0.0) <= -0.5 else ""))
        nowcell = lambda t, m: (f'<span class="now">{pct_(m)} now</span>' if kick is None else
                                f'<span class="now"><span class="kick">{pct_(kick.get(t, 0.0))} &rarr;</span> <span class="{nowcls(t, m)}">{pct_(m)}</span></span>')
        ab = lambda t: v["teams"][t]["abbr"]
        deltas = "".join(
            f'<div class="delta{"" if sure else " noise"}{" kicked" if kick is not None else ""}">{logo(v, t, 16)}'
            f'<span class="nm">{pos_tag(v, t)}{esc(nick(v, t))}</span>{nowcell(t, m)}'
            f'<span class="out {"up" if ia > ih else "down"}">{ab(a)} win &rarr; {pct_(ia)}</span>'
            f'<span class="out {"up" if ih >= ia else "down"}">{ab(h)} win &rarr; {pct_(ih)}</span></div>'
            for t, d, m, ih, ia, sure in s["deltas"][:6])
        if s["rare"]:
            deltas = '<div class="quiet">Too lopsided for the upset to be measured reliably.</div>'
        elif kick is not None and deltas:
            deltas = '<div class="khead">playoff chance: puck drop &rarr; now</div>' + deltas
        score = f'{g["away_score"]}&ndash;{g["home_score"]}' if live else ""
        cards.append(f"""<div class="gcard{' live-card' if live else ''}" data-teams="{search_keys(v, h, a)}">
  <div class="gtop">{importance_badge(s["leverage"], rank[id(s)])}{status}{div_tag(v, g)}<span class="tv">{esc(g.get('tv') or '')}</span><span class="spread">{esc(line_text(v, g))}</span></div>
  <div class="gteams"><span>{team_cell(v, a)}</span><span class="score">{score}</span><span class="home">{team_cell(v, h, False)}</span></div>
  <div class="wpbar"><div style="flex:{100 - ph:.1f};background:{hexcol(v['teams'][a]['color'])}"></div><div style="flex:{ph:.1f};background:{hexcol(v['teams'][h]['color'])}"></div></div>
  <div class="wplab"><span>{100 - ph:.0f}%</span><span>win chance (incl. OT/shootout)</span><span>{ph:.0f}%</span></div>
  <div class="deltas">{deltas or '<div class="quiet">No team&rsquo;s playoff odds move even half a point either way.</div>'}</div>
</div>""")
    order_note = ("Games in puck-drop order; live games are outlined in green." if by_time else
                  "Games in order of importance; once games start, the live ones move to the top (still by importance) and are outlined in green.")
    return f"""<div class="title-row"><h2>Tonight: games that move the playoff picture</h2>{search_box("/tonight", sort)}</div>
<div id="tsearch-none" class="note tsnone" hidden></div>
<p class="note">{order_note} The badge is each game's importance, 1&ndash;100: how far the result moves teams' playoff chances (division-title swings at half weight), weighted by how uncertain the game is. The score is the share of 2025&ndash;26's games this one out-ranks, so 90 = more important than 90% of last season's games. {IMPORTANCE_LEGEND} Each line shows a team's playoff chance now and with each result, overtime and shootout wins included (green = the result that team should root for). Faded lines could be random noise in the simulations. Tags are today's playoff spots. The line is the betting favorite's win chance.</p>
<div class="ggrid">{''.join(cards) or '<p class="note">No games left tonight.</p>'}</div>{render_finals(v)}{render_lopsided(v, lopsided)}
{SEARCH_SCRIPT % ("nhlTonightSearch", "tonight")}"""


def search_keys(v, *ids):
    """Lower-case names a team search matches (nickname, full name, abbreviation)."""
    out = []
    for t in ids:
        i = v["teams"].get(t) or {}
        out += [i.get("nick", ""), i.get("name", ""), i.get("abbr", "")]
    return esc(" | ".join(s.lower() for s in out if s))


SORT_LABELS = (("importance", "Importance"), ("time", "Start Time"))


def search_box(path, sort):
    """Team search plus the Importance / Start Time switch for a games page."""
    toggle = '<div class="seg">' + "".join(
        f'<a href="{path}?sort={k}" class="{"on" if sort == k else ""}">{lab}</a>' for k, lab in SORT_LABELS) + "</div>"
    return ('<div class="tsearch"><input id="tsearch" type="search" placeholder="Find a team&rsquo;s game&hellip;" autocomplete="off">'
            '<span id="tsearch-msg" class="tsmsg"></span></div>' + toggle)


SEARCH_SCRIPT = """<script>
(function() {
  var box = document.getElementById('tsearch'), msg = document.getElementById('tsearch-msg'),
      none = document.getElementById('tsearch-none'), KEY = '%s';
  function esc(s) { return s.replace(/&/g, '&amp;').replace(/</g, '&lt;'); }
  function run() {
    var q = box.value.trim().toLowerCase(), shown = 0;
    try { sessionStorage.setItem(KEY, box.value); } catch (e) {}
    document.querySelectorAll('[data-teams]').forEach(function(el) {
      var hit = !q || el.getAttribute('data-teams').indexOf(q) >= 0;
      el.style.display = hit ? '' : 'none';
      el.classList.toggle('found', !!q && hit);
      if (hit) shown++;
    });
    msg.textContent = q ? (shown ? shown + (shown === 1 ? ' game' : ' games') : '') : '';
    none.hidden = !(q && !shown);
    if (q && !shown) none.innerHTML = 'No game for &ldquo;' + esc(box.value) + '&rdquo; %s.';
  }
  try { box.value = sessionStorage.getItem(KEY) || ''; } catch (e) {}
  box.addEventListener('input', run); run();
})();
</script>"""


def render_finals(v):
    make = v["sim"]["make"]
    cards = []
    for g in sorted((g for g in v["tonight"] if g["completed"]), key=lambda g: g.get("start") or "", reverse=True):
        kick = (v["kickoff"].get(str(g["id"])) or {}).get("make")
        a, h = g["away"], g["home"]
        snap = v["kickoff"].get(str(g["id"])) or {}
        if kick is not None:
            if snap.get("swing") and g["home_score"] != g["away_score"]:
                home_won = g["home_score"] > g["away_score"]
                moved = [(t, kick.get(t, 0.0), ih if home_won else ia, make.get(t, 0.0), ok) for t, ih, ia, ok in snap["swing"]]
            else:
                moved = [(t, kick.get(t, 0.0), make.get(t, 0.0), make.get(t, 0.0), True) for t in (h, a)]
            moved.sort(key=lambda x: (not x[4], -abs(x[2] - x[1])))
            rows = "".join(
                f'<div class="fmove{"" if ok else " noise"}">{logo(v, t, 16)}<span class="nm">{pos_tag(v, t)}{esc(nick(v, t))}</span>'
                f'<span class="kick">{pct(k)}</span><span class="arr">&rarr;</span><span class="now">{pct(r)}</span>'
                f'<span class="{"up" if r > k else "down"}">{"+" if r > k else "&minus;"}{abs(r - k):.0f}</span>'
                + (f'<span class="kick" title="playoff chance now, after every result since">now {pct(n)}</span>' if snap.get("swing") and abs(n - r) >= 1 else "")
                + '</div>'
                for t, k, r, n, ok in [m for m in moved if abs(m[2] - m[1]) >= 1.0][:6]) or '<div class="quiet">This result didn&rsquo;t move anyone&rsquo;s playoff odds a point.</div>'
        else:
            rows = (f'<div class="quiet">Playoff chance now: {esc(nick(v, a))} {pct(make[a])}, {esc(nick(v, h))} {pct(make[h])} '
                    f'(no puck-drop numbers &ndash; the predictor wasn&rsquo;t running before this game).</div>')
        if snap.get("div") and kick is not None and g["home_score"] != g["away_score"]:
            home_won, xnow = g["home_score"] > g["away_score"], v["sim"].get("div", {})
            xm = sorted(((t, k, ih if home_won else ia, xnow.get(t, 0.0), ok) for t, k, ih, ia, ok in snap["div"]),
                        key=lambda x: (not x[4], -abs(x[2] - x[1])))
            xrows = "".join(
                f'<div class="fmove{"" if ok else " noise"}">{logo(v, t, 16)}<span class="nm">{pos_tag(v, t)}{esc(nick(v, t))}</span>'
                f'<span class="kick">{pct(k)}</span><span class="arr">&rarr;</span><span class="now">{pct(r)}</span>'
                f'<span class="{"up" if r > k else "down"}">{"+" if r > k else "&minus;"}{abs(r - k):.0f}</span>'
                + (f'<span class="kick" title="chance now, after every result since">now {pct(n)}</span>' if abs(n - r) >= 1 else "")
                + '</div>'
                for t, k, r, n, ok in [m for m in xm if abs(m[2] - m[1]) >= 1.0][:6])
            if xrows:
                rows += '<div class="khead">division title chance</div>' + xrows
        last = g.get("last") or "REG"
        cards.append(f"""<div class="gcard">
  <div class="gtop"><span>Final{'' if last == 'REG' else '/' + last}</span>{div_tag(v, g)}<span class="tv">{esc(g.get('tv') or '')}</span></div>
  <div class="gteams"><span>{team_cell(v, a)}</span><span class="score">{g["away_score"]}&ndash;{g["home_score"]}</span><span class="home">{team_cell(v, h, False)}</span></div>
  <div class="deltas">{rows}</div>
</div>""")
    if not cards:
        return ""
    return f"""<h3 class="lop-h">Final: what each result did</h3>
<p class="note">Each team&rsquo;s playoff chance at puck drop &rarr; with this result, from the simulations run just before the game: this game&rsquo;s own effect only; up to six teams it moved 1 point or more. &ldquo;now&rdquo; (when different) also counts every other result since. Division lines: the same for each team&rsquo;s chance of winning its division. Faded = small enough to be simulation noise. Games whose pregame numbers weren&rsquo;t saved (and ties) show just the two teams&rsquo; change since puck drop.</p>
<div class="ggrid">{''.join(cards)}</div>"""


def render_lopsided(v, games):
    if not games:
        return ""
    rows = []
    for s in sorted(games, key=lambda s: s["game"].get("start") or ""):
        g = s["game"]
        h, a = g["home"], g["away"]
        ph = s["p_home"]
        rows.append(f"""<tr><td class="l">{esc(fmt_time(g))}</td><td class="l">{esc(g.get('tv') or '')}</td>
<td class="team">{logo(v, a, 16)}{pos_tag(v, a)}{esc(nick(v, a))} <span class="trec">{full_rec(v, a)}</span></td><td class="num">{100 - ph:.0f}%</td>
<td class="c">at</td><td class="team">{logo(v, h, 16)}{pos_tag(v, h)}{esc(nick(v, h))} <span class="trec">{full_rec(v, h)}</span></td><td class="num">{ph:.0f}%</td></tr>""")
    return f"""<h3 class="lop-h">Lopsided games</h3>
<p class="note">The underdog wins too rarely in the simulations to measure what an upset would do to the race.</p>
<table class="lop"><thead><tr><th class="l">Puck drop</th><th class="l">TV</th><th class="l">Visitor</th><th>Win</th><th></th><th class="l">Home</th><th>Win</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>"""


def projected_spots(v, conf):
    """Likeliest playoff picture: each division's top three by projected
    points, then the next two in the conference as wild cards."""
    sim = v["sim"]
    ct = [t for t in v["teams"] if v["teams"][t]["conf"] == conf]
    tops = {}
    for d in sorted({v["teams"][t]["div"] for t in ct}):
        tops[d] = sorted((t for t in ct if v["teams"][t]["div"] == d), key=lambda t: -sim["avg_pts"][t])[:3]
    rest = sorted((t for t in ct if all(t not in x for x in tops.values())), key=lambda t: -sim["avg_pts"][t])[:2]
    return tops, rest


def bbox(v, label, t, note):
    c = hexcol(v["teams"][t]["color"])
    txt = "#000" if (int(c[1:3], 16) * 299 + int(c[3:5], 16) * 587 + int(c[5:7], 16) * 114) / 1000 > 150 else "#fff"
    return (f'<div class="bbox" style="background:{c};color:{txt}"><span class="seed">{label}</span>{logo(v, t, 20)}'
            f'<span class="bn">{esc(nick(v, t))}</span><span class="bp">{note}</span></div>')


def render_bracket(v):
    sim = v["sim"]
    cols = []
    for conf, name in (("E", "Eastern"), ("W", "Western")):
        tops, wc = projected_spots(v, conf)
        divs = sorted(tops, key=lambda d: -sim["avg_pts"][tops[d][0]])   # the better division winner meets WC2
        sp = lambda t, k: sim["pos"].get(t, {}).get(k, 0.0)
        series = []
        for d, w in zip(divs, (wc[1], wc[0])):
            short = DIV_SHORT.get(d, d)
            a, b, c = tops[d]
            series.append(f"""<div class="bgame"><div class="lbl">{short} 1 vs wild card</div>{bbox(v, short + '1', a, pct(sp(a, '1')))}{bbox(v, 'WC', w, pct(sp(w, 'WC1') + sp(w, 'WC2')) + ' WC')}</div>
<div class="bgame"><div class="lbl">{short} 2 vs {short} 3</div>{bbox(v, short + '2', b, pct(sp(b, '2')))}{bbox(v, short + '3', c, pct(sp(c, '3')))}</div>""")
        champs = sorted((t for t in v["teams"] if v["teams"][t]["conf"] == conf), key=lambda t: -sim["conf"][t])[:6]
        chips = "".join(f'<span class="chip">{logo(v, t, 16)}{esc(nick(v, t))} {pct(sim["conf"][t])} <span class="cf">Cup {pct(sim["cup"][t])}</span></span>' for t in champs)
        cols.append(f"""<div class="bconf"><h3>{name}</h3>{''.join(series)}
<h3 class="sub-h">Conference title (and Stanley Cup) chances</h3><div>{chips}</div></div>""")
    return f"""<div class="title-row"><h2>Projected bracket</h2></div>
<p class="note">The likeliest first round: each division's top three by projected points, then the next two in the conference as wild cards. The percentage is the chance of that exact spot. No re-seeding: the bracket is fixed after the first round, and the club with more points has home ice.</p>
<div class="bracket">{''.join(cols)}</div>"""

START_KEY = "start"
WATCH_KEY = "tonight"
WATCH_WORD = "tonight&rsquo;s"
MY_TEAM_KEY = "nhlMyTeam"
ROOT_NOTE = ("Tonight&rsquo;s games, ranked by how much they move this team&rsquo;s playoff and division chances "
             "(its own game first), weighted by how uncertain each game is.")


def is_live(g):
    return g["live"]


def status_label(g):
    return status_text(g)


def result_letter(g, t, mine, theirs):
    if mine > theirs:
        return "W"
    return "OTL" if (g.get("last") or "REG") != "REG" else "L"


def my_record(v, t):
    return f'{full_rec(v, t)} &middot; {esc(DIV_SHORT.get(v["teams"][t]["div"], ""))}'


def my_tiles(v, t):
    sim, base = v["sim"], (v.get("base") or {}).get("day") or {}
    d = sim["make"].get(t, 0.0) - base.get(t, sim["make"].get(t, 0.0))
    rank = {x: i + 1 for i, x in enumerate(v["power"])}
    return [("Playoffs", pct(sim["make"][t])), ("Since yesterday", (f'{"+" if d >= 0 else "&minus;"}{abs(d):.0f}' if abs(d) >= 0.5 else "&ndash;")),
            ("Division", pct(sim["div"][t])), ("Presidents&rsquo;", pct(sim["pres"][t])), ("Proj pts", f'{sim["avg_pts"][t]:.0f}'),
            ("Cup", pct(sim["cup"][t])), ("Power #", str(rank.get(t, "&ndash;")))]


# ---------- My Team ----------
MY_TEAM_ROWS = 10


def team_games(v, t):
    return [g for g in v["games"] if t in (g["home"], g["away"])]


def when_text(g):
    """'Sun 12/7, 1:00 PM' in local time."""
    try:
        dt = datetime.fromisoformat((g.get(START_KEY) or "").replace("Z", "+00:00")).astimezone()
        day = dt.strftime("%a %m/%d").replace(" 0", " ").replace("/0", "/")
        if dt.hour == 0 and dt.minute == 0:
            return f"{day}, time TBD"
        return f'{day}, {dt.strftime("%I:%M %p").lstrip("0")}'
    except Exception:
        return ""


def win_chance(v, g, t):
    p = v["p"].get(g["id"])
    if p is None:
        return None
    return 100.0 * (p if t == g["home"] else 1.0 - p)


def root_rows(v, team):
    """Watched games ranked by how much they move this team's playoff and
    division chances: [(own, solid, weight, game, (now, if home, if away) x2, root home)]."""
    sim, out = v["sim"], []
    for g in v[WATCH_KEY]:
        if g["completed"]:
            continue
        sw = sim["swing"].get(g["id"])
        if not sw or not sw["n_home"] or not sw["n_away"]:
            continue
        own = team in (g["home"], g["away"])
        nh, na = sw["n_home"], sw["n_away"]

        def move(a, b, now):
            ih, ia = sw[a].get(team, 0.0), sw[b].get(team, 0.0)
            ph, pa = ih / 100.0, ia / 100.0
            se = 100.0 * ((ph * (1 - ph) / nh + pa * (1 - pa) / na) ** 0.5)
            return now.get(team, 0.0), ih, ia, abs(ih - ia) >= 2.0 * max(se, 0.25)
        mk = move("if_home", "if_away", sim["make"])
        dv = move("div_if_home", "div_if_away", sim["div"])
        dm, dd = mk[1] - mk[2], dv[1] - dv[2]
        if not own and not ((abs(dm) >= MIN_SWING and mk[3]) or (abs(dd) >= MIN_SWING and dv[3])):
            continue
        p = v["p"].get(g["id"], 0.5)
        weight = (abs(dm) + DIV_WEIGHT * abs(dd)) * 4.0 * p * (1.0 - p)
        root_home = (team == g["home"]) if own else (dm > 0 if abs(dm) >= MIN_SWING else dd >= 0)
        out.append((own, mk[3] or dv[3] or own, weight, g, mk, dv, root_home))
    out.sort(key=lambda r: (not r[0], not r[1], -r[2]))
    return out[:MY_TEAM_ROWS]


def render_myteam(v, team=None):
    """My Team: pick a team (remembered in the browser), see its odds, its next
    game, which games to root for, and the rest of its schedule."""
    teams = sorted(v["teams"], key=lambda t: v["teams"][t]["name"].lower())
    if team not in v["teams"]:
        team = None
    opts = '<option value="">Pick a team&hellip;</option>' + "".join(
        f'<option value="{esc(t)}"{" selected" if t == team else ""}>{esc(v["teams"][t]["name"])}</option>' for t in teams)
    script = """<script>
(function() {
  var KEY = '%s', sel = document.getElementById('myteam'), cur = %s;
  sel.addEventListener('change', function() {
    if (!sel.value) return;
    try { localStorage.setItem(KEY, sel.value); } catch (e) {}
    location.href = '/myteam?team=' + encodeURIComponent(sel.value);
  });
  if (cur) { try { localStorage.setItem(KEY, cur); } catch (e) {} }
  else { var s = null; try { s = localStorage.getItem(KEY); } catch (e) {}
         if (s) location.replace('/myteam?team=' + encodeURIComponent(s)); }
})();
</script>""" % (MY_TEAM_KEY, json.dumps(team or ""))
    head = f'<div class="title-row"><h2>My Team</h2><select id="myteam" class="mtsel">{opts}</select></div>'
    if not team:
        return head + ('<p class="note">Pick your team: this page then shows its chances, its next game, which games '
                       'to root for, and the rest of its schedule. Your pick is remembered in this browser.</p>') + script
    sim, info = v["sim"], v["teams"][team]
    tiles = "".join(f'<div class="mttile"><div class="mtv">{val}</div><div class="mtl">{lab}</div></div>'
                    for lab, val in my_tiles(v, team))
    card = f"""<div class="mthead">{logo(v, team, 44)}<div><div class="mtname">{esc(info['name'])}</div>
<div class="trec">{my_record(v, team)}</div></div></div>
<div class="mttiles">{tiles}</div>"""

    left = [g for g in team_games(v, team) if not g["completed"]]
    if left:
        g = left[0]
        opp = g["away"] if team == g["home"] else g["home"]
        live = is_live(g)
        wc = win_chance(v, g, team)
        score = f' &middot; {g["away_score"]}&ndash;{g["home_score"]}' if live else ""
        status = f'<span class="live"><span class="blip"></span>{esc(status_label(g))}</span>' if live else esc(when_text(g))
        game_html = (f'<div class="mtgame">{"Now" if live else "Next"}: {status}{score} &middot; {"vs" if team == g["home"] else "at"} '
                     f'{logo(v, opp, 18)}{esc(nick(v, opp))}{f" &middot; <b>{wc:.0f}%</b> to win" if wc is not None else ""}'
                     f'{" &middot; " + esc(g.get("tv")) if g.get("tv") else ""}</div>')
    else:
        game_html = '<div class="mtgame">Regular season over.</div>'

    lines = []
    for own, solid, weight, g, mk, dv, root_home in root_rows(v, team):
        h, a = g["home"], g["away"]
        rt = h if root_home else a
        ab = lambda t: esc(v["teams"][t]["abbr"])

        def outcome(m, label):
            now, ih, ia, _ = m
            if abs(ih - ia) < MIN_SWING:
                return f'<span class="mto quiet">{label}: no real change ({pct(now)})</span>'
            return (f'<span class="mto">{label} {pct(now)} &rarr; <span class="{"up" if ia > ih else "down"}">{pct(ia)}</span> if {ab(a)} / '
                    f'<span class="{"up" if ih >= ia else "down"}">{pct(ih)}</span> if {ab(h)}</span>')
        live = is_live(g)
        status = f'<span class="live"><span class="blip"></span>{esc(status_label(g))}</span>' if live else esc(when_text(g))
        cls = "mtrow" + (" own" if own else "") + ("" if solid else " noise") + (" live-row" if live else "")
        lines.append(f"""<div class="{cls}">
  <div class="mtm">{status} &middot; {logo(v, a, 16)}{esc(nick(v, a))} at {logo(v, h, 16)}{esc(nick(v, h))}</div>
  <div class="mtroot">Root for {logo(v, rt, 16)}<b>{ab(rt)}</b></div>
  <div class="mtouts">{outcome(mk, 'Playoffs')}{outcome(dv, 'Division')}</div>
</div>""")
    make = sim["make"].get(team, 0.0)
    if lines:
        games_html = "".join(lines)
    elif make >= 99.5 or make < 0.5:
        games_html = f'<p class="quiet">{esc(nick(v, team))}&rsquo;s playoff chance is {pct(make)}, so no {WATCH_WORD} game moves it.</p>'
    else:
        games_html = f'<p class="quiet">No {WATCH_WORD} game moves {esc(nick(v, team))}&rsquo;s chances by half a point or more.</p>'

    rows = []
    for g in team_games(v, team):
        opp = g["away"] if team == g["home"] else g["home"]
        where = "vs" if team == g["home"] else "at"
        if g["completed"]:
            mine, theirs = (g["home_score"], g["away_score"]) if team == g["home"] else (g["away_score"], g["home_score"])
            res = result_letter(g, team, mine, theirs)
            right = f'<span class="{"up" if res == "W" else ("down" if res == "L" else "")}">{res} {mine}&ndash;{theirs}</span>'
        else:
            wc = win_chance(v, g, team)
            right = f'<span {heat(wc)} class="wc">{wc:.0f}%</span>' if wc is not None else ""
        rows.append(f'<tr class="{"done" if g["completed"] else ""}"><td class="l">{esc(when_text(g))}</td><td class="l">{where} {logo(v, opp, 16)}{esc(nick(v, opp))}</td><td class="num">{right}</td></tr>')
    sched = (f'<table class="mtsched"><thead><tr><th class="l">When</th><th class="l">Opponent</th><th>Result / win chance</th></tr></thead>'
             f'<tbody>{"".join(rows)}</tbody></table>')
    return f"""{head}{card}{game_html}
<h3 class="lop-h">Root for</h3>
<p class="note">{ROOT_NOTE} Green = the better result for {esc(nick(v, team))}. Faded rows could be random noise in the simulations.</p>
<div class="mtlist">{games_html}</div>
<h3 class="lop-h">Schedule</h3>
<p class="note">Win chances for games left come from the same model as the odds (betting lines where posted).</p>
{sched}{script}"""


# ---------- Track Record ----------
# Every game's last pregame win chance is logged, then graded once it's final.
TRACK_BUCKETS = [(50, 60), (60, 70), (70, 80), (80, 90), (90, 101)]


def log_picks(rows, path):
    """rows: [{id, date, home, away, hn, an, p (pregame home chance or None), final ((hs, as) or None)}]."""
    try:
        log = load_json(path, {})
        changed = False
        for r in rows:
            k = str(r["id"])
            e = log.get(k)
            if r["p"] is not None and r["final"] is None:
                new = {"date": r["date"], "home": r["home"], "away": r["away"], "hn": r["hn"], "an": r["an"], "p": round(r["p"], 4)}
                if e != new:
                    log[k] = new
                    changed = True
            elif e is not None and r["final"] is not None and "hs" not in e:
                e["hs"], e["as"] = r["final"]
                changed = True
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(log), encoding="utf-8")
    except Exception:
        traceback.print_exc()


def render_track(v, path, since_note):
    log = load_json(path, {})
    done = sorted((e for e in log.values() if "hs" in e and e["hs"] != e["as"]), key=lambda e: e["date"] or "")
    pending = sum(1 for e in log.values() if "hs" not in e)
    head = '<div class="title-row"><h2>Track Record</h2></div>'
    note = (f'<p class="note">Every game&rsquo;s last pregame win chance from this model (betting lines where it uses them), '
            f'graded once the game is final. {since_note} {pending} game{"s" if pending != 1 else ""} logged and waiting on a result.</p>')
    if not done:
        return head + note + '<p class="quiet">No graded games yet: check back after the next games go final.</p>'
    fav_p = lambda e: max(e["p"], 1.0 - e["p"])
    fav_won = lambda e: (e["hs"] > e["as"]) == (e["p"] >= 0.5)
    n = len(done)
    hits = sum(fav_won(e) for e in done)
    exp = sum(fav_p(e) for e in done)
    brier = sum((e["p"] - (1.0 if e["hs"] > e["as"] else 0.0)) ** 2 for e in done) / n
    tiles = [("Games graded", str(n)), ("Favorite won", f"{hits}&ndash;{n - hits}"), ("Hit rate", f"{100.0 * hits / n:.0f}%"),
             ("Expected", f"{100.0 * exp / n:.0f}%"), ("Brier score", f"{brier:.3f}")]
    tiles_html = "".join(f'<div class="mttile"><div class="mtv">{val}</div><div class="mtl">{lab}</div></div>' for lab, val in tiles)
    rows = []
    for lo, hi in TRACK_BUCKETS:
        b = [e for e in done if lo <= 100.0 * fav_p(e) < hi]
        if not b:
            rows.append(f'<tr><td class="l">{lo}&ndash;{min(hi, 100)}%</td><td class="num">0</td><td class="num">&ndash;</td><td class="num">&ndash;</td><td class="num">&ndash;</td></tr>')
            continue
        w = sum(fav_won(e) for e in b)
        e_ = sum(fav_p(e) for e in b)
        diff = 100.0 * (w - e_) / len(b)
        rows.append(f'<tr><td class="l">{lo}&ndash;{min(hi, 100)}%</td><td class="num">{len(b)}</td><td class="num">{100.0 * e_ / len(b):.0f}%</td>'
                    f'<td class="num"><b>{100.0 * w / len(b):.0f}%</b></td><td class="num {"up" if diff >= 0 else "down"}">{"+" if diff >= 0 else "&minus;"}{abs(diff):.0f}</td></tr>')
    calib = ('<table class="mtsched"><thead><tr><th class="l">Favorite&rsquo;s chance</th><th>Games</th><th>Expected</th><th>Actual</th><th>Diff</th></tr></thead>'
             f'<tbody>{"".join(rows)}</tbody></table>')
    recent = []
    for e in reversed(done[-30:]):
        fav_home = e["p"] >= 0.5
        fav = e["hn"] if fav_home else e["an"]
        ok = fav_won(e)
        recent.append(f'<tr><td class="l">{esc(track_day(e["date"]))}</td><td class="l">{esc(e["an"])} {e["as"]} at {esc(e["hn"])} {e["hs"]}</td>'
                      f'<td class="l">{esc(fav)} {100.0 * fav_p(e):.0f}%</td><td class="num {"up" if ok else "down"}">{"&#10003;" if ok else "&#10007;"}</td></tr>')
    recent_html = ('<table class="mtsched"><thead><tr><th class="l">Date</th><th class="l">Final</th><th class="l">Our favorite</th><th>Right?</th></tr></thead>'
                   f'<tbody>{"".join(recent)}</tbody></table>')
    return f"""{head}{note}<div class="mttiles">{tiles_html}</div>
<h3 class="lop-h">Calibration</h3>
<p class="note">Games grouped by how sure the model was. A well-calibrated model&rsquo;s 70% favorites win about 70% of the time, so Actual should track Expected; small groups bounce around. Brier score: 0 is perfect, 0.250 is a coin flip on every game.</p>
{calib}
<h3 class="lop-h">Latest results</h3>
{recent_html}"""


def track_day(d):
    try:
        return datetime.fromisoformat((d or "").replace("Z", "+00:00")).astimezone().strftime("%a %m/%d").replace(" 0", " ").replace("/0", "/")
    except Exception:
        return d or ""

PICKS_FILE = ROOT / "data" / "picks.json"


def pick_rows(v):
    return [{"id": g["id"], "date": g.get("start") or g["date"], "home": g["home"], "away": g["away"], "hn": nick(v, g["home"]), "an": nick(v, g["away"]),
             "p": v["p"].get(g["id"]) if not g["live"] and not g["completed"] else None,
             "final": (g["home_score"], g["away_score"]) if g["completed"] else None} for g in v["games"]]


def render_trackrecord(v):
    return render_track(v, PICKS_FILE, "Logging began Dec 5, 2026.")


def render_power(v):
    sim, mp, sag = v["sim"], v["mp"], v["sagarin"]
    vals = [x for x in sag.values() if x is not None]
    smean = sum(vals) / len(vals) if vals else 0.0
    rows = []
    for i, t in enumerate(v["power"]):
        m = mp.get(t) or {}
        gp = m.get("gp") or 0
        xgd = (m["xgf"] - m["xga"]) / gp if gp else None
        gd = (m["gf"] - m["ga"]) / gp if gp else None
        xgp = 100 * m["xgf"] / (m["xgf"] + m["xga"]) if gp and (m["xgf"] + m["xga"]) else None
        s = sag.get(t)
        f = lambda x, d=2: "&ndash;" if x is None else f"{x:+.{d}f}"
        rows.append(f"""<tr><td class="rk">{i + 1}</td><td class="team">{logo(v, t)}{pos_tag(v, t)}<span class="nm">{esc(v['teams'][t]['name'])}</span></td>
<td>{rec(v, t)}</td><td class="num"><b>{v['ratings'][t]:+.2f}</b></td><td class="num">{f(None if s is None else s - smean)}</td>
<td class="num">{'&ndash;' if xgp is None else f'{xgp:.1f}%'}</td><td class="num">{f(xgd)}</td><td class="num">{f(gd)}</td>
<td class="num">{sim['avg_pts'][t]:.0f}</td></tr>""")
    return f"""<div class="title-row"><h2>Power ratings</h2></div>
<p class="note">Goals per game better (+) or worse than an average team on neutral ice. Our rating is built on expected goals (shot quality, from MoneyPuck) plus only 15% of the gap between actual goals and expected goals, because goaltending and finishing swing a lot from game to game; it starts from 30% of last season's rating. In tests on every 2025&ndash;26 game this predicted better than goal differential. Home edge: {v['home']:+.2f} goals. Sagarin (centered on the league average; through {esc(v['sag_date'] or 'n/a')}) is shown for comparison, not used.</p>
<table class="power"><thead><tr><th>#</th><th class="l">Team</th><th>Rec</th><th>Rating</th><th>Sagarin</th><th>xG share</th><th>xG diff/gm</th><th>Goal diff/gm</th><th>Proj Pts</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>"""

# ---------- page shell ----------

CSS = """
:root { --bg:#ffffff; --panel:#f4f5f7; --border:#dde1e6; --text:#000; --muted:#5f6b7a; --accent:#0e7490; }
:root[data-theme="dark"] { --bg:#0b0d10; --panel:#14171c; --border:#24282f; --text:#e8e8e8; --muted:#8a8f98; --accent:#67d4f0; }
* { box-sizing:border-box; }
body { margin:0; padding:12px 20px 40px; background:var(--bg); color:var(--text); font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif; }
header { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:10px; }
h1 { font-size:22px; margin:0; letter-spacing:.02em; } h1 span { color:var(--accent); }
h2 { font-size:18px; margin:0; } h3 { font-size:12px; letter-spacing:.06em; text-transform:uppercase; color:var(--muted); margin:0 0 6px; }
.meta { color:var(--muted); font-size:13px; margin-bottom:12px; }
.btn { background:var(--panel); color:var(--muted); border:1px solid var(--border); padding:3px 10px; border-radius:6px; font-size:14px; cursor:pointer; }
.page-nav { display:flex; gap:4px; margin-bottom:10px; border-bottom:1px solid var(--border); flex-wrap:wrap; }
.page-nav a { padding:6px 14px; font-size:14px; font-weight:600; color:var(--muted); text-decoration:none; border-bottom:2px solid transparent; margin-bottom:-1px; }
.page-nav a.active { color:var(--text); border-bottom-color:var(--accent); }
.seg { display:inline-flex; border:1px solid var(--border); border-radius:8px; overflow:hidden; }
.seg a { padding:5px 12px; font-size:13px; font-weight:600; color:var(--muted); text-decoration:none; }
.seg a.on { background:var(--accent); color:#000; }
.tsearch { display:flex; align-items:center; gap:8px; flex:1; justify-content:flex-end; }
.tsearch input { background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font-size:13.5px; width:240px; max-width:100%; }
.tsearch input:focus { outline:none; border-color:var(--accent); }
.tsmsg { color:var(--muted); font-size:12px; white-space:nowrap; } .tsnone { margin:6px 0 12px; }
.gcard.found { border-color:var(--accent); box-shadow:0 0 0 1px var(--accent); }
.mv { font-size:11px; font-weight:800; white-space:nowrap; } .mv.up { color:#16a34a; } .mv.down { color:#dc2626; }
.szn { font-size:10.5px; color:var(--muted); white-space:nowrap; font-weight:600; } .zero { color:var(--muted); opacity:.5; }
td.chg { text-align:center; padding-left:2px; padding-right:2px; }
.mtsel { background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font-size:13.5px; width:240px; max-width:100%; }
.mtsel:focus { outline:none; border-color:var(--accent); }
.mthead { display:flex; align-items:center; gap:12px; margin:10px 0; } .mtname { font-size:20px; font-weight:800; display:flex; align-items:center; }
.trec { font-size:12px; font-weight:600; color:var(--muted); }
.mttiles { display:grid; grid-template-columns:repeat(7,1fr); gap:10px; margin:0 0 12px; } @media (max-width:900px) { .mttiles { grid-template-columns:repeat(3,1fr); } }
.mttile { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:8px 10px; } .mtv { font-size:20px; font-weight:800; } .mtl { color:var(--muted); font-size:11.5px; text-transform:uppercase; letter-spacing:.04em; }
.mtgame { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:8px 12px; display:flex; align-items:center; gap:6px; flex-wrap:wrap; font-size:14px; }
.mtlist { display:flex; flex-direction:column; gap:8px; }
.mtrow { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:8px 12px; display:grid; grid-template-columns:minmax(0,1.6fr) 150px minmax(0,1.6fr); gap:10px; align-items:center; font-size:13px; }
.mtrow.own { border-left:4px solid var(--accent); } .mtrow.live-row { border-color:#16a34a; } .mtrow.noise { opacity:.6; }
.mtm, .mtroot { display:flex; align-items:center; gap:4px; flex-wrap:wrap; } .mtouts { display:flex; flex-direction:column; gap:2px; font-variant-numeric:tabular-nums; }
.mto .up { color:#16a34a; font-weight:700; } .mto .down { color:#dc2626; } .quiet { color:var(--muted); }
.mtsched { border-collapse:collapse; font-size:13px; min-width:420px; } .mtsched td, .mtsched th { padding:4px 10px; border-bottom:1px solid var(--border); }
.mtsched th { color:var(--muted); font-size:11.5px; text-transform:uppercase; } .mtsched .l { text-align:left; } .mtsched tr.done td { color:var(--muted); }
.mtsched .wc { padding:1px 6px; border-radius:4px; }
.mtsched td .logo { vertical-align:middle; margin:0 4px; }
.title-row { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin:8px 0 4px; }
.note { color:var(--muted); font-size:13px; margin:2px 0 12px; }
table { border-collapse:collapse; width:100%; font-size:14px; }
th { color:var(--muted); font-size:11.5px; text-transform:uppercase; letter-spacing:.04em; padding:4px 6px; border-bottom:2px solid var(--border); text-align:right; white-space:nowrap; }
th.l { text-align:left; }
td { padding:4px 6px; border-bottom:1px solid var(--border); text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
td.team { text-align:left; display:flex; align-items:center; gap:7px; font-weight:600; }
td.rk { font-weight:800; width:28px; }
.logo { width:20px; height:20px; object-fit:contain; flex:none; display:inline-block; }
.cf { color:var(--muted); font-weight:400; font-size:12px; }
tr.in-field td { background:rgba(103,212,240,.10); }
.up { color:#16a34a; font-weight:700; } .down { color:#dc2626; font-weight:700; }
.two { display:grid; grid-template-columns:1fr; gap:18px; } .conf-h { margin-top:14px; font-size:14px; color:var(--text); }
.strip { display:inline-flex; gap:2px; } .sc { width:22px; height:18px; border-radius:3px; border:1px solid var(--border); font-size:10px; font-weight:700; display:inline-flex; align-items:center; justify-content:center; }
.prk { display:inline-flex; align-items:center; justify-content:center; min-width:30px; padding:0 4px; height:16px; border-radius:4px; background:var(--accent); color:#000; font-weight:800; font-size:10.5px; margin-right:4px; flex:none; }
.ggrid { display:grid; grid-template-columns:repeat(3,1fr); gap:14px; }
@media (max-width:1250px) { .ggrid { grid-template-columns:repeat(2,1fr); } } @media (max-width:800px) { .ggrid { grid-template-columns:1fr; } }
.gcard { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
.gcard.live-card { border:2px solid #16a34a; box-shadow:0 0 0 1px rgba(22,163,74,.35); }
.imp { border-radius:4px; padding:0 6px; font-weight:800; font-size:12px; white-space:nowrap; }
.t-brnz { background:#8c4a22; color:#fff; } .t-silv { background:#c9ced6; color:#111; }
.t-gold { background:#ffc928; color:#000; }
.t-plat { background:linear-gradient(135deg,#f2fdff,#7fd8ff); color:#002a3a; box-shadow:0 0 6px rgba(127,216,255,.8); }
.gtop { display:flex; gap:10px; font-size:12px; color:var(--muted); font-weight:600; align-items:center; } .gtop .spread { margin-left:auto; }
.dtag { font-size:10.5px; border:1px solid var(--border); border-radius:4px; padding:0 5px; }
.gteams { display:flex; align-items:center; justify-content:space-between; gap:6px; font-weight:700; font-size:15px; margin:8px 0 6px; }
.gteams span { display:flex; align-items:center; gap:6px; } .score { font-size:18px; }
.gteams .tn { display:flex; flex-direction:column; align-items:flex-start; gap:0; line-height:1.15; }
.gteams .home .tn { align-items:flex-end; } .gteams .tline { gap:0; }
.trec { font-size:11px; font-weight:600; color:var(--muted); }
.wpbar { display:flex; height:7px; border-radius:4px; overflow:hidden; }
.wplab { display:flex; justify-content:space-between; font-size:11px; color:var(--muted); margin:2px 0 8px; }
.delta { display:grid; grid-template-columns:18px 1fr 58px 104px 104px; align-items:center; gap:6px; font-size:13px; padding:2px 0; }
.delta .nm, .fmove .nm { font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; display:flex; align-items:center; }
.delta .now { color:var(--muted); font-size:12px; text-align:right; }
.delta.noise { opacity:.38; }
.delta.kicked { grid-template-columns:18px 1fr 80px 96px 96px; } .delta.kicked .now { white-space:nowrap; } .khead { font-size:11px; color:var(--muted); padding:0 0 2px 24px; }
.delta .kick, .fmove .kick { color:var(--muted); font-size:12px; text-align:right; }
.fmove.noise { opacity:.38; }
.fmove { display:grid; grid-template-columns:18px 1fr 44px 14px 44px 36px 64px; align-items:center; gap:6px; font-size:13px; padding:2px 0; }
.fmove .now { text-align:right; font-weight:600; } .fmove .arr { color:var(--muted); text-align:center; } .fmove .up, .fmove .down { text-align:right; }
.delta .out { font-size:12px; text-align:right; font-variant-numeric:tabular-nums; }
.quiet { color:var(--muted); font-size:12.5px; font-style:italic; }
.live { color:#ef4444; display:inline-flex; align-items:center; gap:5px; }
.blip { width:8px; height:8px; border-radius:50%; background:#ef4444; animation:pulse 1.6s infinite; }
@keyframes pulse { 0% { box-shadow:0 0 0 0 rgba(239,68,68,.55);} 70% { box-shadow:0 0 0 7px rgba(239,68,68,0);} 100% { box-shadow:0 0 0 0 rgba(239,68,68,0);} }
.lop-h { margin-top:26px; } table.lop { max-width:820px; } table.lop td.l { text-align:left; color:var(--muted); } table.lop td.c { text-align:center; color:var(--muted); }
.bracket { display:grid; grid-template-columns:1fr 1fr; gap:22px 30px; } @media (max-width:1000px) { .bracket { grid-template-columns:1fr; } }
.bconf { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
.bconf > h3 { font-size:15px; color:var(--text); }
.lbl { font-size:11px; letter-spacing:.06em; text-transform:uppercase; color:var(--muted); margin:8px 0 2px; }
.bbox { display:flex; align-items:center; gap:7px; height:34px; padding:0 9px; border-radius:7px; margin:3px 0; font-weight:700; font-size:14px; overflow:hidden; white-space:nowrap; }
.bbox .seed { display:inline-flex; align-items:center; justify-content:center; min-width:34px; height:20px; border-radius:10px; background:rgba(255,255,255,.35); font-size:11px; flex:none; }
.bbox .bn { flex:1; overflow:hidden; text-overflow:ellipsis; } .bbox .bp { font-size:12px; opacity:.9; }
.bbox .logo { background:#fff; border-radius:50%; padding:2px; }
.sub-h { margin-top:16px; }
.chip { display:inline-flex; align-items:center; gap:6px; background:var(--bg); border:1px solid var(--border); border-radius:999px; padding:4px 10px; margin:0 6px 6px 0; font-size:13px; font-weight:600; }
table.power { max-width:1000px; }
footer { margin-top:30px; color:var(--muted); font-size:12px; }
@media (max-width:700px) { body { padding:10px 16px 30px; } table.odds, table.power { display:block; overflow-x:auto; } }
"""

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>NHL '26 Predictor</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{css}</style></head>
<body>
<header><h1>NHL <span>'26</span> Predictor</h1><button class="btn" id="theme-toggle"></button></header>
<nav class="page-nav">
  <a href="/" class="{a_odds}">Playoff Odds</a><a href="/tonight" class="{a_tonight}">Tonight</a>
  <a href="/bracket" class="{a_bracket}">Bracket</a><a href="/power" class="{a_power}">Power Ratings</a>
</nav>
<div class="meta">{meta} &middot; simulations run {updated} &middot; scores checked {checked} &middot; refreshing in <span id="countdown">{refresh}s</span> {error}</div>
{body}
<footer>Data: NHL (scores, standings), ESPN (betting lines), expected goals from <a href="https://moneypuck.com" style="color:inherit">MoneyPuck.com</a>, Sagarin ratings. Tiebreakers: the NHL's official procedure. Rough in-house estimates, not official.</footer>
<script>
function applyTheme(t) {{ document.documentElement.setAttribute('data-theme', t);
  document.getElementById('theme-toggle').textContent = t === 'dark' ? 'Light' : 'Dark';
  try {{ localStorage.setItem('nhlPredTheme', t); }} catch (e) {{}} }}
document.getElementById('theme-toggle').addEventListener('click', function() {{
  applyTheme((document.documentElement.getAttribute('data-theme') || 'light') === 'dark' ? 'light' : 'dark'); }});
var saved = null; try {{ saved = localStorage.getItem('nhlPredTheme'); }} catch (e) {{}}
applyTheme(saved || 'dark');
(function() {{ var R = {refresh}; var el = document.getElementById('countdown'); var K = 'refreshAt';
  // one refresh time per app, kept in the browser, so changing tabs doesn't restart the count
  var at = 0; try {{ at = +localStorage.getItem(K) || 0; }} catch (e) {{}}
  var now = Date.now(); if (at <= now || at > now + R * 1000) {{ at = now + R * 1000; try {{ localStorage.setItem(K, at); }} catch (e) {{}} }}
  function tick() {{ var s = Math.max(0, Math.ceil((at - Date.now()) / 1000)); if (el) el.textContent = s + 's';
    if (s === 0) {{ try {{ localStorage.setItem(K, Date.now() + R * 1000); }} catch (e) {{}} location.reload(); }} }}
  tick(); setInterval(tick, 1000); }})();
</script></body></html>"""


def render_page(active, fn, **kw):
    v, updated, error, checked = state.snapshot()
    err = f'&middot; <span style="color:#dc2626">last update error: {esc(error)}</span>' if error else ""
    if v is None:
        body = '<p class="note">Loading the season and running the first simulations&hellip; (up to a minute: the first load also rates last season)</p>'
        meta = "2026&ndash;27 season"
    else:
        body = fn(v, **kw)
        s = str(v["season"])
        meta = f"{s[:4]}&ndash;{s[6:]} season &middot; {v['sim']['n']:,} simulations"
    t = lambda d: d.strftime("%I:%M:%S %p").lstrip("0") if d else "&ndash;"
    src = state.source
    return PAGE.format(css=CSS, body=body, meta=meta, error=err, refresh=PAGE_REFRESH,
                       updated=t(updated) + (f" on {esc(src)}" if src else ""), checked=t(checked),
                       **{f"a_{k}": ("active" if active == k else "") for k in ("odds", "tonight", "bracket", "power")})


ROUTES = {"/track": ("track", render_trackrecord), "/myteam": ("myteam", render_myteam), "/": ("odds", render_odds), "/tonight": ("tonight", render_tonight), "/bracket": ("bracket", render_bracket), "/power": ("power", render_power)}


def ratings_json():
    """Read-only for other local apps (Best Bets): net ratings in goals per game
    (MoneyPuck xG + Sagarin + results), home edge, league goals average, and
    team info (NHL abbreviations) for matching by name."""
    v, updated, error, checked = state.snapshot()
    if v is None:
        return {"ready": False}
    sim = v["sim"]
    return {"ready": True, "updated": updated.isoformat() if updated else None, "ratings": v["ratings"],
            "home": v["home"], "mu": v.get("mu"), "teams": v.get("teams", {}),
            "checked": checked.isoformat() if checked else None, "error": error,
            "odds": {t: [round(sim[k][t], 2) for k in ("make", "div", "top", "pres")] for t in sim["make"]}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        kw = {}
        if path == "/myteam":
            kw["team"] = (parse_qs(url.query).get("team") or [None])[0]
        if path == "/tonight":
            kw["sort"] = "time" if parse_qs(url.query).get("sort") == ["time"] else "importance"
        if path == "/api/ratings.json":
            body = json.dumps(ratings_json(), default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path not in ROUTES:
            self.send_response(404)
            self.end_headers()
            return
        try:
            body = render_page(*ROUTES[path], **kw).encode("utf-8")
        except Exception:
            traceback.print_exc()
            self.send_response(500)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


def main():
    threading.Thread(target=poll_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}/"
    print(f"NHL '26 predictor at {url}")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    server.serve_forever()


if __name__ == "__main__":
    main()
