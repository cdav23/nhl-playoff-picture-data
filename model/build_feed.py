#!/usr/bin/env python3
"""NHL playoff odds + tonight's clinch/elimination scenarios, as one feed.

Odds come from simulating the rest of the season 10,000 times. Each remaining
game has its own fixed random numbers and each team its own strength draw, so
one result only moves the sims that game touches. A game in progress uses a
live chance from its score, period and clock. Scenarios come from the
nhl-playoff-web exact engine, worked out from the morning's standings and
checked off as games finish.

  python build_feed.py [--force] [--day YYYY-MM-DD --season 20252026] [--moment FILE] [--out FILE]

Each run first checks the NHL scoreboard and does the full build only when a
game is live, a game changed state since the last run, or the day's first
build after 6 AM Eastern hasn't happened yet (--force always builds).

--day replays a past date: games on or after it are treated as unplayed.
--moment is a JSON list of {"id", "state": LIVE|FINAL, "hs", "as", "period",
"clock", "last"} applied to that day's games (for mockups of a live night).
"""

import argparse
import json
import time
import math
import pickle
import random
import sys
from array import array
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist

HERE = Path(__file__).resolve().parent
WEB = HERE / "nhl-playoff-web"
STATE = HERE / "state"
FEED = HERE.parent / "feed" / "feed.json"
MORNING_HOUR = 6
sys.path.insert(0, str(WEB))
import nhl_engine as E  # noqa: E402
import server as PW  # noqa: E402

CACHE = HERE / "cache"
SIMS = 10000
SEED = 2027
OT_SHARE = 0.23          # games reaching overtime
HOME_EDGE = 0.11         # log-odds
PRIOR_GAMES = 30         # .500 games mixed into each record
SEASON_SD = 0.18         # spread of each team's true strength (log-odds)
GOALS_PER_TEAM = 3.0
ND = NormalDist()


def load_games(season, day):
    CACHE.mkdir(exist_ok=True)
    f = CACHE / f"{season}_{day}.pkl"
    if f.exists():
        return pickle.loads(f.read_bytes())
    teams = E.fetch_teams(day)
    games = E.fetch_schedule(teams, season)
    f.write_bytes(pickle.dumps((teams, games)))
    return teams, games


def blank(g):
    return {**g, "state": "FUT", "completed": False, "live": False, "home_score": None,
            "away_score": None, "last": None}


def strengths(recs, teams):
    out = {}
    for t in teams:
        gp = recs.get(t, "gp")
        # points pace above the league's ~.555, shrunk toward average
        pace = recs.pts(t) / (2 * gp) if gp else 0.555
        p = 0.5 + (pace - 0.555) * gp / (gp + PRIOR_GAMES)
        p = min(max(p, 0.25), 0.75)
        out[t] = math.log(p / (1 - p))
    return out


def outcome_split(p_home):
    ot_home = 0.5 + (p_home - 0.5) / 2
    return [(1 - OT_SHARE) * p_home, OT_SHARE * ot_home, OT_SHARE * (1 - ot_home), (1 - OT_SHARE) * (1 - p_home)]


def poisson(lam, k):
    return math.exp(-lam) * lam ** k / math.factorial(k)


def live_split(g, s):
    """HR/HO/AO/AR chances for a game in progress, from the score, the time
    left and the pregame strengths (goals as Poisson)."""
    p_pre = 1 / (1 + math.exp(-(s[g["home"]] - s[g["away"]] + HOME_EDGE)))
    m = 2.4 * ND.inv_cdf(min(max(p_pre, 0.01), 0.99)) * 0.45
    period, clock = g.get("period") or 1, g.get("clock") or "20:00"
    mm, ss = (int(x) for x in clock.split(":"))
    left = max(0.0, (3 - min(period, 3)) * 20 + mm + ss / 60) / 60 if period <= 3 else 0.0
    lead = (g["home_score"] or 0) - (g["away_score"] or 0)
    if period > 3:   # overtime/shootout under way
        return [0, 0.5 + (p_pre - 0.5) / 2, 0.5 - (p_pre - 0.5) / 2, 0]
    lh = (GOALS_PER_TEAM + m / 2) * left
    la = (GOALS_PER_TEAM - m / 2) * left
    win = tie = 0.0
    for i in range(12):
        pi = poisson(lh, i)
        for j in range(12):
            pj = pi * poisson(la, j)
            d = lead + i - j
            if d > 0:
                win += pj
            elif d == 0:
                tie += pj
    lose = max(0.0, 1 - win - tie)
    ot_home = 0.5 + (p_pre - 0.5) / 2
    return [win, tie * ot_home, tie * (1 - ot_home), lose]


def stream(tag, k):
    r = random.Random(f"{SEED}:{tag}")
    return array("d", (r.random() for _ in range(k)))


