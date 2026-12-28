#!/usr/bin/env python3
"""NHL playoff odds + tonight's clinch/elimination scenarios, as one feed.

Odds come from the NHL '26 Playoff Predictor model (nhl-predictor/): the
same ratings, betting lines, back-to-backs and season simulation as the web
app, so the device and the web page show the same numbers. Every game has
its own fixed random slot, so one result only moves the teams it touches.
Scenarios come from the nhl-playoff-web exact engine, worked out from the
morning's standings and checked off as games finish.

  python build_feed.py [--force] [--out FILE]

Each run first checks the NHL scoreboard and does the full build only when a
game is live, a game changed state since the last run, or the day's first
build after 6 AM Eastern hasn't happened yet (--force always builds).

Each build also publishes the predictor's full view (view_nhl.json.gz, packed
by viewcodec), its Track Record log (picks.json) and status.json beside the
feed, which the NHL '26 web app shows instead of simulating on its own PC.
"""

import argparse
import hashlib
import importlib.util
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB = HERE / "nhl-playoff-web"
STATE = HERE / "state"
FEED = HERE.parent / "feed" / "feed.json"
MORNING_HOUR = 6
sys.path.insert(0, str(WEB))
import nhl_engine as E  # noqa: E402
import server as PW  # noqa: E402


def load(name, folder, mod):
    """A module from another folder under its own name (two folders have a server.py)."""
    path = str(HERE / folder)
    sys.path.insert(0, path)
    spec = importlib.util.spec_from_file_location(name, path + "/" + mod)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    sys.path.pop(0)
    return m


def pct(x):
    return round(x, 2)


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
    ap.add_argument("--out", default=str(FEED))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    ok, why, g = gate(args.force)
    print("gate:", why)
    if not ok:
        write_state(g)
        print("BUILD=0")
        return
    t0, hour, day = time.time(), time.localtime().tm_hour, E.eastern_today()
    build(args)
    # only a build started after the morning hour counts as the morning build
    if hour >= MORNING_HOUR:
        g["last_full"] = day
    write_state(g)
    print(f"built in {time.time() - t0:.0f} s")
    print("BUILD=1")


def write_state(g):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "gate.json").write_text(json.dumps(g, indent=1), encoding="utf-8")


def input_key(day, season):
    """Fingerprint of the inputs that change between games (betting lines,
    MoneyPuck), the same ones the web app rebuilds on. None if a source is down,
    so an outage never forces a build without it."""
    try:
        D = load("np_gate", "nhl-predictor", "server.py").D
        data = {"lines": sorted(D.fetch_lines(day, E.fetch_teams(day)).items()), "mp": D.fetch_moneypuck(int(str(season)[:4]))}
    except Exception as e:
        print("input check skipped:", e)
        return None
    return hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def gate(force):
    """(build?, reason, gate state to save)."""
    day = E.eastern_today()
    season, start, end, _ = E.fetch_season_info()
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
    key = input_key(day, season)
    new["inputs"] = key or saved.get("inputs")
    if any(v in ("LIVE", "CRIT") for v in states.values()):
        return True, "game live", new
    old = saved.get("states", {})
    changed = [k for k, v in states.items() if old.get(k) not in (None, v)]
    if changed:
        return True, f"{len(changed)} game(s) changed state", new
    if saved.get("last_full") != day and time.localtime().tm_hour >= MORNING_HOUR:
        return True, "morning build", new
    if key and saved.get("inputs") and key != saved["inputs"]:
        return True, "lines or MoneyPuck changed", new
    return False, "nothing new", new


