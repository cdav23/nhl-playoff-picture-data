#!/usr/bin/env python3
"""Ratings, game odds and the season + playoff simulation for the NHL
predictor. Settings come from walk-forward tests on 2025-26 (tools/):
teams are rated on expected goals plus only 15% of the actual-goals gap
(goaltending and finishing regressed, the HockeyStats idea), a team on the
second night of a back-to-back loses 0.3 goals of expected margin, and
last season carries over at 30% as a starting point. Standings use
nhl-playoff-web's records and official tiebreakers."""

import math
import random
from collections import Counter, defaultdict

from nhl_data import NE

K_GOALS = 0.15        # share of the goals-minus-expected-goals gap that counts
RIDGE = 10.0          # games' worth of pull toward the starting rating
CARRY = 0.3           # share of last season's rating to start from
B2B = 0.3             # goals of expected margin lost on the second night of a back-to-back
HOME_PRIOR = 0.15     # goals; steadies the home edge early in the season
HOME_PRIOR_GAMES = 200
RATING_SD = 0.15      # goals per game: how far a team's true strength may differ from its rating, per simulated season
DEFAULT_MU = 3.0      # regulation goals per team per game until the season has its own average
SHOOTOUT_SHARE = 0.38 # of games past regulation (2025-26)
DRAWS = 3             # uniforms per game slot: result, overtime winner, shootout
POS_LABELS = ["1", "2", "3", "WC1", "WC2"]

# ---------- game odds ----------

def poisson(lam, kmax=14):
    out, p = [], math.exp(-lam)
    for k in range(kmax + 1):
        out.append(p)
        p *= lam / (k + 1)
    return out


def three_way(d, mu, frac=1.0, lead=0):
    """(home wins in regulation, tied after regulation, away wins in
    regulation) with Poisson scoring averaging mu goals per team per game,
    home margin d; frac = share of regulation left, lead = home lead now."""
    lh, la = max(0.05, (mu + d / 2) * frac), max(0.05, (mu - d / 2) * frac)
    ph, pa = poisson(lh), poisson(la)
    hw = tie = 0.0
    for i, x in enumerate(ph):
        for j, y in enumerate(pa):
            m = lead + i - j
            if m > 0:
                hw += x * y
            elif m == 0:
                tie += x * y
    return hw, tie, max(0.0, 1.0 - hw - tie)


class Odds:
    """Lookup tables over the expected home margin, so the simulation never
    redoes the Poisson sums."""

    def __init__(self, mu):
        self.mu = mu
        self.step = 0.02
        self.lo = -4.0
        self.table = [three_way(self.lo + i * self.step, mu) for i in range(int(8.0 / self.step) + 1)]
        self.last = len(self.table) - 1

    def at(self, d):
        i = int((d - self.lo) / self.step + 0.5)
        return self.table[0 if i < 0 else (self.last if i > self.last else i)]

    def win_prob(self, d):
        hw, tie, _ = self.at(d)
        return hw + tie * 0.5

    def playoff_prob(self, d):
        """Playoff overtime is sudden death until someone scores."""
        hw, tie, _ = self.at(d)
        lh, la = self.mu + d / 2, self.mu - d / 2
        return hw + tie * lh / (lh + la)

    def margin_for(self, p):
        """The home margin whose win chance is p (for betting lines)."""
        lo, hi = -4.0, 4.0
        for _ in range(30):
            mid = (lo + hi) / 2
            if self.win_prob(mid) < p:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2


def remaining_fraction(period, clock):
    try:
        m, s = (clock or "20:00").split(":")
        left = int(m) * 60 + int(s)
    except Exception:
        left = 0
    period = period or 1
    if period > 3:
        return 0.0
    return max(0.0, ((3 - period) * 1200 + left) / 3600.0)

# ---------- ratings ----------

def reg_score(g):
    """Regulation score: a game past regulation was tied after 60 minutes."""
    hs, as_ = g["home_score"] or 0, g["away_score"] or 0
    if (g.get("last") or "REG") != "REG":
        hs = as_ = min(hs, as_)
    return hs, as_