def simulate(teams, games, recs, fixed):
    """Season sims. Returns counts plus each sim's outcome index for every
    game in `track` (tonight's games), for the if-win/if-loss odds."""
    left = [g for g in games if not g["completed"]]
    s = strengths(recs, teams)
    slots = {g["id"]: stream("g" + str(g["id"]), SIMS) for g in left}
    shifts = {}
    for t in teams:
        r = random.Random(f"{SEED}:t{t}")
        shifts[t] = array("d", (r.gauss(0, SEASON_SD) for _ in range(SIMS)))
    tieb = {t: stream("tb" + t, SIMS) for t in teams}
    base = {t: (recs.pts(t), recs.get(t, "rw"), recs.get(t, "row"), recs.get(t, "w")) for t in teams}
    confs = {c: [t for t in teams if teams[t]["conf"] == c] for c in E.CONFERENCES}
    divs = {d: [t for t in teams if teams[t]["div"] == d] for d in E.DIVISIONS}
    labels = ["1", "2", "3", "WC1", "WC2"]
    cnt = {t: {"mk": 0, "dv": 0, "one": 0, "pres": 0, **{k: 0 for k in labels}} for t in teams}
    made = {t: bytearray(SIMS) for t in teams}
    picks = {g["id"]: bytearray(SIMS) for g in left}
    order = [(g["id"], g["home"], g["away"], fixed.get(g["id"])) for g in left]
    for i in range(SIMS):
        pts = {t: base[t][0] for t in teams}
        rw = {t: base[t][1] for t in teams}
        row = {t: base[t][2] for t in teams}
        sh = {t: shifts[t][i] for t in teams}
        for gid, h, a, fx in order:
            if fx is None:
                p = 1 / (1 + math.exp(-(s[h] + sh[h] - s[a] - sh[a] + HOME_EDGE)))
                sp = outcome_split(p)
            else:
                sp = fx
            u = slots[gid][i]
            if u < sp[0]:
                k = 0
                pts[h] += 2; rw[h] += 1; row[h] += 1
            elif u < sp[0] + sp[1]:
                k = 1
                pts[h] += 2; pts[a] += 1; row[h] += 1
            elif u < sp[0] + sp[1] + sp[2]:
                k = 2
                pts[a] += 2; pts[h] += 1; row[a] += 1
            else:
                k = 3
                pts[a] += 2; rw[a] += 1; row[a] += 1
            picks[gid][i] = k

        def key(t):
            return (pts[t], rw[t], row[t], tieb[t][i])
        lead_all = []
        for c, members in confs.items():
            tops = []
            winners = []
            for d in [d for d in divs if E.DIVISIONS[d][0] == c]:
                o = sorted(divs[d], key=key, reverse=True)
                for k in range(3):
                    cnt[o[k]][labels[k]] += 1
                    made[o[k]][i] = 1
                cnt[o[0]]["dv"] += 1
                tops += o[:3]
                winners.append(o[0])
            pool = sorted((t for t in members if t not in tops), key=key, reverse=True)
            for k in range(2):
                cnt[pool[k]][labels[3 + k]] += 1
                made[pool[k]][i] = 1
            best = max(winners, key=key)
            cnt[best]["one"] += 1
            lead_all.append(best)
        cnt[max(lead_all, key=key)]["pres"] += 1
    for t in teams:
        cnt[t]["mk"] = sum(cnt[t][k] for k in labels)
    return cnt, made, picks


def pct(n):
    return round(100.0 * n / SIMS, 1)


def phrase_part(g, outs, subject):
    """Words for one game's condition, from `subject`'s side when it plays."""
    h, a = g["home"], g["away"]
    o = frozenset(outs)
    if subject in (h, a):
        mine_w, mine_rw = ({"HR", "HO"}, {"HR"}) if subject == h else ({"AR", "AO"}, {"AR"})
        mine_pt = mine_w | ({"AO"} if subject == h else {"HO"})
        if o == mine_w:
            return "WIN"
        if o == mine_rw:
            return "REG WIN"
        if o == mine_pt:
            return "GET A PT"
        if o == frozenset(E.OUTCOMES) - mine_w:
            return "LOSS"
        if o == frozenset(E.OUTCOMES) - mine_pt:
            return "REG LOSS"
    table = {
        frozenset({"HR", "HO"}): h + " WIN", frozenset({"AR", "AO"}): a + " WIN",
        frozenset({"HR"}): h + " REG WIN", frozenset({"AR"}): a + " REG WIN",
        frozenset({"HR", "HO", "AO"}): h + " GETS PT", frozenset({"AR", "AO", "HO"}): a + " GETS PT",
        frozenset({"HO", "AO"}): h + "-" + a + " TO OT", frozenset({"HO"}): h + " OT WIN", frozenset({"AO"}): a + " OT WIN",
    }
    return table.get(o, h + "-" + a)