def build(args):
    NP = load("np_server", "nhl-predictor", "server.py")
    S, D = NP.S, NP.D
    # the same inputs the web app gathers (server.poll_loop)
    season, *_ = E.fetch_season_info()
    day = E.eastern_today()
    teams = E.fetch_teams(day)
    prev = str(int(str(season)[:4]) - 1) + str(season)[:4]
    prev_games = [g for g in E.fetch_schedule(teams, prev) if g["completed"]]
    prev_r, _ = S.fit(prev_games, teams, D.fetch_moneypuck(int(prev[:4])), {})
    src = {"season": season, "teams": teams, "today": day,
           "prior": {t: S.CARRY * prev_r.get(t, 0.0) for t in teams}}
    src["games"] = E.fetch_schedule(teams, season)
    src["live"] = NP.merge_live(src["games"], E.fetch_scoreboard(day))
    src["lines"] = D.fetch_lines(day, teams)
    src["mp"] = D.fetch_moneypuck(int(str(season)[:4]))
    try:
        src["sagarin"], src["sag_home"], src["sag_date"] = D.fetch_sagarin(teams)
    except Exception as e:
        print("Sagarin unavailable:", e)
        src["sagarin"], src["sag_home"], src["sag_date"] = {}, None, ""
    v = NP.build_view(src)
    publish_view(NP, v)
    sim, games, recs = v["sim"], v["games"], v["rec"]
    season_obj = S.Season(teams, games, v["ratings"], v["home"], v["mu"], v["lines"], v["live"], NP.back_to_backs(games))

    tonight = [g for g in games if g["date"] == day]
    started = any(g["completed"] or g["live"] for g in tonight)
    # baseline for UP/DOWN: this morning once tonight's games start, else the last morning with finals
    prev_days = sorted({g["date"] for g in games if g["completed"] and g["date"] < day})
    base_day = day if started else (prev_days[-1] if prev_days else day)
    base_games = [NP.unplayed(g) if (g["date"] or "") >= base_day else g for g in games]
    base = S.Season(teams, base_games, v["ratings"], v["home"], v["mu"], {}, {}, NP.back_to_backs(base_games)).run(NP.SIMS)["make"]

    snap = E.snapshot(recs, teams)
    st = E.statuses(E.State(teams, games, recs), snap)
    out = {"v": 1, "updated": time.strftime("%Y-%m-%dT%H:%M%z"), "day": day, "season": season, "n": sim["n"],
           "teams": {}, "games": [], "clinch": []}
    for t, info in teams.items():
        out["teams"][t] = {
            "conf": info["conf"], "div": info["div"], "nick": info["nick"].upper(),
            "rec": PW.fmt_rec(recs, t), "pts": recs.pts(t), "gp": recs.get(t, "gp"),
            "mk": pct(sim["make"][t]), "dv": pct(sim["div"][t]), "one": pct(sim["top"][t]), "pres": pct(sim["pres"][t]),
            "pos": {k: pct(sim["pos"][t].get(k, 0.0)) for k in ("1", "2", "3", "WC1", "WC2")},
            "pm": pct(base[t]),
            "marks": E.marks_for(st[t]), "div_alive": st[t]["div_alive"] or st[t]["division"],
        }

    # tonight's games: chance and every team's odds by result (the web app's swings)
    for g in tonight:
        if g["completed"]:
            continue
        gid = g["id"]
        sw = sim["swing"].get(gid)
        both = bool(sw and sw["n_home"] and sw["n_away"])
        moves = []
        if both:
            for t, d, now, ih, ia, solid in NP._moves(sw, sim["make"], teams, "if_home", "if_away"):
                moves.append({"t": t, "now": pct(now), "if_h": pct(ih), "if_a": pct(ia), "solid": bool(solid)})
        moves.sort(key=lambda m: -abs(m["if_h"] - m["if_a"]))
        out["games"].append({"id": gid, "home": g["home"], "away": g["away"], "start": g["start"],
                             "live": g["live"], "p_home": pct(100 * v["p"][gid]), "moves": moves[:8]})
        for side, other, home in ((g["home"], g["away"], True), (g["away"], g["home"], False)):
            ih = sw["if_home"].get(side, 0.0) if both else None
            ia = sw["if_away"].get(side, 0.0) if both else None
            out["teams"][side]["nx"] = {"opp": other, "home": home, "start": g["start"], "live": g["live"],
                                        "if_w": None if ih is None else pct(ih if home else ia),
                                        "if_l": None if ih is None else pct(ia if home else ih)}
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
                # the model's own game odds: regulation win, overtime (split evenly), regulation loss
                hw, tie, aw = season_obj.fixed.get(gid) or season_obj.odds.at(season_obj.margin[gid])
                probs[gid] = {"HR": hw, "HO": tie / 2, "AO": tie / 2, "AR": aw}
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
        out["clinch"].append({"team": x, "target": target, "chance": round(100 * chance, 2),
                              "status": "done" if done else ("failed" if chance <= 1e-9 else "live"),
                              "ways": ways, "n_ways": len(ways), "segs": segs_all[0] if segs_all else []})
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"{day}: {len(out['games'])} games, {len(out['clinch'])} scenarios -> {args.out} ({Path(args.out).stat().st_size // 1024} KB)")


def publish_view(NP, v):
    """The web app's view and Track Record log, next to the feed. The log is
    carried from the last published copy, so a failed lookup stops the run."""
    import urllib.error
    VC, out = NP.VC, FEED.parent
    out.mkdir(parents=True, exist_ok=True)
    sha = VC.heads().get("feed")
    prior = b"{}"
    seed = HERE / "nhl-predictor" / "data" / "picks_seed.json"
    try:
        prior = VC.at(sha, "picks.json") if sha else seed.read_bytes()
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        prior = seed.read_bytes() if seed.exists() else b"{}"
    picks = out / "picks.json"
    picks.write_bytes(prior)
    NP.log_picks(NP.pick_rows(v), picks)
    blob = VC.dumps({k: x for k, x in v.items() if k != "rec"})      # the PC rebuilds the standings records
    (out / "view_nhl.json.gz").write_bytes(blob)
    built = datetime.now(timezone.utc).isoformat(timespec="seconds")
    status = {"v": 1, "built": built, "views": {"nhl": {"built": built, "sims": v["sim"]["n"]}}, "picks": ["nhl"]}
    (out / "status.json").write_text(json.dumps(status), encoding="utf-8")
    print(f"view {len(blob) // 1024} KB, picks {len(json.loads(picks.read_text(encoding='utf-8')))}", flush=True)


if __name__ == "__main__":
    import softfail
    softfail.run(main, keep=[STATE, HERE / "nhl-predictor" / "data"], marker=STATE / "source_down.json")