def fit(games, teams, mp, prior, iters=40):
    """Net rating (goals per game vs an average team) and home edge. Each
    game's margin is its regulation goal margin plus (1 - K_GOALS) x the
    difference in the two teams' season "expected goal margin minus goal
    margin" per game (MoneyPuck), pulled toward `prior` by RIDGE games."""
    c = {}
    for t in teams:
        m = mp.get(t)
        c[t] = ((m["xgf"] - m["xga"]) - (m["gf"] - m["ga"])) / m["gp"] if m and m["gp"] else 0.0
    by = defaultdict(list)
    for g in games:
        if not g["completed"]:
            continue
        hs, as_ = reg_score(g)
        mg = (hs - as_) + (1 - K_GOALS) * (c[g["home"]] - c[g["away"]])
        by[g["home"]].append((g["away"], mg, 1.0))
        by[g["away"]].append((g["home"], -mg, -1.0))
    r = {t: prior.get(t, 0.0) for t in teams}
    home = HOME_PRIOR
    for _ in range(iters):
        for t in teams:
            gl = by.get(t, [])
            r[t] = (sum(m + r[o] - hf * home for o, m, hf in gl) + RIDGE * prior.get(t, 0.0)) / (len(gl) + RIDGE)
        num, den = HOME_PRIOR * HOME_PRIOR_GAMES, HOME_PRIOR_GAMES
        for t, gl in by.items():
            for o, m, hf in gl:
                if hf > 0:
                    num += m - (r[t] - r[o])
                    den += 1
        home = num / den
        mean = sum(r.values()) / len(r)
        r = {t: v - mean for t, v in r.items()}
    return r, home


def league_mu(games):
    goals = [x for g in games if g["completed"] for x in reg_score(g)]
    # Early on, lean on the usual level.
    return (sum(goals) + DEFAULT_MU * 200) / (len(goals) + 200)

# ---------- simulated standings ----------

def copy_records(base):
    r = NE.Records.__new__(NE.Records)
    r.teams = base.teams
    r.done = None
    r.done_ids = None
    r.rec = {t: defaultdict(int, v) for t, v in base.rec.items()}
    r.mutual = defaultdict(list, {k: list(v) for k, v in base.mutual.items()})
    return r


def result_forms(g):
    """Everything add_result needs for each way a game can end, built once:
    {outcome: (winner, loser, in regulation, typical-score game record)}.
    Scores are typical ones (3-1 in regulation, 3-2 past it): only the
    goal-differential tiebreakers read them."""
    forms = {}
    for o in ("HR", "HO", "HOS", "AO", "AOS", "AR"):
        home_won = o[0] == "H"
        reg = o in ("HR", "AR")
        ws, ls = (3, 1) if reg else (3, 2)
        w, l = (g["home"], g["away"]) if home_won else (g["away"], g["home"])
        forms[o] = (w, l, reg, ws, ls, {"id": g["id"], "home": g["home"], "away": g["away"], "start": g.get("start"),
                                        "last": "REG" if reg else ("SO" if o.endswith("S") else "OT"),
                                        "home_score": ws if home_won else ls, "away_score": ls if home_won else ws})
    return tuple(sorted((g["home"], g["away"]))), forms


def add_result(recs, pair, form):
    """Record one simulated result (outcome HR / HO / AO / AR, a trailing S
    = decided in the shootout) the way nhl_engine.Records counts a real one."""
    w, l, reg, ws, ls, sim_g = form
    rw, rl = recs.rec[w], recs.rec[l]
    rw["gp"] += 1
    rl["gp"] += 1
    rw["w"] += 1
    rw["pts"] += 2
    if reg:
        rw["rw"] += 1
        rw["row"] += 1
        rl["l"] += 1
    else:
        rl["otl"] += 1
        rl["pts"] += 1
        if sim_g["last"] == "OT":
            rw["row"] += 1
    rw["gf"] += ws
    rw["ga"] += ls
    rl["gf"] += ls
    rl["ga"] += ws
    recs.mutual[pair].append(sim_g)

# ---------- simulation ----------