def part_state(g, outs, code):
    if code is None:
        return ""
    return "met" if code in outs else "fail"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day")
    ap.add_argument("--season")
    ap.add_argument("--moment")
    ap.add_argument("--out", default=str(FEED))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    g = None
    if args.day is None:
        ok, why, g = gate(args.force)
        print("gate:", why)
        if not ok:
            write_state(g)
            print("BUILD=0")
            return
    t0 = time.time()
    build(args)
    if g is not None:
        g["last_full"] = E.eastern_today()
        write_state(g)
    print(f"built in {time.time() - t0:.0f} s")
    print("BUILD=1")


def write_state(g):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "gate.json").write_text(json.dumps(g, indent=1), encoding="utf-8")


def gate(force):
    """(build?, reason, gate state to save)."""
    day = E.eastern_today()
    _, start, end, _ = E.fetch_season_info()
    sb = E.http_json(f"/score/{day}")
    states = {str(x["id"]): x.get("gameState", "FUT") for x in sb.get("games", []) if x.get("gameType") == 2}
    try:
        saved = json.loads((STATE / "gate.json").read_text(encoding="utf-8"))
    except Exception:
        saved = {}
    new = {"states": states, "last_full": saved.get("last_full", "")}
    if force:
        return True, "forced", new
    if not start or not end or day < start or day > end:
        return False, "not regular season", new
    if any(v in ("LIVE", "CRIT") for v in states.values()):
        return True, "game live", new
    old = saved.get("states", {})
    changed = [k for k, v in states.items() if old.get(k) not in (None, v)]
    if changed:
        return True, f"{len(changed)} game(s) changed state", new
    if saved.get("last_full") != day and time.localtime().tm_hour >= MORNING_HOUR:
        return True, "morning build", new
    return False, "nothing new", new


