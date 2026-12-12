#!/usr/bin/env python3
"""Live data for the NHL predictor: schedule, scores and standings (NHL
API, through nhl-playoff-web's nhl_engine.py, which is loaded but never
changed), betting lines (ESPN), team expected goals (MoneyPuck's season
summary download, free for non-commercial use with credit to
MoneyPuck.com) and Sagarin's ratings. Stdlib only."""

import csv
import io
import json
import re
import sys
import unicodedata
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "nhl-playoff-web"))
import nhl_engine as NE  # noqa: E402

ESPN_SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard"
MONEYPUCK_TEAMS = "https://moneypuck.com/moneypuck/playerData/seasonSummary/{year}/regular/teams.csv"
SAGARIN_URL = "http://sagarin.com/sports/nhlsend.htm"
UA = "curl/8.21.0"


def get(url, timeout=40):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")

# ---------- betting lines ----------

def fetch_lines(day, teams):
    """{(home abbr, away abbr): home win chance} from ESPN's moneyline for
    one day (YYYY-MM-DD). ESPN gives only the favorite's line, so the
    bookmaker's margin is taken off as a flat 2 points."""
    d = json.loads(get(f"{ESPN_SCOREBOARD}?dates={day.replace('-', '')}"))
    by_name = {plain(t["name"]): abbr for abbr, t in teams.items()}
    out = {}
    for e in d.get("events", []):
        c = e["competitions"][0]
        side = {x["homeAway"]: x for x in c["competitors"]}
        try:
            home = by_name[plain(side["home"]["team"]["displayName"])]
            away = by_name[plain(side["away"]["team"]["displayName"])]
        except KeyError:
            continue
        details = ((c.get("odds") or [{}])[0].get("details") or "")
        m = re.match(r"^(\S+)\s+([-+]\d+)$", details.strip())
        if not m:
            continue
        ml = int(m.group(2))
        raw = abs(ml) / (abs(ml) + 100.0) if ml < 0 else 100.0 / (ml + 100.0)
        fav = max(0.5, raw - 0.02)
        fav_abbr = m.group(1)
        home_espn = side["home"]["team"].get("abbreviation", "")
        out[(home, away)] = fav if fav_abbr == home_espn else 1.0 - fav
    return out

# ---------- MoneyPuck ----------

def fetch_moneypuck(year):
    """Season-to-date team totals (all situations): {abbr: {gp, xgf, xga, gf, ga}}.
    year = the season's first year (2026 for 2026-27)."""
    out = {}
    for r in csv.DictReader(io.StringIO(get(MONEYPUCK_TEAMS.format(year=year)))):
        if r.get("situation") != "all":
            continue
        out[r["team"]] = {"gp": int(float(r["games_played"])), "xgf": float(r["xGoalsFor"]), "xga": float(r["xGoalsAgainst"]),
                          "gf": float(r["goalsFor"]), "ga": float(r["goalsAgainst"])}
    return out

# ---------- Sagarin ----------

SAGARIN_LINE_RE = re.compile(r"^\s*(\d+)\s+(.+?)\s+=\s+([\-\d.]+)\s", re.M)
SAGARIN_HOME_RE = re.compile(r"HOME ADVANTAGE=\[\s*([\-\d.]+)\s*\]")
SAGARIN_DATE_RE = re.compile(r"through results of ([^<\n]+)")


def plain(name):
    """Lowercase without accents, so Montréal matches Montreal."""
    return "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c)).lower().strip()


def fetch_sagarin(teams):
    """Sagarin rating by team abbreviation (matched on full name), his home
    edge, and the date his ratings run through. His NHL ratings are in
    goals."""
    html = get(SAGARIN_URL).replace("\r", "")
    by_name = {}
    for _r, name, rating in SAGARIN_LINE_RE.findall(html):
        by_name.setdefault(plain(name), float(rating))
    out = {a: by_name[plain(t["name"])] for a, t in teams.items() if plain(t["name"]) in by_name}
    m = SAGARIN_HOME_RE.search(html)
    d = SAGARIN_DATE_RE.search(html)
    return out, (float(m.group(1)) if m else None), (d.group(1).strip() if d else "")
