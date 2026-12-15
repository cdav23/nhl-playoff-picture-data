"""NHL playoff math: data from the NHL's public API, records rebuilt from game
results, the official tie-breaking procedure, seeding, and proven clinch /
elimination checks.

Points: a win is 2, an overtime or shootout loss is 1, a regulation loss 0.

Clinch and elimination are proven with max-flow over the real remaining
schedule. A tie on points always counts against the team being checked, so
a clinch that depends on a tiebreaker can show up late but never wrong.
"""

import itertools
import json
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

API = "https://api-web.nhle.com/v1"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

# division abbrev -> (conference, name); conferences in display order
DIVISIONS = {
    "M": ("E", "Metropolitan"),   # Metro listed first
    "A": ("E", "Atlantic"),
    "C": ("W", "Central"),
    "P": ("W", "Pacific"),
}
CONFERENCES = ["E", "W"]
CONF_NAME = {"E": "Eastern", "W": "Western"}
DIVISION_SPOTS = 3
WILD_CARDS = 2

# (primary, secondary)
TEAM_COLORS = {
    "ANA": ("#F47A38", "#B9975B"), "BOS": ("#FFB81C", "#000000"), "BUF": ("#003087", "#FFB81C"),
    "CGY": ("#C8102E", "#F1BE48"), "CAR": ("#CE1126", "#000000"), "CHI": ("#CF0A2C", "#000000"),
    "COL": ("#6F263D", "#236192"), "CBJ": ("#002654", "#CE1126"), "DAL": ("#006847", "#8F8F8C"),
    "DET": ("#CE1126", "#FFFFFF"), "EDM": ("#041E42", "#FF4C00"), "FLA": ("#C8102E", "#041E42"),
    "LAK": ("#111111", "#A2AAAD"), "MIN": ("#154734", "#A6192E"), "MTL": ("#AF1E2D", "#192168"),
    "NSH": ("#FFB81C", "#041E42"), "NJD": ("#CE1126", "#000000"), "NYI": ("#00539B", "#F47D30"),
    "NYR": ("#0038A8", "#CE1126"), "OTT": ("#C52032", "#C2912C"), "PHI": ("#F74902", "#000000"),
    "PIT": ("#000000", "#FCB514"), "SJS": ("#006D75", "#EA7200"), "SEA": ("#001628", "#99D9D9"),
    "STL": ("#002F87", "#FCB514"), "TBL": ("#002868", "#FFFFFF"), "TOR": ("#00205B", "#FFFFFF"),
    "UTA": ("#6CACE4", "#010101"), "VAN": ("#00205B", "#00843D"), "VGK": ("#B4975A", "#333F42"),
    "WSH": ("#C8102E", "#041E42"), "WPG": ("#041E42", "#004C97"),
}

# remaining-game outcomes, from the home team's side
OUTCOMES = ["HR", "HO", "AO", "AR"]   # home reg win, home OT/SO win, away OT/SO win, away reg win
OUTCOME_POINTS = {"HR": (2, 0), "HO": (2, 1), "AO": (1, 2), "AR": (0, 2)}


# ---------------------------------------------------------------- fetch ----