def build(args):

    replay = args.day is not None
    if replay:
        day, season = args.day, args.season
        teams, games = load_games(season, day)
        games = [blank(g) if g["date"] >= day else g for g in games]
    else:
        season, _, _, _ = E.fetch_season_info()
        day = E.eastern_today()
        teams = E.fetch_teams(day)
        games = E.fetch_schedule(teams, season)
        sb = E.fetch_scoreboard(day)
        by = {g["id"]: i for i, g in enumerate(games)}
        for gid, x in sb.items():
            if gid in by:
                games[by[gid]] = {**games[by[gid]], **x["game"], "period": x["period"], "clock": x["clock"]}
    if args.moment:
        by = {g["id"]: i for i, g in enumerate(games)}
        for m in json.loads(Path(args.moment).read_text()):
            g = games[by[m["id"]]]
            fin = m["state"] == "FINAL"
            games[by[m["id"]]] = {**g, "state": "OFF" if fin else "LIVE", "completed": fin, "live": not fin,
                                  "home_score": m["hs"], "away_score": m["as"], "last": m.get("last", "REG"),
                                  "period": m.get("period"), "clock": m.get("clock")}

    tonight = [g for g in games if g["date"] == day]
    started = any(g["completed"] or g["live"] for g in tonight)
    # baseline for UP/DOWN: this morning once tonight's games start, else yesterday morning
    prev_days = sorted({g["date"] for g in games if g["completed"] and g["date"] < day})
    base_day = day if started else (prev_days[-1] if prev_days else day)
    base_games = [blank(g) if g["date"] >= base_day else g for g in games]

    recs = E.Records(teams, games)
    s = strengths(recs, teams)
    fixed = {g["id"]: live_split(g, s) for g in games if g["live"]}
    cnt, made, picks = simulate(teams, games, recs, fixed)
    base_recs = E.Records(teams, base_games)
    base_cnt, _, _ = simulate(teams, base_games, base_recs, {})

    state = E.State(teams, games, recs)
    snap = E.snapshot(recs, teams)
    st = E.statuses(state, snap)

    out = {"v": 1, "updated": time.strftime("%Y-%m-%dT%H:%M%z"), "day": day, "season": season, "n": SIMS, "teams": {}, "games": [], "clinch": []}
    for t, info in teams.items():
        c = cnt[t]
        out["teams"][t] = {
            "conf": info["conf"], "div": info["div"], "nick": info["nick"].upper(),
            "rec": PW.fmt_rec(recs, t), "pts": recs.pts(t), "gp": recs.get(t, "gp"),
            "mk": pct(c["mk"]), "dv": pct(c["dv"]), "one": pct(c["one"]), "pres": pct(c["pres"]),
            "pos": {k: pct(c[k]) for k in ("1", "2", "3", "WC1", "WC2")},
            "pm": pct(base_cnt[t]["mk"]),
            "marks": E.marks_for(st[t]), "div_alive": st[t]["div_alive"] or st[t]["division"],
        }

    # tonight's games: chance and every team's odds by result
    for g in tonight:
        if g["completed"]:
            continue
        gid = g["id"]
        pk = picks[gid]
        hw = [i for i in range(SIMS) if pk[i] <= 1]
        aw = [i for i in range(SIMS) if pk[i] >= 2]
        moves = []
        for t in teams:
            mt = made[t]
            ih = 100.0 * sum(mt[i] for i in hw) / max(1, len(hw))
            ia = 100.0 * sum(mt[i] for i in aw) / max(1, len(aw))
            se = 100.0 * math.sqrt(0.25 / max(1, min(len(hw), len(aw))))
            # a game only matters to its own conference(s); elsewhere any gap is noise
            same = teams[t]["conf"] in (teams[g["home"]]["conf"], teams[g["away"]]["conf"])
            moves.append({"t": t, "now": out["teams"][t]["mk"], "if_h": round(ih, 1), "if_a": round(ia, 1),
                          "solid": same and abs(ih - ia) > 3.5 * se})
        moves.sort(key=lambda m: -abs(m["if_h"] - m["if_a"]))
        sp = fixed.get(gid) or outcome_split(1 / (1 + math.exp(-(s[g["home"]] - s[g["away"]] + HOME_EDGE))))
        out["games"].append({"id": gid, "home": g["home"], "away": g["away"], "start": g["start"],
                             "live": g["live"], "p_home": round(100 * (sp[0] + sp[1]), 1), "moves": moves[:8]})
        for side, other, home in ((g["home"], g["away"], True), (g["away"], g["home"], False)):
            m = next(x for x in moves if x["t"] == side) if any(x["t"] == side for x in moves) else None
            if m is None:
                mt = made[side]
                ih = 100.0 * sum(mt[i] for i in hw) / max(1, len(hw))
                ia = 100.0 * sum(mt[i] for i in aw) / max(1, len(aw))
            else:
                ih, ia = m["if_h"], m["if_a"]
            out["teams"][side]["nx"] = {"opp": other, "home": home, "start": g["start"], "live": g["live"],
                                        "if_w": round(ih if home else ia, 1), "if_l": round(ia if home else ih, 1)}
    for t in teams:
        if "nx" in out["teams"][t]:
            continue
        up = [g for g in games if not g["completed"] and t in (g["home"], g["away"])]
        if up:
            g = min(up, key=lambda g: g["start"])
            out["teams"][t]["nx"] = {"opp": g["away"] if g["home"] == t else g["home"], "home": g["home"] == t,
                                     "start": g["start"], "live": g["live"], "if_w": None, "if_l": None}

    # tonight's scenarios, from the morning's standings, checked off live
    items = PW._work_out_scenarios(teams, [dict(g) for g in games], day)
    by_id = {g["id"]: g for g in games}
    for it in items:
        probs = {}
        for gid in it["games"]:
            g = by_id[gid]
            code = PW.outcome_code(g)
            if code:
                probs[gid] = {o: 1.0 if o == code else 0.0 for o in E.OUTCOMES}
            else:
                sp = fixed.get(gid) or outcome_split(1 / (1 + math.exp(-(s[g["home"]] - s[g["away"]] + HOME_EDGE))))
                probs[gid] = dict(zip(E.OUTCOMES, sp))
        chance = E.scenario_probability(it["games"], it["success"], probs)
        x = it["team"]
        ways, segs_all = [], []
        for case in it["cases"]:
            parts = []
            for i, outs in sorted(case.items(), key=lambda kv: x not in (by_id[it["games"][kv[0]]]["home"], by_id[it["games"][kv[0]]]["away"])):
                g = by_id[it["games"][i]]
                parts.append((phrase_part(g, outs, x), part_state(g, outs, PW.outcome_code(g))))
            txt = " + ".join(p for p, _ in parts)
            if txt and txt not in ways:
                ways.append(txt)
                segs = []
                for k, (p, stt) in enumerate(parts):
                    if k:
                        segs.append([" + ", ""])
                    segs.append([p, stt])
                segs_all.append(segs)
        done = chance >= 0.9999
        target = {"presidents": "pres", "conference": "one"}.get(it["target"], it["target"])
        out["clinch"].append({"team": x, "target": target, "chance": round(100 * chance, 1),
                              "status": "done" if done else ("failed" if chance <= 1e-9 else "live"),
                              "ways": ways, "n_ways": len(ways), "segs": segs_all[0] if segs_all else []})
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"{day}: {len(out['games'])} games, {len(out['clinch'])} scenarios -> {args.out} ({Path(args.out).stat().st_size // 1024} KB)")


if __name__ == "__main__":
    import softfail
    softfail.run(main, keep=[STATE], marker=STATE / "source_down.json")