class Season:
    def __init__(self, teams, games, ratings, home_edge, mu, lines, live, b2b):
        """lines: {game id: home win chance from the betting market};
        live: {game id: (period, clock, home lead)}; b2b: {game id: (home on
        a back-to-back, away on one)}."""
        self.teams = teams
        self.r = ratings
        self.home = home_edge
        self.odds = Odds(mu)
        self.base = NE.Records(teams, games)
        self.left = [g for g in games if not g["completed"]]
        self.margin = {}
        self.fixed = {}   # game id -> (P home reg win, P tie, P away reg win) that the random strength shifts don't move
        for g in self.left:
            hb, ab = b2b.get(g["id"], (False, False))
            d = ratings[g["home"]] - ratings[g["away"]] + home_edge - B2B * hb + B2B * ab
            if g["id"] in lines:
                d = self.odds.margin_for(lines[g["id"]])
                self.fixed[g["id"]] = self.odds.at(d)
            self.margin[g["id"]] = d
            if g["id"] in live:
                period, clock, lead = live[g["id"]]
                frac = remaining_fraction(period, clock)
                if period and period > 3:
                    # In overtime or the shootout the game is a near coin flip.
                    self.fixed[g["id"]] = (0.0, 1.0, 0.0) if lead == 0 else ((1.0, 0.0, 0.0) if lead > 0 else (0.0, 0.0, 1.0))
                else:
                    self.fixed[g["id"]] = three_way(d * frac, self.odds.mu, frac, lead)
        self.p = {g["id"]: self._p_home(g["id"]) for g in self.left}
        self.forms = {g["id"]: result_forms(g) for g in self.left}
        # Fixed random slots: every game of the season owns DRAWS uniforms at
        # its place in the game stream (date, then id), so a game finishing or
        # starting never moves another game's draws.
        order = sorted(games, key=lambda g: (g["date"] or "", str(g["id"])))
        self.slot = {g["id"]: i for i, g in enumerate(order)}

    def _p_home(self, gid):
        hw, tie, _ = self.fixed.get(gid) or self.odds.at(self.margin[gid])
        return hw + tie * 0.5

    def play(self, g, shift, rng):
        three = self.fixed.get(g["id"])
        if three is None:
            three = self.odds.at(self.margin[g["id"]] + shift[g["home"]] - shift[g["away"]])
        hw, tie, _ = three
        x = rng.random()
        if x < hw:
            return "HR"
        if x < hw + tie:
            so = "S" if rng.random() < SHOOTOUT_SHARE else ""
            return ("HO" if rng.random() < 0.5 else "AO") + so
        return "AR"

    def play_all(self, recs, shift, rng):
        """Play and record every remaining game once (the hot loop: the same
        steps as play() and add_result(), inlined). Returns {game id: outcome}."""
        if not hasattr(self, "_plan"):
            self._plan, prev = [], -1
            for g in sorted(self.left, key=lambda g: self.slot[g["id"]]):
                s = self.slot[g["id"]]
                self._plan.append((g["id"], self.fixed.get(g["id"]), self.margin[g["id"]], g["home"], g["away"],
                                   self.forms[g["id"]][0], self.forms[g["id"]][1], 32 * 2 * DRAWS * (s - prev - 1)))
                prev = s
        table, lo, inv, last = self.odds.table, self.odds.lo, 1.0 / self.odds.step, self.odds.last
        rand, skip_bits = rng.random, rng.getrandbits
        rec, mutual = recs.rec, recs.mutual
        out = {}
        for gid, fixed, margin, h, a, pair, forms, skip in self._plan:
            if skip:
                skip_bits(skip)
            if fixed is None:
                i = int((margin + shift[h] - shift[a] - lo) * inv + 0.5)
                hw, tie, _ = table[0 if i < 0 else (last if i > last else i)]
            else:
                hw, tie, _ = fixed
            x, y, z = rand(), rand(), rand()
            if x < hw:
                o = "HR"
            elif x < hw + tie:
                o = ("HO" if y < 0.5 else "AO") + ("S" if z < SHOOTOUT_SHARE else "")
            else:
                o = "AR"
            out[gid] = o
            w, l, reg, ws, ls, sim_g = forms[o]
            rw, rl = rec[w], rec[l]
            rw["gp"] += 1
            rl["gp"] += 1
            rw["w"] += 1
            rw["pts"] += 2
            if reg:
                rw["rw"] += 1
                rw["row"] += 1
                rl["l"] += 1
            else:
                rl["otl"] += 1
                rl["pts"] += 1
                if sim_g["last"] == "OT":
                    rw["row"] += 1
            rw["gf"] += ws
            rw["ga"] += ls
            rl["gf"] += ls
            rl["ga"] += ws
            mutual[pair].append(sim_g)
        return out

    def series(self, hi, lo, shift, rng):
        """Best of seven; the higher seed hosts games 1, 2, 5 and 7."""
        d_hi = self.r[hi] + shift[hi] - self.r[lo] - shift[lo] + self.home
        d_lo = self.r[lo] + shift[lo] - self.r[hi] - shift[hi] + self.home
        p_home_hi, p_home_lo = self.odds.playoff_prob(d_hi), 1.0 - self.odds.playoff_prob(d_lo)
        wins_hi = wins_lo = 0
        for game in range(7):
            p = p_home_hi if game in (0, 1, 4, 6) else p_home_lo
            if rng.random() < p:
                wins_hi += 1
            else:
                wins_lo += 1
            if wins_hi == 4:
                return hi
            if wins_lo == 4:
                return lo

    def run_playoffs(self, snap, recs, shift, rng):
        """Bracket from the standings: no re-seeding. Home ice to the club
        with more points (league order breaks ties)."""
        order = {t: i for i, t in enumerate(snap["league"])}
        better = lambda a, b: (a, b) if order[a] < order[b] else (b, a)
        champs = {}
        for conf in NE.CONFERENCES:
            sides = []
            for _div, pairs in snap["conf"][conf]["pairs"]:
                w = [self.series(*better(a, b), shift, rng) for a, b in pairs]
                sides.append(self.series(*better(w[0], w[1]), shift, rng))
            champs[conf] = self.series(*better(sides[0], sides[1]), shift, rng)
        cup = self.series(*better(champs["E"], champs["W"]), shift, rng)
        return champs, cup

    def run(self, n=4000, seed=7, watch=()):
        """watch: ids of tonight's unfinished games; for each, playoff and
        division-title odds are also counted separately by result."""
        master = random.Random(seed)
        teams = self.teams
        make, div1, pres, conf_champ, cup, pts, top = Counter(), Counter(), Counter(), Counter(), Counter(), Counter(), Counter()
        pos = defaultdict(Counter)
        watch = [gid for gid in watch if gid in self.margin]
        cond = {gid: ({True: Counter(), False: Counter()}, {True: Counter(), False: Counter()}, Counter()) for gid in watch}
        for _ in range(n):
            trng, grng, prng = (random.Random(master.getrandbits(64)) for _ in range(3))
            shift = {t: trng.gauss(0.0, RATING_SD) for t in sorted(teams)}    # fixed order: draws must not follow the standings order
            recs = copy_records(self.base)
            outcomes = self.play_all(recs, shift, grng)
            snap = NE.snapshot(recs, teams)
            field, leaders = set(), set()
            for conf in NE.CONFERENCES:
                c = snap["conf"][conf]
                if c["leaders"]:
                    top[c["leaders"][0]] += 1
                for t, lab in c["labels"].items():
                    field.add(t)
                    make[t] += 1
                    key = lab if lab.startswith("WC") else lab[-1]
                    pos[t][key] += 1
                    if lab.endswith("1") and not lab.startswith("WC"):
                        div1[t] += 1
                        leaders.add(t)
            pres[snap["league"][0]] += 1
            for t in teams:
                pts[t] += recs.pts(t)
            champs, winner = self.run_playoffs(snap, recs, shift, prng)
            for t in champs.values():
                conf_champ[t] += 1
            cup[winner] += 1
            for gid, (by_result, div_result, n_result) in cond.items():
                hw = outcomes[gid][0] == "H"
                n_result[hw] += 1
                by_result[hw].update(field)
                div_result[hw].update(leaders)
        pct = lambda c: {t: 100.0 * c.get(t, 0) / n for t in teams}
        swing = {}
        for gid, (by_result, div_result, n_result) in cond.items():
            nh, na = n_result[True], n_result[False]
            share = lambda c, k: {t: 100.0 * c.get(t, 0) / k for t in teams} if k else {}
            swing[gid] = {"home_win_pct": 100.0 * nh / n, "n_home": nh, "n_away": na,
                          "if_home": share(by_result[True], nh), "if_away": share(by_result[False], na),
                          "div_if_home": share(div_result[True], nh), "div_if_away": share(div_result[False], na)}
        return {"n": n, "make": pct(make), "div": pct(div1), "pres": pct(pres), "conf": pct(conf_champ), "cup": pct(cup),
                "top": pct(top),
                "avg_pts": {t: pts[t] / n for t in teams},
                "pos": {t: {k: 100.0 * v / n for k, v in pos[t].items()} for t in teams}, "swing": swing}