def http_json(path):
    req = urllib.request.Request(API + path, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_season_info():
    """(season id, regular-season start, end, playoff end) from the schedule."""
    d = http_json("/schedule/now")
    week = d.get("gameWeek") or []
    season = None
    for w in week:
        for g in w.get("games", []):
            season = g.get("season")
            break
        if season:
            break
    return season, d.get("regularSeasonStartDate"), d.get("regularSeasonEndDate"), d.get("playoffEndDate")


def fetch_teams(on_date):
    """Teams keyed by abbreviation, from the standings on a date."""
    d = http_json(f"/standings/{on_date}")
    teams = {}
    for t in d.get("standings", []):
        abbr = t["teamAbbrev"]["default"]
        color, alt = TEAM_COLORS.get(abbr, ("#555555", "#999999"))
        teams[abbr] = {
            "abbr": abbr,
            "nick": t.get("teamCommonName", {}).get("default", abbr),
            "name": t.get("teamName", {}).get("default", abbr),
            "div": t.get("divisionAbbrev"),
            "conf": t.get("conferenceAbbrev"),
            "color": color, "alt": alt,
            "logo": t.get("teamLogo", ""),
            "api_clinch": t.get("clinchIndicator") or "",
        }
    return teams


def parse_game(g):
    state = g.get("gameState", "FUT")
    # US channels: the national one if there is one, else both teams' local channels
    us = [b for b in g.get("tvBroadcasts", []) if b.get("countryCode") == "US" and (b.get("network") or "").strip()]
    tv = [b["network"].strip() for b in us if b.get("market") == "N"] or \
         list(dict.fromkeys(b["network"].strip() for m in ("H", "A") for b in us if b.get("market") == m))
    return {
        "id": g["id"],
        "date": g.get("gameDate"),
        "start": g.get("startTimeUTC"),
        "home": g["homeTeam"]["abbrev"],
        "away": g["awayTeam"]["abbrev"],
        "state": state,
        "completed": state in ("FINAL", "OFF"),
        "live": state in ("LIVE", "CRIT"),
        "home_score": g["homeTeam"].get("score"),
        "away_score": g["awayTeam"].get("score"),
        "last": (g.get("gameOutcome") or {}).get("lastPeriodType"),
        "tv": ", ".join(tv),
    }


def fetch_schedule(teams, season):
    """Every regular-season game, from each club's season schedule."""
    games = {}
    for abbr in teams:
        d = http_json(f"/club-schedule-season/{abbr}/{season}")
        for g in d.get("games", []):
            if g.get("gameType") == 2:
                games[g["id"]] = parse_game(g)
    return sorted(games.values(), key=lambda g: (g["start"] or "", g["id"]))


def fetch_scoreboard(day):
    """Live detail for one day's games: period, clock, shots, goals."""
    d = http_json(f"/score/{day}")
    out = {}
    for g in d.get("games", []):
        clock = g.get("clock") or {}
        pd = g.get("periodDescriptor") or {}
        goals = g.get("goals") or []
        out[g["id"]] = {
            "game": parse_game(g),
            "period": pd.get("number"),
            "period_type": pd.get("periodType"),
            "clock": clock.get("timeRemaining"),
            "intermission": clock.get("inIntermission", False),
            "home_sog": g["homeTeam"].get("sog"),
            "away_sog": g["awayTeam"].get("sog"),
            "last_goal": goals[-1] if goals else None,
        }
    return out


def fetch_bracket(year):
    try:
        return http_json(f"/playoff-bracket/{year}").get("series", [])
    except Exception:
        return []


# -------------------------------------------------------------- records ----

def winner_loser(g):
    if g["home_score"] is None or g["away_score"] is None:
        return None, None
    if g["home_score"] > g["away_score"]:
        return g["home"], g["away"]
    return g["away"], g["home"]


class Records:
    """Season-to-date records rebuilt from completed games."""

    def __init__(self, teams, games, as_of=None):
        self.teams = teams
        self.done = [g for g in games if g["completed"] and (as_of is None or g["date"] < as_of)]
        self.done_ids = {g["id"] for g in self.done}
        self.rec = {t: defaultdict(int) for t in teams}
        self.mutual = defaultdict(list)   # (a, b) sorted -> completed games
        for g in self.done:
            w, l = winner_loser(g)
            if w is None:
                continue
            last = g["last"] or "REG"
            rw, rl = self.rec[w], self.rec[l]
            rw["gp"] += 1
            rl["gp"] += 1
            rw["w"] += 1
            rw["pts"] += 2
            if last == "REG":
                rw["rw"] += 1
                rw["row"] += 1
                rl["l"] += 1
            else:
                rl["otl"] += 1
                rl["pts"] += 1
                if last == "OT":
                    rw["row"] += 1
            # the shootout winner is credited one goal, already in the final score
            for side, other in (("home", "away"), ("away", "home")):
                t = g[side]
                self.rec[t]["gf"] += g[side + "_score"]
                self.rec[t]["ga"] += g[other + "_score"]
            self.mutual[tuple(sorted((g["home"], g["away"])))].append(g)

    def get(self, t, key):
        return self.rec[t][key]

    def pts(self, t):
        return self.rec[t]["pts"]

    def pct(self, t):
        gp = self.rec[t]["gp"]
        return self.rec[t]["pts"] / (2 * gp) if gp else 0.0

    def h2h_points(self, team, group):
        """(points earned, points available) in games against the rest of
        the group, leaving out each pair's odd game: when one club hosted
        more of their games, its first home game is not counted."""
        earned = avail = 0
        for other in group:
            if other == team:
                continue
            gs = sorted(self.mutual.get(tuple(sorted((team, other))), []), key=lambda g: g["start"] or "")
            at = defaultdict(list)
            for g in gs:
                at[g["home"]].append(g)
            a, b = len(at[team]), len(at[other])
            if a != b:
                extra = team if a > b else other
                skip = at[extra][0]["id"]
                gs = [g for g in gs if g["id"] != skip]
            for g in gs:
                w, _ = winner_loser(g)
                avail += 2
                if w == team:
                    earned += 2
                elif (g["last"] or "REG") != "REG":
                    earned += 1
        return earned, avail


# ------------------------------------------------------------ tiebreak ----

TIEBREAK_STEPS = [
    ("fewer games played", lambda r, t, grp: -r.get(t, "gp")),
    ("regulation wins", lambda r, t, grp: r.get(t, "rw")),
    ("regulation + overtime wins", lambda r, t, grp: r.get(t, "row")),
    ("total wins", lambda r, t, grp: r.get(t, "w")),
    ("head-to-head points", None),
    ("goal differential", lambda r, t, grp: r.get(t, "gf") - r.get(t, "ga")),
    ("goals scored", lambda r, t, grp: r.get(t, "gf")),
]


def _h2h_value(recs, t, group):
    earned, avail = recs.h2h_points(t, group)
    return earned / avail if avail else 0.0


def rank_teams(recs, team_list, notes=None):
    """Order teams by points, then the official tie-breaking procedure. A
    step that splits a tied group restarts the procedure for each part.
    `notes` collects (winner, losers, step) for every tie a step settled."""
    by_pts = defaultdict(list)
    for t in team_list:
        by_pts[recs.pts(t)].append(t)
    out = []
    for p in sorted(by_pts, reverse=True):
        out.extend(_resolve(recs, by_pts[p], notes))
    return out


def _resolve(recs, group, notes):
    if len(group) <= 1:
        return list(group)
    for name, fn in TIEBREAK_STEPS:
        if fn is None:
            vals = {t: _h2h_value(recs, t, group) for t in group}
        else:
            vals = {t: fn(recs, t, group) for t in group}
        if len(set(vals.values())) == 1:
            continue
        parts = defaultdict(list)
        for t in group:
            parts[vals[t]].append(t)
        ordered = []
        for v in sorted(parts, reverse=True):
            sub = _resolve(recs, parts[v], notes)
            ordered.extend(sub)
        if notes is not None:
            for i, t in enumerate(ordered):
                below = [o for o in ordered[i + 1:] if vals[o] != vals[t]]
                if below:
                    notes.append((t, below, name))
        return ordered
    if notes is not None:
        notes.append((None, sorted(group), "unresolved"))
    return sorted(group)


def snapshot(recs, teams):
    """If the season ended today: division orders, conference wild card
    order, the 8 seeds per conference and the first-round pairings."""
    notes = []
    out = {"notes": notes, "division_orders": {}, "conf": {}}
    for div in DIVISIONS:
        members = [t for t in teams if teams[t]["div"] == div]
        out["division_orders"][div] = rank_teams(recs, members, notes)
    for conf in CONFERENCES:
        divs = [d for d in DIVISIONS if DIVISIONS[d][0] == conf]
        tops = {d: out["division_orders"][d][:DIVISION_SPOTS] for d in divs}
        in_div = {t for d in divs for t in tops[d]}
        pool = rank_teams(recs, [t for t in teams if teams[t]["conf"] == conf and t not in in_div], notes)
        wc = pool[:WILD_CARDS]
        leaders = rank_teams(recs, [tops[d][0] for d in divs if tops[d]], notes)
        conf_order = rank_teams(recs, [t for t in teams if teams[t]["conf"] == conf])
        labels = {}
        for d in divs:
            for i, t in enumerate(tops[d]):
                labels[t] = f"{d}{i + 1}"
        for i, t in enumerate(wc):
            labels[t] = f"WC{i + 1}"
        pairs = []
        if len(leaders) == 2 and len(wc) == 2:
            top_div = teams[leaders[0]]["div"]
            other_div = teams[leaders[1]]["div"]
            # the better division winner meets the second wild card
            pairs = [
                (top_div, [(tops[top_div][0], wc[1]), (tops[top_div][1], tops[top_div][2])]),
                (other_div, [(tops[other_div][0], wc[0]), (tops[other_div][1], tops[other_div][2])]),
            ]
        out["conf"][conf] = {
            "tops": tops, "pool": pool, "wc": wc, "leaders": leaders,
            "labels": labels, "pairs": pairs, "order": conf_order,
        }
    out["league"] = rank_teams(recs, list(teams))
    return out


# --------------------------------------------------------------- state ----

class State:
    """Points now, the tiebreak record (regulation wins, regulation +
    overtime wins, total wins) and the games still to play, for the proofs.
    A hypothetical overtime-or-shootout win only raises the upper bound of
    regulation + overtime wins, since it might have been a shootout."""

    def __init__(self, teams, games, recs, extra_results=None):
        self.teams = teams
        self.pts = {t: recs.pts(t) for t in teams}
        self.rw = {t: recs.get(t, "rw") for t in teams}
        self.row_lo = {t: recs.get(t, "row") for t in teams}
        self.row_hi = dict(self.row_lo)
        self.w = {t: recs.get(t, "w") for t in teams}
        self.remaining = [(g["home"], g["away"]) for g in games if g["id"] not in recs.done_ids]
        self.ids = [g["id"] for g in games if g["id"] not in recs.done_ids]
        self.rem = defaultdict(int)
        for h, a in self.remaining:
            self.rem[h] += 1
            self.rem[a] += 1
        self._cache = {}
        if extra_results:
            b = self.branch(extra_results)
            self.__dict__.update(b.__dict__)

    def _apply(self, h, a, o):
        ph, pa = OUTCOME_POINTS[o]
        self.pts[h] += ph
        self.pts[a] += pa
        winner = h if o in ("HR", "HO") else a
        self.w[winner] += 1
        self.row_hi[winner] += 1
        if o in ("HR", "AR"):
            self.rw[winner] += 1
            self.row_lo[winner] += 1

    def branch(self, results):
        """A copy with some remaining games decided: {game id: outcome}."""
        b = State.__new__(State)
        b.teams = self.teams
        b.pts, b.rw, b.w = dict(self.pts), dict(self.rw), dict(self.w)
        b.row_lo, b.row_hi = dict(self.row_lo), dict(self.row_hi)
        b.remaining, b.ids = [], []
        b.rem = defaultdict(int, self.rem)
        for (h, a), gid in zip(self.remaining, self.ids):
            o = results.get(gid)
            if o is None:
                b.remaining.append((h, a))
                b.ids.append(gid)
                continue
            b._apply(h, a, o)
            b.rem[h] -= 1
            b.rem[a] -= 1
        b._cache = {}
        return b

    def max_pts(self, t):
        return self.pts[t] + 2 * self.rem[t]

    # Tiebreak records at a final tie on points, compared step by step:
    # regulation wins, regulation + overtime wins, total wins. Equal through
    # all three is treated as able to go either way.
    def low_record(self, t):
        """t losing everything left in regulation."""
        return (self.rw[t], self.row_lo[t], self.w[t])

    def high_record(self, t):
        """t winning everything left in regulation."""
        r = self.rem[t]
        return (self.rw[t] + r, self.row_hi[t] + r, self.w[t] + r)

    def best_record_at(self, x, n):
        """x's strongest tiebreak record when it adds exactly n points: as
        many wins as fit, all in regulation."""
        k = min(n // 2, self.rem[x])
        return (self.rw[x] + k, self.row_hi[x] + k, self.w[x] + k)

    def worst_record_at(self, x, m):
        """x's weakest tiebreak record when it adds exactly m points: as few
        wins as possible (the rest overtime losses), all in shootouts."""
        k = max(0, m - self.rem[x])
        return (self.rw[x], self.row_lo[x], self.w[x] + k)

    def need_to_pass_low(self, t, x):
        """Points x must add to finish ahead of t when t loses out: enough
        to tie if x could win that tie, otherwise one more."""
        n = self.pts[t] - self.pts[x]
        if n < 0:
            return 0
        return n if self.best_record_at(x, n) >= self.low_record(t) else n + 1

    def cap_below_high(self, t, x):
        """Most points x may add and stay behind t when t wins out: up to a
        tie unless x would surely win it."""
        m = self.max_pts(t) - self.pts[x]
        if m < 0:
            return m
        return m - 1 if self.worst_record_at(x, m) > self.high_record(t) else m

    def conf_teams(self, conf):
        return [t for t in self.teams if self.teams[t]["conf"] == conf]

    def div_teams(self, div):
        return [t for t in self.teams if self.teams[t]["div"] == div]


# ------------------------------------------------------------ max flow ----

def max_flow(edges, source, sink):
    """Dinic's algorithm on a small graph. edges: [(u, v, cap)]."""
    graph = defaultdict(list)
    cap = []
    to = []
    for u, v, c in edges:
        graph[u].append(len(to))
        to.append(v)
        cap.append(c)
        graph[v].append(len(to))
        to.append(u)
        cap.append(0)
    flow = 0
    while True:
        level = {source: 0}
        queue = [source]
        for u in queue:
            for e in graph[u]:
                if cap[e] > 0 and to[e] not in level:
                    level[to[e]] = level[u] + 1
                    queue.append(to[e])
        if sink not in level:
            return flow
        it = {u: 0 for u in level}

        def push(u, f):
            if u == sink:
                return f
            while it[u] < len(graph[u]):
                e = graph[u][it[u]]
                v = to[e]
                if cap[e] > 0 and level.get(v) == level[u] + 1:
                    got = push(v, min(f, cap[e]))
                    if got:
                        cap[e] -= got
                        cap[e ^ 1] += got
                        return got
                it[u] += 1
            return 0

        while True:
            f = push(source, 10 ** 9)
            if not f:
                break
            flow += f


def can_reach_floors(state, subject, reqs):
    """Can every team in `reqs` reach its requirement while `subject` loses
    everything in regulation? reqs: team -> (units, cap per game). Normally
    units are points with at most 2 per game. A team that must also pile up
    regulation wins takes 3 units from each game it wins in regulation (its
    2 points plus the overtime point the loser never gets), so it needs its
    points plus one unit per required regulation win, at most 3 per game. A
    game hands out at most 3 units in all."""
    need = {}
    for t, r in reqs.items():
        units, cap = r if isinstance(r, tuple) else (r, 2)
        if units > 0:
            if units > cap * state.rem[t]:
                return False
            need[t] = (units, cap)
    if not need:
        return True
    edges = []
    total = 0
    for i, (h, a) in enumerate(state.remaining):
        hin, ain = h in need, a in need
        if not hin and not ain:
            continue
        g = ("g", i)
        edges.append(("s", g, 3))
        if hin:
            edges.append((g, h, need[h][1]))
        if ain:
            edges.append((g, a, need[a][1]))
    for t, (units, _) in need.items():
        edges.append((t, "t", units))
        total += units
    return max_flow(edges, "s", "t") >= total


def can_keep_under(state, subject, caps):
    """Can every team in `caps` stay within its cap in extra points while
    `subject` wins everything in regulation? Holding teams down, every game
    can be settled in regulation, so each game between two capped teams
    gives one of them a 2-point win: caps count in whole wins."""
    for t, c in caps.items():
        if c < 0:
            return False
    edges = []
    total = 0
    for i, (h, a) in enumerate(state.remaining):
        if subject in (h, a):
            continue
        if h in caps and a in caps:
            g = ("g", i)
            edges.append(("s", g, 1))
            edges.append((g, h, 1))
            edges.append((g, a, 1))
            total += 1
    if total == 0:
        return True
    for t, c in caps.items():
        edges.append((t, "t", c // 2))
    return max_flow(edges, "s", "t") >= total


# --------------------------------------------------------------- proofs ----
# Making the playoffs: top 3 in the division, or one of the two best among
# the rest of the conference. With a = division rivals ahead and b = teams
# from the other division ahead, a team misses exactly when a >= 3 and
# (a - 3) + max(0, b - 3) >= 2 - i.e. at least (5, 0), (4, 4) or (3, 5).

MISS_PATTERNS = [(5, 0), (4, 4), (3, 5)]
MAKE_PATTERNS = [(2, None), (3, 4), (4, 3)]   # most rivals allowed ahead: (division, other division)


def _rivals(state, t):
    div = state.teams[t]["div"]
    conf = state.teams[t]["conf"]
    d = [x for x in state.teams if state.teams[x]["div"] == div and x != t]
    o = [x for x in state.teams if state.teams[x]["conf"] == conf and state.teams[x]["div"] != div]
    return d, o


def _subsets(cands, k, key):
    """Subsets of size k, the most promising first, without repeats."""
    ordered = sorted(cands, key=key)
    yield tuple(ordered[:k])
    for combo in itertools.combinations(ordered, k):
        if combo != tuple(ordered[:k]):
            yield combo


MODE_COMBOS = 64


def pass_options(state, t, x):
    """Ways x can finish ahead of t when t loses out: [(units, cap per
    game)]. A rival that can only draw level also has to win the tiebreak,
    which takes at least as many regulation wins as t has."""
    n = state.pts[t] - state.pts[x]
    if n < 0:
        return [(0, 2)]
    need = state.need_to_pass_low(t, x)
    if need > n:
        return [(need, 2)]
    reg = state.low_record(t)[0] - state.rw[x]
    if reg <= 0:
        return [(n, 2)]
    opts = [(n + 1, 2)]
    if reg <= state.rem[x]:
        opts.append((n + reg, 3))
    return opts


EXACT_TIE_BUDGET = 50000
SCENARIO_TIE_BUDGET = 1000  # per branch while working out tonight's scenarios


def _feasible_pass(state, t, members):
    """Can every team in `members` finish ahead of t together?"""
    opts = {x: pass_options(state, t, x) for x in members}
    choices = 1
    for x in members:
        choices *= len(opts[x])
    if choices > MODE_COMBOS:
        # too many ways to try one by one: the loosest version of each
        return can_reach_floors(state, t, {x: (min(u for u, _ in opts[x]), max(c for _, c in opts[x]))
                                          for x in members})
    for combo in itertools.product(*(opts[x] for x in members)):
        reqs = dict(zip(members, combo))
        if not can_reach_floors(state, t, reqs):
            continue
        tie_teams = [x for x, (_, cap) in reqs.items() if cap == 3]
        if not tie_teams:
            return True
        # the flow is loose for a team that ties on regulation wins; settle
        # those teams' own results exactly and re-solve the rest
        targets = {x: state.pts[x] + u for x, (u, cap) in reqs.items() if cap == 2}
        # least room to spare first: its results are nearly forced
        tie_teams.sort(key=lambda x: 2 * state.rem[x] - (state.pts[t] - state.pts[x]))
        budget = [getattr(state, "tie_budget", EXACT_TIE_BUDGET)]
        verdict = _exact_ties(state, t, targets, tie_teams, budget)
        if verdict is None or verdict:
            return True     # out of budget counts as possible: never claim too early
    return False


def _exact_ties(state, t, targets, tie_teams, budget):
    """Fix each tying team's remaining results (it must tie t and win the
    tiebreak), then check the outright passers with the flow. Returns True,
    False, or None when the search ran out of budget."""
    if not tie_teams:
        return can_reach_floors(state, t, {m: (p - state.pts[m], 2) for m, p in targets.items()})
    x, rest = tie_teams[0], tie_teams[1:]
    contenders = set(targets) | set(rest)
    mine = [(gid, h, a) for (h, a), gid in zip(state.remaining, state.ids) if x in (h, a)]
    opp = lambda g: g[2] if g[1] == x else g[1]
    n = state.pts[t] - state.pts[x]
    slack = 2 * len(mine) - n
    if slack < 0:
        return False
    # losses go to contenders first (they get the 2 points); never to t
    loss_pool = sorted((g for g in mine if opp(g) != t), key=lambda g: opp(g) not in contenders)
    for nloss in range(0, min(slack, len(loss_pool)) + 1):
        seen_losses = set()
        for losses in itertools.combinations(loss_pool, nloss):
            # losing to the same opponent in a different game is the same choice
            sig = tuple(sorted(opp(g) for g in losses))
            if sig in seen_losses:
                continue
            seen_losses.add(sig)
            wins = [g for g in mine if g not in losses]
            free = [g for g in wins if opp(g) == t or opp(g) not in contenders]
            costly = [g for g in wins if g not in free]
            # Getting ahead depends only on how many wins come in regulation,
            # and every extra one only costs the other contenders a point,
            # so use the fewest that get x ahead (free games first).
            pts = state.pts[x] + 2 * len(wins) + nloss
            low_t = state.low_record(t)
            e_min = None
            for e in range(0, len(costly) + 1):
                rec = (state.rw[x] + len(free) + e, state.row_hi[x] + len(wins), state.w[x] + len(wins))
                if pts > state.pts[t] or (pts == state.pts[t] and rec >= low_t):
                    e_min = e
                    break
            if e_min is None:
                continue
            # a loss to another tying team may need to be in regulation for
            # that team's own tiebreak, so try both kinds there
            loss_kinds = [("OT",) if opp(g) not in rest else ("OT", "REG") for g in losses]
            seen_reg = set()
            for reg_costly, kinds in itertools.product(itertools.combinations(costly, e_min),
                                                       itertools.product(*loss_kinds)):
                sig = (tuple(sorted(opp(g) for g in reg_costly)), kinds)
                if sig in seen_reg:
                    continue
                seen_reg.add(sig)
                budget[0] -= 1
                if budget[0] < 0:
                    return None
                res = {}
                for gid, h, a in free + list(reg_costly):
                    res[gid] = "HR" if h == x else "AR"
                for gid, h, a in costly:
                    if gid not in res:
                        res[gid] = "HO" if h == x else "AO"
                for (gid, h, a), kind in zip(losses, kinds):
                    if kind == "OT":
                        res[gid] = "AO" if h == x else "HO"
                    else:
                        res[gid] = "AR" if h == x else "HR"
                b = state.branch(res)
                ahead = b.pts[x] > b.pts[t] or (b.pts[x] == b.pts[t] and
                                                (b.rw[x], b.row_hi[x], b.w[x]) >= b.low_record(t))
                if not ahead:
                    continue
                # prune with the loose check on everyone still to place
                loose = {m: (p - b.pts[m], 2) for m, p in targets.items()}
                for y in rest:
                    yo = pass_options(b, t, y)
                    loose[y] = (min(u for u, _ in yo), max(c for _, c in yo))
                if not can_reach_floors(b, t, loose):
                    continue
                verdict = _exact_ties(b, t, targets, rest, budget)
                if verdict is None or verdict:
                    return verdict
    return False


def surely_qualifies(state, t):
    """True when no outcome of the remaining games leaves t out."""
    key = ("q", t)
    if key in state._cache:
        return state._cache[key]
    d, o = _rivals(state, t)
    need = lambda x: state.need_to_pass_low(t, x)
    d_c = [x for x in d if state.pts[x] + need(x) <= state.max_pts(x)]
    o_c = [x for x in o if state.pts[x] + need(x) <= state.max_pts(x)]
    result = True
    for k1, k2 in MISS_PATTERNS:
        if len(d_c) < k1 or len(o_c) < k2:
            continue
        found = False
        for dd in _subsets(d_c, k1, lambda x: (need(x), -state.rem[x])):
            for oo in _subsets(o_c, k2, lambda x: (need(x), -state.rem[x])):
                if _feasible_pass(state, t, list(dd + oo)):
                    found = True
                    break
            if found:
                break
        if found:
            result = False
            break
    state._cache[key] = result
    return result


def can_qualify(state, t, patterns=MAKE_PATTERNS):
    """True when some outcome of the remaining games puts t in the playoffs
    (ties on points go t's way here, so a False is a proof)."""
    key = ("c", t, tuple(patterns))
    if key in state._cache:
        return state._cache[key]
    d, o = _rivals(state, t)
    cap = lambda x: state.cap_below_high(t, x)
    result = False
    for fa, fb in patterns:
        forced_d = [x for x in d if cap(x) < 0]
        forced_o = [x for x in o if cap(x) < 0]
        if len(forced_d) > fa or (fb is not None and len(forced_o) > fb):
            continue
        free_d_pool = [x for x in d if x not in forced_d]
        free_o_pool = [x for x in o if x not in forced_o]
        nd = min(fa - len(forced_d), len(free_d_pool))
        no = len(free_o_pool) if fb is None else min(fb - len(forced_o), len(free_o_pool))
        danger = lambda x: (cap(x), -state.rem[x])
        for dd in _subsets(free_d_pool, nd, danger):
            for oo in _subsets(free_o_pool, no, danger):
                freed = set(forced_d) | set(forced_o) | set(dd) | set(oo)
                caps = {x: cap(x) for x in d + o if x not in freed}
                if can_keep_under(state, t, caps):
                    result = True
                    break
            if result:
                break
        if result:
            break
    state._cache[key] = result
    return result


def clinched_first(state, t, group):
    """First in `group` no matter what. A rival that can draw level counts
    as able to pass unless t already wins that tie on regulation wins."""
    return all(state.pts[x] + state.need_to_pass_low(t, x) > state.max_pts(x)
               for x in group if x != t)


def can_finish_first(state, t, group):
    return can_keep_under(state, t, {x: state.cap_below_high(t, x) for x in group if x != t})


def feasible_bounds(state, bounds):
    """Can the remaining games leave every team in `bounds` with extra
    points inside its (low, high) range? Teams not listed are free. A game
    between two bounded teams hands out 2 or 3 points, at most 2 each
    (split freely here). Solved as a circulation with lower bounds."""
    edges = []
    for i, (h, a) in enumerate(state.remaining):
        hb, ab = h in bounds, a in bounds
        if not hb and not ab:
            continue
        if hb and ab:
            g = ("g", i)
            edges += [("S", g, 2, 3), (g, h, 0, 2), (g, a, 0, 2)]
        else:
            edges.append(("S", h if hb else a, 0, 2))
    for x, (lo, hi) in bounds.items():
        lo = max(0, lo)
        if hi < lo:
            return False
        edges.append((x, "T", lo, hi))
    edges.append(("T", "S", 0, 10 ** 6))
    excess = defaultdict(int)
    plain = []
    for u, v, lo, hi in edges:
        plain.append((u, v, hi - lo))
        excess[v] += lo
        excess[u] -= lo
    need = 0
    for node, e in excess.items():
        if e > 0:
            plain.append(("SS", node, e))
            need += e
        elif e < 0:
            plain.append((node, "TT", -e))
    return max_flow(plain, "SS", "TT") >= need


POSITION_LABELS = ["1", "2", "3", "WC1", "WC2"]
# (division rivals ahead, rule for the other division, j): free / exactly j / at most j
POSITION_PATTERNS = {
    "1": [(0, None, None)], "2": [(1, None, None)], "3": [(2, None, None)],
    "WC1": [(3, "atmost", 3)],
    "WC2": [(3, "exact", 4), (4, "atmost", 3)],
}
POSITION_BUDGET = 80


def _split(cands, k, X, state, exact):
    """Ways to pick which of `cands` finish ahead at final total X: exactly
    k of them, or (exact=False) at most k with everyone else held below.
    Yields (must finish ahead, must finish behind); with exact=False the
    picked teams are left free instead of required ahead."""
    ahead_forced = [x for x in cands if state.pts[x] > X]
    behind_forced = [x for x in cands if state.max_pts(x) < X]
    free = [x for x in cands if x not in ahead_forced and x not in behind_forced]
    room = k - len(ahead_forced)
    if room < 0:
        return
    if exact and len(free) < room:
        return
    pick = min(room, len(free))
    for combo in _subsets(free, pick, lambda x: -state.max_pts(x)):
        behind = [x for x in free if x not in combo] + behind_forced
        if exact:
            yield list(ahead_forced) + list(combo), behind
        else:
            yield list(ahead_forced), behind


def reachable_positions(state, t):
    """Every place t can still finish: division places 1-3, WC1, WC2. A tie
    on points can go to whichever side could still win it on regulation
    wins, regulation + overtime wins and total wins."""
    key = ("pos", t)
    if key in state._cache:
        return state._cache[key]
    d, o = _rivals(state, t)
    p, top = state.pts[t], state.max_pts(t)
    out = []
    # try final totals from the middle of t's range outward: the likeliest
    # finishes come first, so a reachable place is usually found at once
    mid = (p + top) // 2
    totals = sorted(range(p, top + 1), key=lambda X: (abs(X - mid), -X))
    for label in POSITION_LABELS:
        spent = 0
        found = False
        for X in totals:
            for k, rule, j in POSITION_PATTERNS[label]:
                for d_ahead, d_behind in _split(d, k, X, state, exact=True):
                    splits = [([], [])] if rule is None else _split(o, j, X, state, exact=(rule == "exact"))
                    for o_ahead, o_behind in splits:
                        spent += 1
                        bounds = {t: (X - p, X - p)}
                        t_best, t_worst = state.best_record_at(t, X - p), state.worst_record_at(t, X - p)
                        for x in d_ahead + o_ahead:
                            n = X - state.pts[x]
                            # at a tie x must be able to win it
                            lo = n if n < 0 or state.best_record_at(x, n) >= t_worst else n + 1
                            bounds[x] = (lo, 2 * state.rem[x])
                        for x in d_behind + o_behind:
                            m = X - state.pts[x]
                            # at a tie t must be able to win it
                            hi = m if m < 0 or state.worst_record_at(x, m) <= t_best else m - 1
                            bounds[x] = (0, hi)
                        if spent > POSITION_BUDGET or feasible_bounds(state, bounds):
                            found = True
                            break
                    if found:
                        break
                if found:
                    break
            if found:
                break
        if found:
            out.append(label)
    state._cache[key] = out
    return out


def statuses(state, snap):
    """Proven clinches/eliminations and reachable places for every team."""
    out = {}
    for t, info in state.teams.items():
        conf, div = info["conf"], info["div"]
        conf_teams = state.conf_teams(conf)
        div_teams = state.div_teams(div)
        st = {
            "presidents": clinched_first(state, t, list(state.teams)),
            "conference": clinched_first(state, t, conf_teams),
            "division": clinched_first(state, t, div_teams),
            "playoffs": surely_qualifies(state, t),
        }
        st["eliminated"] = not can_qualify(state, t)
        st["div_alive"] = (not st["eliminated"]) and can_finish_first(state, t, div_teams)
        st["positions"] = [] if st["eliminated"] else reachable_positions(state, t)
        st["can_miss"] = not st["playoffs"]
        out[t] = st
    return out


def marks_for(st):
    """Most superior first: p Presidents' Trophy, z conference, y division,
    x berth, e eliminated."""
    m = []
    if st["presidents"]:
        m.append("p")
    if st["conference"]:
        m.append("z")
    if st["division"]:
        m.append("y")
    if st["playoffs"]:
        m.append("x")
    if st["eliminated"]:
        m.append("e")
    return m


# ------------------------------------------------------- magic numbers ----

def _kth_largest(values, k):
    v = sorted(values, reverse=True)
    return v[k - 1] if 0 < k <= len(v) else None


def magic_numbers(state, t, st, snap):
    """[(text, kind)] for the division title and a playoff berth. kind is
    clinched / magic / tragic / eliminated / none. Numbers count points
    earned by t plus points not earned by the rival."""
    d, o = _rivals(state, t)
    p, top = state.pts[t], state.max_pts(t)

    # division title
    if st["division"]:
        div = ("WON", "clinched")
    elif not st["div_alive"]:
        div = ("E", "eliminated")
    else:
        leader = snap["division_orders"][state.teams[t]["div"]][0]
        if leader == t:
            div = (str(max(state.max_pts(x) for x in d) - p + 1), "magic")
        else:
            div = (str(top - max(state.pts[x] for x in d) + 1), "tragic")

    # playoff berth
    if st["playoffs"]:
        po = ("IN", "clinched")
    elif st["eliminated"]:
        po = ("E", "eliminated")
    else:
        routes = []
        third = _kth_largest([state.max_pts(x) for x in d], DIVISION_SPOTS)
        if third is not None:
            routes.append(third - p + 1)
        fifth = _kth_largest([state.max_pts(x) for x in d + o], 5)
        if fifth is not None:
            routes.append(fifth - p + 1)
        magic = max(1, min(routes)) if routes else None
        tragic = None
        for k1, k2 in MISS_PATTERNS:
            a = _kth_largest([state.pts[x] for x in d], k1)
            b = _kth_largest([state.pts[x] for x in o], k2) if k2 else None
            if a is None or (k2 and b is None):
                continue
            need = top - a + 1
            if k2:
                need = max(need, top - b + 1)
            tragic = need if tragic is None else min(tragic, need)
        if tragic is not None:
            tragic = max(1, tragic)
        if magic is not None and (tragic is None or magic <= tragic):
            po = (str(magic), "magic")
        elif tragic is not None:
            po = (str(tragic), "tragic")
        else:
            po = ("-", "none")
    return div, po


# ----------------------------------------------------------- scenarios ----

TARGETS = {
    "presidents": ("Presidents' Trophy", True),
    "conference": ("Conference Title", True),
    "division": ("Division Title", True),
    "playoffs": ("Playoff Berth", True),
    "eliminated": ("Eliminated", False),
}

# condition sets that read as plain English, from the home side
PHRASABLE = [
    frozenset(["HR", "HO"]), frozenset(["AR", "AO"]),
    frozenset(["HR"]), frozenset(["AR"]),
    frozenset(["HR", "HO", "AO"]), frozenset(["AR", "AO", "HO"]),
    frozenset(["HO", "AO"]), frozenset(["HO"]), frozenset(["AO"]),
]
ALL = frozenset(OUTCOMES)
MAX_SCENARIO_GAMES = 7


def _target_met(state, t, target):
    if target == "presidents":
        return clinched_first(state, t, list(state.teams))
    if target == "conference":
        return clinched_first(state, t, state.conf_teams(state.teams[t]["conf"]))
    if target == "division":
        return clinched_first(state, t, state.div_teams(state.teams[t]["div"]))
    if target == "playoffs":
        return surely_qualifies(state, t)
    return not can_qualify(state, t)


def _scope(state, t, target):
    if target == "presidents":
        return set(state.teams)
    if target == "division":
        return set(state.div_teams(state.teams[t]["div"]))
    return set(state.conf_teams(state.teams[t]["conf"]))


def tonight_scenario(teams, games, recs, base_state, t, target, tonight):
    """Ways t clinches `target` (or is eliminated) on tonight's results.
    Returns {"games": [ids], "cases": [{idx: set(outcomes)}], "success":
    [outcome tuples]} or None."""
    scope = _scope(base_state, t, target)
    p, top = base_state.pts[t], base_state.max_pts(t)
    clinch = TARGETS[target][1]

    def relevant(x):
        # teams already settled against t can't change the answer
        if x == t:
            return True
        if x not in scope:
            return False
        if clinch:
            return base_state.max_pts(x) >= p
        return base_state.pts[x] <= top
    cand = [g for g in tonight if relevant(g["home"]) or relevant(g["away"])]
    if not cand:
        return None
    cand.sort(key=lambda g: (t not in (g["home"], g["away"]), -max(base_state.pts[g["home"]], base_state.pts[g["away"]])))
    cand = cand[:MAX_SCENARIO_GAMES]
    ids = [g["id"] for g in cand]

    cache = {}

    def check(combo):
        st = base_state.branch(dict(zip(ids, combo)))
        st.tie_budget = SCENARIO_TIE_BUDGET
        key = tuple(sorted((x, st.pts[x], st.rw[x], st.row_hi[x], st.w[x]) for x in scope))
        if key not in cache:
            cache[key] = _target_met(st, t, target)
        return cache[key]

    success = []
    combos = list(itertools.product(OUTCOMES, repeat=len(cand)))
    if not any(check(c) for c in _probe_combos(cand, t, clinch)):
        return None
    for c in combos:
        if check(c):
            success.append(c)
    if not success or len(success) == len(combos):
        return None
    return {"games": ids, "cases": cover_cases(success, len(cand)), "success": success}


def _probe_combos(cand, t, clinch):
    """A few extreme branches: if none of them works, nothing will."""
    probes = []
    for other_pick in ("HR", "AR", "HO", "AO"):
        combo = []
        for g in cand:
            if g["home"] == t:
                combo.append("HR" if clinch else "AR")
            elif g["away"] == t:
                combo.append("AR" if clinch else "HR")
            else:
                combo.append(other_pick)
        probes.append(tuple(combo))
    return probes


def cover_cases(success, n):
    """Minimal readable conditions whose every branch is in `success`."""
    succ = set(success)
    cubes = []
    covered = set()
    # grow a case from each branch not yet covered, widest options first
    for s in sorted(success, key=lambda c: c.count("HO") + c.count("AO")):
        if s in covered:
            continue
        cube = [frozenset([v]) for v in s]
        for i in range(n):
            for opt in [ALL] + PHRASABLE:
                if s[i] not in opt or len(opt) <= len(cube[i]):
                    continue
                trial = cube[:i] + [opt] + cube[i + 1:]
                if all(c in succ for c in itertools.product(*trial)):
                    cube = trial
                    break
        cubes.append(tuple(cube))
        covered |= set(itertools.product(*cube))
    # drop cases inside a bigger one, then keep a cover
    cubes = [c for c in set(cubes) if not any(o != c and all(c[i] <= o[i] for i in range(n)) for o in cubes)]
    cubes.sort(key=lambda c: -sum(len(x) for x in c))
    chosen, covered = [], set()
    for c in cubes:
        pts = set(itertools.product(*c))
        if pts - covered:
            chosen.append(c)
            covered |= pts
        if covered >= succ:
            break
    return [{i: set(c[i]) for i in range(n) if c[i] != ALL} for c in chosen]


def outcome_probs(recs, g):
    """Rough chances of HR/HO/AO/AR from points percentage, with a small
    home edge and about 23% of games reaching overtime."""
    ph, pa = recs.pct(g["home"]) or 0.5, recs.pct(g["away"]) or 0.5
    odds = (ph / max(1e-6, 1 - ph)) / (pa / max(1e-6, 1 - pa)) * 1.12
    home = odds / (1 + odds)
    ot = 0.23
    ot_home = 0.5 + (home - 0.5) / 2
    return {"HR": (1 - ot) * home, "HO": ot * ot_home, "AO": ot * (1 - ot_home), "AR": (1 - ot) * (1 - home)}


def scenario_probability(ids, success, probs):
    total = 0.0
    for combo in success:
        p = 1.0
        for gid, o in zip(ids, combo):
            p *= probs[gid][o]
        total += p
    return total


def eastern_today():
    return (datetime.now(timezone.utc) - timedelta(hours=5)).date().isoformat()
