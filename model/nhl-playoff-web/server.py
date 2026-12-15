"""NHL playoff picture: standings with magic numbers, scores, the playoff
picture with tonight's clinching and elimination scenarios, and a clinch
board with the bracket.

Run: python server.py  (serves http://127.0.0.1:8939/)
Stdlib only; the math lives in nhl_engine.py.
"""

import html
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import nhl_engine as E

PORT = 8939
POLL_SECONDS = 60
PAGE_REFRESH_SECONDS = 60
FULL_SCHEDULE_REFRESH_SECONDS = 30 * 60
MAX_TICKER_EVENTS = 30

MARK_TEXT = {
    "p": "clinched the Presidents' Trophy", "z": "clinched the conference",
    "y": "clinched the division", "x": "clinched a playoff berth", "e": "eliminated from playoff contention",
}
MARK_ORDER = ["p", "z", "y", "x", "e"]


def esc(s):
    return html.escape(str(s), quote=True)


# ------------------------------------------------------------- colors ----

def brightness(hex_color):
    r, g, b = int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16)
    return (r * 299 + g * 587 + b * 114) // 1000


def lighten_to(hex_color, target):
    cur = brightness(hex_color)
    if cur >= target:
        return hex_color
    r, g, b = int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16)
    f = (target - cur) / (255 - cur)
    return "#{:02x}{:02x}{:02x}".format(round(r + (255 - r) * f), round(g + (255 - g) * f), round(b + (255 - b) * f))


def text_on(hex_color):
    return "#000000" if brightness(hex_color) > 150 else "#ffffff"


def color_distance(a, b):
    return sum(abs(int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) for i in (1, 3, 5))


def team_color_css(teams):
    light = "; ".join(f"--team-{t}: {info['color']}" for t, info in sorted(teams.items()))
    dark = "; ".join(
        f"--team-{t}: {lighten_to(max((info['color'], info['alt']), key=brightness) if brightness(info['alt']) < 235 else info['color'], 150)}"
        for t, info in sorted(teams.items()))
    return f"  :root {{ {light}; }}\n  :root[data-theme=\"dark\"] {{ {dark}; }}"


# --------------------------------------------------------------- data ----

class Store:
    """Everything fetched from the NHL API, refreshed by the poll loop."""

    def __init__(self):
        self.teams = None
        self.season = None
        self.reg_start = self.reg_end = self.playoff_end = None
        self.games = []
        self.games_fetched_at = 0
        self.scoreboard = {}
        self.scoreboard_day = None
        self.bracket = []

    def refresh(self):
        self.season, self.reg_start, self.reg_end, self.playoff_end = E.fetch_season_info()
        today = E.eastern_today()
        teams = E.fetch_teams(min(today, self.reg_end or today))
        if teams:
            self.teams = teams
        now = time.time()
        if not self.games or now - self.games_fetched_at > FULL_SCHEDULE_REFRESH_SECONDS:
            self.games = E.fetch_schedule(self.teams, self.season)
            self.games_fetched_at = now
        self.scoreboard = E.fetch_scoreboard(today)
        self.scoreboard_day = today
        # today's live states win over the cached schedule
        by_id = {g["id"]: i for i, g in enumerate(self.games)}
        for gid, sb in self.scoreboard.items():
            if gid in by_id:
                self.games[by_id[gid]] = {**self.games[by_id[gid]], **{k: v for k, v in sb["game"].items() if k != "tv" or v}}
        if self.reg_end and today > self.reg_end:
            self.bracket = E.fetch_bracket(int(str(self.season)[4:]))
        else:
            self.bracket = []


class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.data = None
        self.error = None
        self.updated = None
        self.events = []
        self._prev = None

    def store(self, data, error):
        with self.lock:
            if data is not None:
                self._record_events(data)
                self.data = data
                self.updated = datetime.now().strftime("%I:%M:%S %p").lstrip("0")
            self.error = error

    def snapshot(self):
        with self.lock:
            return self.data, self.updated or "-", self.error

    def _record_events(self, data):
        marks = {t: r["top_mark"] for t, r in data["rows"].items()}
        if self._prev is not None:
            for t, m in marks.items():
                if m and m != self._prev.get(t):
                    self.events.insert(0, {
                        "tid": t, "nick": data["teams"][t]["nick"], "text": MARK_TEXT[m],
                        "kind": "eliminated" if m == "e" else "clinch",
                        "time": datetime.now().strftime("%a %I:%M %p").replace(" 0", " "),
                    })
            del self.events[MAX_TICKER_EVENTS:]
        self._prev = marks


store = Store()
cache = Cache()
_scenario_memory = {"day": None, "items": [], "computing": None}
_status_memory = {}


def outcome_code(g):
    """HR/HO/AO/AR for a finished game, else None."""
    if not g["completed"] or g["home_score"] is None:
        return None
    home_won = g["home_score"] > g["away_score"]
    reg = (g["last"] or "REG") == "REG"
    if home_won:
        return "HR" if reg else "HO"
    return "AR" if reg else "AO"


def fmt_rec(recs, t):
    return f'{recs.get(t, "w")}-{recs.get(t, "l")}-{recs.get(t, "otl")}'


def streak(games, t):
    done = sorted((g for g in games if g["completed"] and t in (g["home"], g["away"])), key=lambda g: g["start"] or "")
    if not done:
        return "-"
    letters = []
    for g in done:
        w, _ = E.winner_loser(g)
        if w == t:
            letters.append("W")
        else:
            letters.append("OT" if (g["last"] or "REG") != "REG" else "L")
    last = letters[-1]
    n = 0
    for c in reversed(letters):
        if c != last:
            break
        n += 1
    return f"{last}{n}"


def next_game(teams, games, t):
    for g in games:
        if not g["completed"] and not g["live"] and t in (g["home"], g["away"]):
            d = datetime.strptime(g["date"], "%Y-%m-%d")
            when = f"{d.month}/{d.day}"
            return f"{when} vs {g['away']}" if g["home"] == t else f"{when} @ {g['home']}"
    return "-"


def compute():
    store.refresh()
    return build_data(store.teams, store.games)


def build_data(teams, games, today=None):
    today = today or E.eastern_today()
    recs = E.Records(teams, games)
    snap = E.snapshot(recs, teams)
    state = E.State(teams, games, recs)
    # the proofs only change when a game finishes
    key = (len(games), frozenset(recs.done_ids))
    if _status_memory.get("key") == key:
        st = _status_memory["st"]
    else:
        st = E.statuses(state, snap)
        _status_memory.update(key=key, st=st)
    rows = {}
    for t in teams:
        marks = E.marks_for(st[t])
        div_m, po_m = E.magic_numbers(state, t, st[t], snap)
        rows[t] = {
            "t": t, "gp": recs.get(t, "gp"), "w": recs.get(t, "w"), "l": recs.get(t, "l"),
            "otl": recs.get(t, "otl"), "pts": recs.pts(t), "pct": recs.pct(t),
            "rw": recs.get(t, "rw"), "row": recs.get(t, "row"),
            "gf": recs.get(t, "gf"), "ga": recs.get(t, "ga"), "diff": recs.get(t, "gf") - recs.get(t, "ga"),
            "rec": fmt_rec(recs, t), "streak": streak(games, t), "next": next_game(teams, games, t),
            "marks": marks, "top_mark": marks[0] if marks else None,
            "div_m": div_m, "po_m": po_m, "status": st[t], "rem": state.rem[t], "max": state.max_pts(t),
        }
    data = {"teams": teams, "games": games, "rows": rows, "snap": snap, "today": today,
            "season": store.season, "reg_end": store.reg_end, "bracket": store.bracket,
            "scoreboard": store.scoreboard, "recs": recs}
    data["scenarios"] = compute_scenarios(teams, games, today, st)
    return data


def _work_out_scenarios(teams, games, today):
    recs = E.Records(teams, games, as_of=today)
    base = E.State(teams, games, recs)
    snap = E.snapshot(recs, teams)
    st = E.statuses(base, snap)
    tonight = [g for g in games if g["date"] == today]
    items = []
    for t in teams:
        for target in E.TARGETS:
            if target == "eliminated":
                if st[t]["eliminated"] or st[t]["playoffs"]:
                    continue
            elif st[t][target]:
                continue
            try:
                sc = E.tonight_scenario(teams, games, recs, base, t, target, tonight)
            except Exception:
                traceback.print_exc()
                sc = None
            if sc:
                items.append({"team": t, "target": target, "is_clinch": E.TARGETS[target][1], **sc,
                              "probs": {g["id"]: E.outcome_probs(recs, g) for g in tonight if g["id"] in sc["games"]}})
    return fold_targets(items)


def _scenario_worker(teams, games, today):
    try:
        items = _work_out_scenarios(teams, games, today)
        _scenario_memory.update(day=today, items=items)
    except Exception:
        traceback.print_exc()
    finally:
        _scenario_memory["computing"] = None


def compute_scenarios(teams, games, today, current_status):
    """Tonight's scenarios, worked out once a day from the morning's
    standings in a background thread (a tie-heavy night can take a while)
    and then held, with each condition checked off as games finish. None
    while the first pass for the day is still running."""
    if _scenario_memory["day"] != today:
        if _scenario_memory.get("computing") != today:
            _scenario_memory["computing"] = today
            threading.Thread(target=_scenario_worker, args=(teams, [dict(g) for g in games], today),
                             daemon=True).start()
        return None
    by_id = {g["id"]: g for g in games}
    out = []
    for item in _scenario_memory["items"]:
        probs = {}
        for gid in item["games"]:
            code = outcome_code(by_id[gid])
            probs[gid] = {o: (1.0 if o == code else 0.0) for o in E.OUTCOMES} if code else item["probs"][gid]
        out.append({**item, "chance": E.scenario_probability(item["games"], item["success"], probs)})
    return out


def fold_targets(items):
    """A clinch whose cases are the same as a stronger one's is folded into
    it ("Conference Title (and division title)")."""
    order = ["presidents", "conference", "division", "playoffs"]
    by_team = {}
    for it in items:
        by_team.setdefault(it["team"], []).append(it)
    out = []
    for t, its in by_team.items():
        clinches = sorted((i for i in its if i["is_clinch"]), key=lambda i: order.index(i["target"]))
        used = set()
        for i, it in enumerate(clinches):
            if it["target"] in used:
                continue
            also = []
            for weaker in clinches[i + 1:]:
                if weaker["target"] not in used and _same_cases(it, weaker):
                    also.append(E.TARGETS[weaker["target"]][0].lower())
                    used.add(weaker["target"])
            # Same fix as nfl-playoff-web: drop cases that
            # already clinch a stronger target shown above and point to it.
            stronger = [c for c in clinches[:i] if c["target"] not in used]
            kept, via = [], []
            for case in it["cases"]:
                hit = next((c["target"] for c in stronger
                            if any(_case_implies(it, case, c, cc) for cc in c["cases"])), None)
                if hit is None:
                    kept.append(case)
                elif hit not in via:
                    via.append(hit)
            if via and kept:
                it = {**it, "cases": kept}
            else:
                via = []
            out.append({**it, "also": also, "also_via": via})
        out.extend({**it, "also": []} for it in its if not it["is_clinch"])
    return out


def _case_implies(sc_a, case_a, sc_b, case_b):
    """True when every result set meeting case_a also meets case_b."""
    a = {sc_a["games"][i]: set(c) for i, c in case_a.items()}
    return all(sc_b["games"][j] in a and a[sc_b["games"][j]] <= set(c) for j, c in case_b.items())


def _same_cases(a, b):
    def norm(sc):
        return sorted(sorted((sc["games"][i], "".join(sorted(c))) for i, c in case.items()) for case in sc["cases"])
    return norm(a) == norm(b)


def poll_loop():
    while True:
        try:
            cache.store(compute(), None)
        except Exception as exc:
            traceback.print_exc()
            cache.store(None, f"{type(exc).__name__}: {exc}")
        time.sleep(POLL_SECONDS)


# ------------------------------------------------------------ helpers ----

def logo(teams, t, size=18):
    url = teams[t].get("logo") or ""
    if not url:
        return f'<span class="dot" style="background:var(--team-{t})"></span>'
    dark = url.replace("_light.svg", "_dark.svg")
    return (f'<img class="logo logo-light" src="{esc(url)}" width="{size}" height="{size}" alt="">'
            f'<img class="logo logo-dark" src="{esc(dark)}" width="{size}" height="{size}" alt="">')


def colored(t, teams):
    return f'<strong style="color:var(--team-{t})">{esc(teams[t]["nick"])}</strong>'


def num_cell(m):
    text, kind = m
    return f'<td class="mn {kind}">{esc(text)}</td>'


def mark_suffix(r):
    return f' <span class="marker">{esc(r["top_mark"])}</span>' if r["top_mark"] else ""


def pct_str(p):
    s = f"{p:.3f}"
    return s[1:] if s.startswith("0") else s


def local_time(iso):
    try:
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
    except (TypeError, ValueError):
        return ""
    return dt.strftime("%I:%M %p").lstrip("0")


# -------------------------------------------------------- standings page ----

def render_standings(data):
    teams, rows, snap = data["teams"], data["rows"], data["snap"]
    panels = []
    for conf in E.CONFERENCES:
        tables = []
        for div in [d for d in E.DIVISIONS if E.DIVISIONS[d][0] == conf]:
            order = snap["division_orders"][div]
            body = []
            for i, t in enumerate(order):
                r = rows[t]
                cls = ' class="cutoff-line"' if i == E.DIVISION_SPOTS - 1 else ""
                diff = f'+{r["diff"]}' if r["diff"] > 0 else str(r["diff"])
                body.append(f"""<tr{cls}><td class="team-cell">{logo(teams, t)}{esc(teams[t]['nick'])}{mark_suffix(r)}</td>
                  <td>{r['gp']}</td><td>{r['w']}</td><td>{r['l']}</td><td>{r['otl']}</td><td class="pts">{r['pts']}</td>
                  <td>{r['rw']}</td><td>{diff}</td>{num_cell(r['div_m'])}{num_cell(r['po_m'])}<td class="next-cell">{esc(r['next'])}</td></tr>""")
            tables.append(f"""
            <table class="standings">
              <colgroup><col style="width:25%"><col><col><col><col><col style="width:7%"><col><col style="width:7%"><col style="width:9%"><col style="width:9%"><col style="width:14%"></colgroup>
              <tr><th class="label">{esc(E.DIVISIONS[div][1])}</th><th>GP</th><th>W</th><th>L</th><th>OTL</th><th>PTS</th><th>RW</th><th>DIFF</th>
                <th title="Division title: magic number (green) or elimination number (red), in points">DIV M/E#</th>
                <th title="Playoff berth: magic number (green) or tragic number (red), in points">PO M/E#</th><th>NEXT</th></tr>
              {''.join(body)}
            </table>""")
        panels.append(f'<div class="league-panel"><h2>{E.CONF_NAME[conf]} Conference</h2>{"".join(tables)}</div>')
    return f"""<div class="leagues">{''.join(panels)}</div>
<div class="legend">p - Presidents' Trophy &nbsp; z - conference &nbsp; y - division &nbsp; x - playoff berth &nbsp; e - eliminated.
Magic and tragic numbers are in points: points this team earns plus points the rival fails to earn.
Dashed line: the top 3 in each division make the playoffs.</div>"""


# ----------------------------------------------------------- scores page ----

def render_scores(data, day):
    teams, rows = data["teams"], data["rows"]
    if day == data["today"]:
        board = data["scoreboard"]
    else:
        try:
            board = E.fetch_scoreboard(day)
        except Exception:
            board = {}
    d = datetime.strptime(day, "%Y-%m-%d")
    prev_d = (d - timedelta(days=1)).strftime("%Y-%m-%d")
    next_d = (d + timedelta(days=1)).strftime("%Y-%m-%d")
    nav = [f'<a href="/scores?date={prev_d}">&larr; {(d - timedelta(days=1)).strftime("%b %d").replace(" 0", " ")}</a>']
    if day != data["today"]:
        nav.append('<a href="/scores">Today</a>')
    nav.append(f'<a href="/scores?date={next_d}">{(d + timedelta(days=1)).strftime("%b %d").replace(" 0", " ")} &rarr;</a>')
    header = f"""<div class="scores-hero"><h2>{d.strftime("%A, %B %d").replace(" 0", " ")}</h2>
      <div class="scores-date">{' &middot; '.join(nav)}</div></div>"""
    if not board:
        return header + '<p class="empty">No games.</p>'
    live, upcoming, final = [], [], []
    for gid, sb in board.items():
        g = sb["game"]
        card = render_game_card(sb, teams, rows, data["recs"])
        (live if g["live"] else final if g["completed"] else upcoming).append((g["start"] or "", card))
    live.sort()
    upcoming.sort()
    final.sort()
    cards = [c for _, c in live] + [c for _, c in upcoming] + [c for _, c in final]
    return header + f'<div class="scoreboard-grid">{"".join(cards)}</div>'


def render_game_card(sb, teams, rows, recs):
    g = sb["game"]
    is_live, is_final = g["live"], g["completed"]
    started = is_live or is_final
    home_won = is_final and g["home_score"] > g["away_score"]
    away_won = is_final and g["away_score"] > g["home_score"]

    def team_line(t, score, sog, won):
        if t not in teams:
            return ""
        r = rows[t]
        cls = "team-line" + (" won" if won else "") + (" lost" if is_final and not won else "")
        score_html = f'<span class="team-score">{score}</span>' if started else ""
        sog_html = f'<span class="sog">{sog} SOG</span>' if started and sog is not None else ""
        return f"""<div class="{cls}">{logo(teams, t, 22)}
          <span class="team-nick">{esc(teams[t]['nick'])} <span class="team-rec">{r['rec']}</span></span>
          {sog_html}{score_html}</div>"""

    if is_live:
        if sb["intermission"]:
            when = f"End of {period_name(sb)}"
        else:
            when = f"{period_name(sb)} &middot; {esc(sb['clock'] or '')}"
        status = f'<span class="live-blip"></span>{when}'
    elif is_final:
        status = "Final" + ("" if (g["last"] or "REG") == "REG" else f"/{g['last']}")
    else:
        status = esc(local_time(g["start"])) + (f' &middot; {esc(g["tv"])}' if g["tv"] else "")

    detail = ""
    goal = sb.get("last_goal")
    if started and goal:
        who = (goal.get("name") or {}).get("default", "")
        detail = (f'<div class="score-detail"><div class="last-play">Last goal: <b>{esc(who)}</b> '
                  f'({esc(goal.get("teamAbbrev", ""))}) {esc(period_label(goal.get("periodDescriptor") or {}))} '
                  f'{esc(goal.get("timeInPeriod", ""))}</div></div>')
    wp = ""
    if not started and g["home"] in teams and g["away"] in teams:
        p = E.outcome_probs(recs, g)
        home = (p["HR"] + p["HO"]) * 100
        away = 100 - home
        hc, ac = teams[g["home"]]["color"], teams[g["away"]]["color"]
        if color_distance(hc, ac) < 90:
            ac = teams[g["away"]]["alt"]
        wp = f"""<div class="wp-block" title="Estimate from points percentage with a small home edge">
          <div class="wp-label">Pregame estimate</div>
          <div class="wp-row"><span class="wp-pct">{away:.0f}%</span>
            <div class="wp-track"><div class="wp-fill" style="flex:{away:.1f} 1 0;background:{ac}"></div>
            <div class="wp-fill" style="flex:{home:.1f} 1 0;background:{hc}"></div></div>
            <span class="wp-pct">{home:.0f}%</span></div></div>"""
    accent = (f"linear-gradient(90deg, {teams[g['away']]['color']} 0 50%, {teams[g['home']]['color']} 50% 100%)"
              if g["home"] in teams and g["away"] in teams else "var(--border)")
    return f"""
    <article class="game-card">
      <div class="game-accent" style="background:{accent}"></div>
      <div class="game-card-inner">
        <div class="game-status{' live' if is_live else ''}">{status}</div>
        <div class="matchup">
          {team_line(g['away'], g['away_score'], sb.get('away_sog'), away_won)}
          {team_line(g['home'], g['home_score'], sb.get('home_sog'), home_won)}
        </div>
        {wp}{detail}
      </div>
    </article>"""


def period_label(pd):
    n, kind = pd.get("number"), pd.get("periodType")
    if kind == "OT":
        return "OT" if (n or 4) == 4 else f"{(n or 4) - 3}OT"
    if kind == "SO":
        return "SO"
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, "")


def period_name(sb):
    return period_label({"number": sb["period"], "periodType": sb["period_type"]})


# ---------------------------------------------------- playoff picture page ----

def render_picture(data):
    teams, rows, snap = data["teams"], data["rows"], data["snap"]
    panels = []
    notes = {}
    for winner, beaten, step in snap["notes"]:
        if winner and step != "unresolved":
            notes.setdefault(winner, (beaten, step))
    for conf in E.CONFERENCES:
        c = snap["conf"][conf]
        blocks = []
        for div in [d for d in E.DIVISIONS if E.DIVISIONS[d][0] == conf]:
            seeds = c["tops"][div]
            blocks.append(f'<h3>{esc(E.DIVISIONS[div][1])}</h3>' + "".join(
                seed_row(teams, rows, t, f"{i + 1}", notes) for i, t in enumerate(seeds)))
        blocks.append("<h3>Wild Card</h3>" + "".join(
            seed_row(teams, rows, t, f"WC{i + 1}", notes) for i, t in enumerate(c["wc"])))
        race = render_wc_race(conf, data)
        panels.append(f'<div class="league-panel"><h2>{E.CONF_NAME[conf]} Conference</h2>{"".join(blocks)}{race}</div>')

    return f"""<div class="leagues">{''.join(panels)}</div>
<div class="scenarios">
  <h2>Tonight's Clinching &amp; Elimination Scenarios</h2>
  <p class="empty">Worked out from this morning's standings over tonight's games. Every one is proven over the full
  remaining schedule. A tie on points is counted against the team unless it already wins that tie on regulation wins,
  so a tiebreaker-only clinch can show up a day late, but never wrong. Chances are a rough estimate from points percentage.</p>
  {render_team_scenarios(data)}
</div>"""


def seed_row(teams, rows, t, label, notes):
    info, r = teams[t], rows[t]
    note = ""
    if t in notes:
        beaten, step = notes[t]
        tied = [b for b in beaten if rows[b]["pts"] == r["pts"]]
        if tied:
            note = f'<div class="seed-note">Ahead of {esc(", ".join(tied))} on {esc(step)}</div>'
    return f"""<div class="seed-row" style="background:{info['color']};color:{text_on(info['color'])}">
      <span class="seed-num">{label}</span>{logo(teams, t, 20)}<span class="seed-name">{esc(info['nick'])}{(' - ' + r['top_mark']) if r['top_mark'] else ''}</span>
      <span class="seed-rec">{r['pts']} pts &middot; {r['rec']}</span></div>{note}"""


def render_wc_race(conf, data):
    teams, rows, snap = data["teams"], data["rows"], data["snap"]
    c = snap["conf"][conf]
    body = []
    shown = [t for t in c["pool"] if "e" not in rows[t]["marks"]]
    for i, t in enumerate(shown):
        r = rows[t]
        cls = ' class="cutoff-line"' if i == E.WILD_CARDS - 1 else ""
        label = f"WC{i + 1}" if i < E.WILD_CARDS else ""
        body.append(f"""<tr{cls}><td>{label}</td><td class="team-cell">{logo(teams, t)}{esc(teams[t]['nick'])}{mark_suffix(r)}</td>
          <td>{r['gp']}</td><td class="pts">{r['pts']}</td><td>{r['rw']}</td><td>{pct_str(r['pct'])}</td>{num_cell(r['po_m'])}</tr>""")
    out = [t for t in c["pool"] if "e" in rows[t]["marks"]]
    out_html = f'<div class="eliminated-line">Eliminated: {esc(", ".join(teams[t]["nick"] for t in out))}</div>' if out else ""
    return f"""<div class="wc-block"><h3>Wild Card Race</h3>
      <table class="standings"><colgroup><col style="width:9%"><col style="width:39%"><col><col><col><col><col style="width:12%"></colgroup>
      <tr><th></th><th class="label">Team</th><th>GP</th><th>PTS</th><th>RW</th><th>P%</th><th>PO M/E#</th></tr>
      {''.join(body)}</table>{out_html}</div>"""


CLINCH_LABEL = {
    "presidents": "Presidents' Trophy", "conference": "Conference Title",
    "division": "Division Title", "playoffs": "Playoff Berth", "eliminated": "Eliminated",
}


def render_team_scenarios(data):
    items = data["scenarios"]
    if items is None:
        return '<p class="empty">Working out tonight&rsquo;s scenarios&hellip; they appear on the next refresh.</p>'
    if not items:
        return '<p class="empty">Nobody can clinch or be eliminated tonight.</p>'
    teams, rows = data["teams"], data["rows"]
    by_id = {g["id"]: g for g in data["games"]}
    order = ["presidents", "conference", "division", "playoffs", "eliminated"]
    by_team = {}
    for s in items:
        by_team.setdefault(s["team"], []).append(s)
    cards = []
    for t in sorted(by_team, key=lambda x: (teams[x]["conf"], -rows[x]["pts"])):
        info, r = teams[t], rows[t]
        parts = []
        for s in sorted(by_team[t], key=lambda s: order.index(s["target"])):
            label = CLINCH_LABEL[s["target"]]
            if s["target"] == "division":
                label = f"{E.DIVISIONS[info['div']][1]} Title"
            if s["also"]:
                label += " (and " + ", ".join(s["also"]) + ")"
            cases = [render_case(case, s, by_id, teams, rows, loose, kind)
                     for case, loose, kind in merge_ot_cases(s["cases"])]
            body = cases[0] if len(cases) == 1 else (
                '<ul class="case-list">' + "".join(f"<li>Case {i}: {c}</li>" for i, c in enumerate(cases, 1)) + "</ul>")
            pct = s["chance"] * 100
            shown = "<0.1" if 0 < pct < 0.05 else (">99.9" if 99.95 <= pct < 100 else f"{pct:.1f}")
            ring = (f'<span class="chance" title="{esc(shown)}% estimated chance tonight">'
                    f'<span class="chance-ring" style="--p:{pct:.1f}"></span>{shown}%</span>')
            tag = "CLINCH" if s["is_clinch"] else "ELIM"
            parts.append(f"""<div class="stake-item"><div class="stake-head"><span class="stake-tag {tag.lower()}">{tag}</span>
              <span class="stake-label">{esc(label)}</span>{ring}</div><div class="stake-body">{body}</div></div>""")
        cards.append(f"""<div class="team-card">
          <div class="team-card-head" style="background:{info['color']};color:{text_on(info['color'])}">
            {logo(teams, t, 20)}<span>{esc(info['name'])}</span><span class="tc-rec">{r['pts']} pts &middot; {r['rec']}</span></div>
          {''.join(parts)}</div>""")
    return f'<div class="team-cards">{"".join(cards)}</div>'


SUBJECT_PHRASES = {
    frozenset(["W_R", "W_O"]): "{s} beat the {o}",
    frozenset(["W_R"]): "{s} beat the {o} in regulation",
    frozenset(["W_O"]): "{s} beat the {o} in overtime or a shootout",
    frozenset(["W_R", "W_O", "L_O"]): "{s} get at least a point against the {o}",
    frozenset(["W_O", "L_O"]): "{s} and {o} go past regulation",
    frozenset(["L_O"]): "{s} lose to the {o} in overtime or a shootout",
    frozenset(["L_O", "L_R"]): "{s} lose to the {o}",
    frozenset(["L_R"]): "{s} lose to the {o} in regulation",
}


def _as_subject(cond, subject_is_home):
    m = {"HR": "W_R", "HO": "W_O", "AO": "L_O", "AR": "L_R"} if subject_is_home else \
        {"AR": "W_R", "AO": "W_O", "HO": "L_O", "HR": "L_R"}
    return frozenset(m[c] for c in cond)


OT_NOTES = {   # how the one loosened game may differ, per merge kind
    "same": "can go to overtime or a shootout instead, as long as the same team wins",
    "any": "can go to overtime or a shootout instead, whoever wins",
}


def _ot_kind(strict, extra):
    """'same': strict is one side's regulation win, extra is that side's
    OT/SO win. 'any': strict is one side's win, extra is the other side's
    OT/SO win (so the game just has to reach OT). Else None."""
    side = extra[0]
    other = "A" if side == "H" else "H"
    if extra[1] == "O" and strict == {side + "R"}:
        return "same"
    if extra[1] == "O" and strict == {other + "R", other + "O"}:
        return "any"
    return None


def merge_ot_cases(cases):
    """Hockey's version of nfl-playoff-web's tie merge:
    cases with the same conditions that differ only in which one game may
    also go to OT/SO become one case with a note. Returns
    [(case, {idx: extra outcome}, kind)]."""
    cases = [{i: frozenset(c) for i, c in case.items()} for case in cases]
    groups = {}
    for n, case in enumerate(cases):
        for g, c in case.items():
            for o in c:
                kind = _ot_kind(c - {o}, o)
                if kind:
                    core = frozenset({**case, g: c - {o}}.items())
                    groups.setdefault((core, kind), {})[g] = (n, o)
    used, merged_at = set(), {}
    for (core, kind), members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        idxs = {n for n, _ in members.values()}
        if len(members) < 2 or used & idxs:
            continue
        core_case = dict(core)
        idxs |= {n for n, c in enumerate(cases) if c == core_case}
        used |= idxs
        merged_at[min(idxs)] = (core_case, {g: o for g, (_, o) in members.items()}, kind)
    out = []
    for n, case in enumerate(cases):
        if n in merged_at:
            out.append(merged_at[n])
        elif n not in used:
            out.append((case, {}, None))
    return out


def render_case(case, s, by_id, teams, rows, loose=None, kind=None):
    loose = loose or {}
    x = s["team"]
    clauses = []
    loose_clauses = []

    def plays(i):
        g = by_id[s["games"][i]]
        return x in (g["home"], g["away"])
    for idx, cond in sorted(case.items(), key=lambda kv: (not plays(kv[0]), kv[0])):
        g = by_id[s["games"][idx]]
        h, a = g["home"], g["away"]
        if x in (h, a):
            prefs = [x]
        else:
            def weight(t):
                return (teams[t]["div"] == teams[x]["div"], teams[t]["conf"] == teams[x]["conf"], rows[t]["pts"])
            prefs = sorted((h, a), key=weight, reverse=True)
        text = None
        for subj in prefs + [t for t in (h, a) if t not in prefs]:
            phrase = SUBJECT_PHRASES.get(_as_subject(cond, subj == h))
            if phrase:
                other = a if subj == h else h
                text = phrase.format(s=colored(subj, teams), o=colored(other, teams))
                break
        if text is None:
            text = f"{colored(a, teams)} at {colored(h, teams)}: " + ", ".join(sorted(cond))
        code = outcome_code(g)
        if code is not None:
            met = code in cond
            if idx in loose and code == loose[idx]:
                # only one game in the group may use its overtime allowance
                used_extra = sum(outcome_code(by_id[s["games"][j]]) == o for j, o in loose.items())
                met = used_extra == 1
            cls = ("cond-met" if met else "cond-failed") if s["is_clinch"] else ("cond-met-elim" if met else "cond-failed-elim")
            text = f'<span class="cond {cls}">{text}</span>'
        (loose_clauses if idx in loose else clauses).append(text)
    if loose_clauses:
        which = "either one" if len(loose_clauses) == 2 else f"any one of those {len(loose_clauses)}"
        clauses.append(", ".join(loose_clauses[:-1]) + " and " + loose_clauses[-1] + f" ({which} {OT_NOTES[kind]})")
    return ", and<br>".join(clauses)


# ------------------------------------------------------- clinch board page ----

LOCK_SVG = (
    '<svg class="bracket-lock" viewBox="0 0 16 16" width="13" height="13" aria-label="Locked in">'
    '<title>Locked in</title>'
    '<path d="M4.5 7V5a3.5 3.5 0 0 1 7 0v2" fill="none" stroke="currentColor" stroke-width="1.8"/>'
    '<rect x="2.5" y="7" width="11" height="8" rx="1.5" fill="currentColor"/></svg>'
)


def render_clinch(data):
    teams, rows, snap = data["teams"], data["rows"], data["snap"]
    panels = []
    for conf in E.CONFERENCES:
        groups = []
        for div in [d for d in E.DIVISIONS if E.DIVISIONS[d][0] == conf]:
            lines = []
            for t in snap["division_orders"][div]:
                st = rows[t]["status"]
                if st["eliminated"]:
                    continue
                badges = ""
                for lab in E.POSITION_LABELS:
                    kind = "wc" if lab.startswith("WC") else "div"
                    tip = f"Can finish {lab} in the division" if kind == "div" else f"Can finish as {lab}"
                    badges += (f'<span class="clinch-badge {kind}" title="{tip}">{lab}</span>'
                               if lab in st["positions"] else f'<span class="clinch-badge {kind} empty"></span>')
                badges += ('<span class="clinch-badge out" title="Can still miss the playoffs">&ndash;</span>'
                           if st["can_miss"] else '<span class="clinch-badge empty"></span>')
                lines.append(f"""<div class="clinch-team-row">{logo(teams, t)}<span class="clinch-team-name">{esc(teams[t]['nick'])}</span>
                  <span class="clinch-badges">{badges}</span></div>""")
            if lines:
                groups.append(f'<div class="clinch-div">{esc(E.DIVISIONS[div][1])}</div>' + "".join(lines))
        body = '<div class="division-divider"></div>'.join(groups) or '<p class="empty">Everyone is decided.</p>'
        panels.append(f'<div class="clinch-panel"><h3>{E.CONF_NAME[conf]}</h3>{body}</div>')
    live = bool(data["bracket"])
    title = "Playoff Bracket" if live else "Bracket If The Season Ended Today"
    return f"""<div class="clinch-section">
  <h2>Where Each Team Can Finish</h2>
  <p class="empty">Every team still alive and each spot it can still finish in: 1-3 in its division, first or second
  wild card (WC1, WC2), or &ndash; when it can still miss the playoffs.</p>
  <div class="leagues">{''.join(panels)}</div>
</div>
<div class="bracket-section">
  <h2>{title}</h2>
  <div class="bracket-wrap">{render_live_bracket(data) if live else render_bracket(data)}</div>
</div>"""


def bracket_box(teams, t, label, locked=False, wins=None, lost=False):
    info = teams[t]
    right = []
    if wins is not None:
        right.append(f'<span class="series-wins">{wins}</span>')
    if locked:
        right.append(LOCK_SVG)
    right_html = f'<span class="bracket-right">{"".join(right)}</span>' if right else ""
    return (f'<div class="bracket-box{" lost" if lost else ""}" style="background:{info["color"]};color:{text_on(info["color"])}">'
            f'<span class="bracket-seed">{esc(label)}</span>{esc(info["nick"])}{right_html}</div>')


def render_bracket(data):
    teams, rows, snap = data["teams"], data["rows"], data["snap"]
    confs = []
    for conf in E.CONFERENCES:
        c = snap["conf"][conf]
        if not c["pairs"]:
            continue
        sides = []
        div_order = list(E.DIVISIONS)
        for div, pairs in sorted(c["pairs"], key=lambda dp: div_order.index(dp[0])):
            series = []
            for hi, lo in pairs:
                def lk(t):
                    st = rows[t]["status"]
                    lab = c["labels"][t]
                    spot = lab if lab.startswith("WC") else lab[1:]
                    return st["playoffs"] and st["positions"] == [spot]
                series.append(f"""<div class="series">{bracket_box(teams, hi, c['labels'][hi], lk(hi))}
                  {bracket_box(teams, lo, c['labels'][lo], lk(lo))}</div>""")
            sides.append(f'<div class="bracket-div"><div class="bracket-div-name">{esc(E.DIVISIONS[div][1])}</div>{"".join(series)}</div>')
        confs.append(f'<div class="bracket-conf"><div class="bracket-league-label">{E.CONF_NAME[conf]}</div>{"".join(sides)}</div>')
    return f'<div class="bracket-simple">{"".join(confs)}</div>'


# bracket series in display order: Metro side before Atlantic in the East
SERIES_ORDER = {x: i for i, x in enumerate("CDABEFGHJIKLMNO")}


def render_live_bracket(data):
    teams = data["teams"]
    rounds = {}
    for s in data["bracket"]:
        rounds.setdefault(s.get("playoffRound", 0), []).append(s)
    cols = []
    names = {1: "First Round", 2: "Second Round", 3: "Conference Final", 4: "Stanley Cup Final"}
    for rnd in sorted(rounds):
        boxes = []
        for s in sorted(rounds[rnd], key=lambda s: SERIES_ORDER.get(s.get("seriesLetter", ""), 99)):
            pair = []
            for side in ("topSeed", "bottomSeed"):
                tm = s.get(side + "Team") or {}
                abbr = tm.get("abbrev")
                if abbr in teams:
                    lost = s.get("losingTeamId") is not None and s.get("losingTeamId") == tm.get("id")
                    pair.append(bracket_box(teams, abbr, s.get(side + "RankAbbrev") or "", wins=s.get(side + "Wins", 0), lost=lost))
                else:
                    pair.append('<div class="bracket-box tbd">TBD</div>')
            boxes.append(f'<div class="series">{"".join(pair)}</div>')
        cols.append(f'<div class="bracket-round"><div class="bracket-hdr">{names.get(rnd, "")}</div>{"".join(boxes)}</div>')
    return f'<div class="bracket-rounds">{"".join(cols)}</div>'


# ------------------------------------------------------------ template ----

PAGE_TEMPLATE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NHL Playoff Picture</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Oswald:wght@500;600;700&display=swap" rel="stylesheet">
<script>
(function() {{
  var t = 'light';
  try {{ t = localStorage.getItem('nhlPlayoffTheme') || 'light'; }} catch (e) {{}}
  document.documentElement.setAttribute('data-theme', t);
}})();
</script>
<style>
  :root {{ --bg: #ffffff; --panel: #f4f5f7; --border: #dde1e6; --text: #000000; --muted: #5f6b7a; --accent: #b45309; --magic: #15803d; --tragic: #dc2626; }}
  :root[data-theme="dark"] {{ --bg: #0b0d10; --panel: #14171c; --border: #24282f; --text: #e8e8e8; --muted: #8a8f98; --accent: #f5c542; --magic: #4ade80; --tragic: #f87171; }}
{team_css}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 12px 20px 40px; background: var(--bg); color: var(--text); font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; }}
  header {{ display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }}
  h1 {{ font-size: 21px; margin: 0; letter-spacing: 0.02em; }}
  .meta {{ color: var(--muted); font-size: 13px; }}
  .btn-group button {{ background: var(--panel); color: var(--muted); border: 1px solid var(--border); padding: 3px 10px; border-radius: 6px; font-size: 14px; cursor: pointer; }}
  .leagues {{ display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }}
  @media (max-width: 1000px) {{ .leagues {{ grid-template-columns: 1fr; }} }}
  .league-panel h2 {{ font-size: 16px; letter-spacing: 0.1em; color: var(--muted); border-bottom: 2px solid var(--border); padding-bottom: 4px; margin: 0 0 10px; text-transform: uppercase; }}
  h3 {{ font-size: 13px; letter-spacing: 0.06em; color: var(--muted); text-transform: uppercase; margin: 14px 0 6px; }}
  .logo {{ width: 18px; height: 18px; vertical-align: middle; margin-right: 6px; object-fit: contain; flex: none; }}
  .logo-dark {{ display: none; }}
  :root[data-theme="dark"] .logo-light {{ display: none; }}
  :root[data-theme="dark"] .logo-dark {{ display: inline-block; }}
  .dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 5px; vertical-align: middle; }}
  .wc-block {{ margin-top: 16px; padding: 10px 12px 6px; border: 1px solid var(--border); border-radius: 8px; background: var(--panel); }}
  .wc-block h3 {{ margin-top: 2px; }}
  .seed-row {{ display: flex; align-items: center; gap: 6px; padding: 4px 9px; border-radius: 6px; margin-bottom: 3px; font-weight: 600; font-size: 14px; }}
  .seed-row .logo {{ background: rgba(255,255,255,0.85); border-radius: 50%; padding: 1px; }}
  .seed-num {{ min-width: 30px; text-align: center; font-weight: 800; font-size: 12px; }}
  .seed-name {{ flex: 1; }}
  .seed-rec {{ font-variant-numeric: tabular-nums; font-size: 12.5px; opacity: 0.9; }}
  .seed-note {{ font-size: 12px; color: var(--muted); margin: -1px 0 6px 40px; }}
  table.standings {{ width: 100%; table-layout: fixed; border-collapse: collapse; margin-bottom: 12px; font-size: 13.5px; }}
  table.standings th {{ text-align: right; color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.03em; padding: 2px 4px; border-bottom: 1px solid var(--border); white-space: nowrap; }}
  table.standings th.label {{ text-align: left; color: var(--text); font-weight: 700; font-size: 12.5px; }}
  table.standings td {{ padding: 3px 4px; text-align: right; border-bottom: 1px solid var(--border); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  table.standings td.team-cell {{ text-align: left; }}
  table.standings td.pts {{ font-weight: 700; }}
  table.standings td.next-cell {{ font-size: 11.5px; color: var(--muted); }}
  td.mn {{ font-weight: 700; }}
  td.mn.magic, td.mn.clinched {{ color: var(--magic); }}
  td.mn.tragic, td.mn.eliminated {{ color: var(--tragic); }}
  td.mn.none {{ color: var(--muted); }}
  tr.cutoff-line td {{ border-bottom: 2px dashed var(--accent); }}
  .marker {{ font-weight: 400; color: var(--muted); font-size: 0.85em; }}
  .legend {{ margin-top: 6px; color: var(--muted); font-size: 12px; line-height: 1.6; }}
  .eliminated-line {{ font-size: 13px; color: var(--muted); margin: 6px 0 4px; }}
  .empty {{ color: var(--muted); font-size: 14px; font-style: italic; }}
  .scenarios {{ margin-top: 26px; border-top: 2px solid var(--border); padding-top: 14px; }}
  .scenarios > h2 {{ font-size: 17px; margin: 0 0 6px; }}
  .team-cards {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); gap: 14px; }}
  .team-card {{ border: 1px solid var(--border); border-radius: 8px; overflow: hidden; background: var(--panel); }}
  .team-card-head {{ display: flex; align-items: center; gap: 6px; padding: 6px 10px; font-weight: 700; font-size: 14px; }}
  .team-card-head .logo {{ background: rgba(255,255,255,0.85); border-radius: 50%; padding: 1px; }}
  .tc-rec {{ margin-left: auto; font-size: 12px; font-weight: 600; opacity: 0.9; }}
  .stake-item {{ padding: 8px 10px; border-top: 1px solid var(--border); }}
  .stake-item:first-of-type {{ border-top: none; }}
  .stake-head {{ display: flex; align-items: center; gap: 8px; margin-bottom: 4px; }}
  .stake-tag {{ font-size: 10px; font-weight: 800; letter-spacing: 0.05em; padding: 1px 6px; border-radius: 4px; color: #fff; }}
  .stake-tag.clinch {{ background: #16a34a; }}
  .stake-tag.elim {{ background: #dc2626; }}
  .stake-label {{ font-weight: 700; font-size: 13px; flex: 1; }}
  .stake-body {{ font-size: 13px; line-height: 1.6; }}
  .case-list {{ margin: 2px 0; padding-left: 18px; color: var(--muted); }}
  .chance {{ display: inline-flex; align-items: center; gap: 5px; font-size: 12px; font-weight: 800; font-variant-numeric: tabular-nums; flex: none; }}
  .chance-ring {{ width: 16px; height: 16px; border-radius: 50%; flex: none;
    background: conic-gradient(currentColor calc(var(--p) * 1%), rgba(127,127,127,0.35) 0);
    -webkit-mask: radial-gradient(circle, transparent 4.5px, #000 5px); mask: radial-gradient(circle, transparent 4.5px, #000 5px); }}
  .cond {{ display: inline-block; padding: 1px 10px; border-radius: 999px; font-weight: 700; color: #fff; }}
  .cond strong {{ color: #fff !important; }}
  .cond-met {{ background: #16a34a; }} .cond-met::before {{ content: "\\2713 "; }}
  .cond-failed {{ background: #dc2626; }} .cond-failed::before {{ content: "\\2717 "; }}
  .cond-met-elim {{ background: #dc2626; }} .cond-met-elim::before {{ content: "\\2713 "; }}
  .cond-failed-elim {{ background: #16a34a; }} .cond-failed-elim::before {{ content: "\\2717 "; }}
  .scores-hero {{ display: flex; align-items: baseline; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 22px; }}
  .scores-hero h2 {{ font-family: "Oswald", -apple-system, Segoe UI, Roboto, Arial, sans-serif; font-size: 30px; font-weight: 700; text-transform: uppercase; margin: 0; }}
  .scores-date {{ color: var(--muted); font-size: 14px; }}
  .scores-date a {{ color: var(--muted); }}
  .scoreboard-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }}
  @media (max-width: 1250px) {{ .scoreboard-grid {{ grid-template-columns: repeat(3, 1fr); }} }}
  @media (max-width: 900px) {{ .scoreboard-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
  @media (max-width: 520px) {{ .scoreboard-grid {{ grid-template-columns: 1fr; }} }}
  .game-card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; display: flex; flex-direction: column; }}
  .game-accent {{ height: 4px; flex: none; }}
  .game-card-inner {{ padding: 12px 14px 14px; flex: 1; display: flex; flex-direction: column; }}
  .game-status {{ display: flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); margin-bottom: 9px; }}
  .game-status.live {{ color: #ef4444; }}
  .live-blip {{ width: 9px; height: 9px; border-radius: 50%; background: #ef4444; flex: none; animation: live-pulse 1.6s infinite; }}
  @media (prefers-reduced-motion: reduce) {{ .live-blip {{ animation: none; }} }}
  @keyframes live-pulse {{ 0% {{ box-shadow: 0 0 0 0 rgba(239,68,68,0.55); }} 70% {{ box-shadow: 0 0 0 7px rgba(239,68,68,0); }} 100% {{ box-shadow: 0 0 0 0 rgba(239,68,68,0); }} }}
  .matchup {{ display: flex; flex-direction: column; gap: 6px; }}
  .team-line {{ display: flex; align-items: center; gap: 4px; font-size: 15px; font-weight: 600; }}
  .team-line .logo {{ width: 22px; height: 22px; }}
  .team-line.lost {{ opacity: 0.55; font-weight: 500; }}
  .team-nick {{ flex: 1; }}
  .team-rec {{ font-size: 12px; font-weight: 400; color: var(--muted); margin-left: 3px; }}
  .sog {{ font-size: 11px; color: var(--muted); margin-right: 8px; font-variant-numeric: tabular-nums; }}
  .team-score {{ font-family: "Oswald", -apple-system, Segoe UI, Roboto, Arial, sans-serif; font-size: 21px; font-weight: 700; font-variant-numeric: tabular-nums; min-width: 1.3em; text-align: right; }}
  .score-detail {{ margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); }}
  .last-play {{ font-size: 12px; line-height: 1.45; }}
  .wp-block {{ margin-top: 10px; }}
  .wp-label {{ font-size: 10.5px; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); margin-bottom: 3px; }}
  .wp-row {{ display: flex; align-items: center; gap: 7px; }}
  .wp-pct {{ font-size: 12px; font-weight: 700; font-variant-numeric: tabular-nums; min-width: 32px; }}
  .wp-row .wp-pct:last-child {{ text-align: right; }}
  .wp-track {{ flex: 1; display: flex; height: 8px; border-radius: 4px; overflow: hidden; gap: 2px; background: var(--text); box-shadow: 0 0 0 1px var(--border); }}
  .wp-fill {{ height: 100%; min-width: 2px; }}
  footer {{ margin-top: 30px; color: var(--muted); font-size: 12px; }}
  .page-nav {{ display: flex; gap: 4px; margin-bottom: 10px; border-bottom: 1px solid var(--border); flex-wrap: wrap; }}
  .page-nav a {{ display: inline-block; padding: 6px 14px; font-size: 14px; font-weight: 600; color: var(--muted); text-decoration: none; border-bottom: 2px solid transparent; margin-bottom: -1px; }}
  .page-nav a.active {{ color: var(--text); border-bottom-color: var(--accent); }}
  .ticker {{ border: 1px solid var(--border); border-radius: 6px; background: var(--panel); margin: 10px 0 16px; padding: 2px 0; max-height: 168px; overflow-y: auto; }}
  .ticker-row {{ display: flex; align-items: center; gap: 8px; padding: 5px 12px; font-size: 13px; }}
  .ticker-row + .ticker-row {{ border-top: 1px solid var(--border); }}
  .ticker-time {{ font-family: monospace; font-size: 11px; color: var(--muted); flex: none; }}
  .ticker-row.clinch .msg {{ color: var(--accent); }}
  .ticker-row.eliminated .msg {{ color: #dc2626; }}
  .clinch-panel {{ margin-bottom: 18px; }}
  .clinch-div {{ font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin: 4px 0 2px; }}
  .clinch-team-row {{ display: flex; align-items: center; gap: 4px; padding: 4px 2px; border-bottom: 1px solid var(--border); font-size: 14px; }}
  .clinch-team-name {{ flex: 1; }}
  .clinch-badges {{ display: flex; gap: 4px; }}
  .clinch-badge {{ display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px; border-radius: 10px; font-size: 11.5px; font-weight: 700; }}
  .clinch-badge.div {{ background: #1d4ed8; color: #fff; }}
  .clinch-badge.wc {{ background: var(--accent); color: #1a1200; width: 30px; }}
  .clinch-badge.out {{ background: #9ca3af; color: #111; }}
  .clinch-badge.empty {{ background: transparent; }}
  .division-divider {{ border-top: 2px dashed var(--accent); margin: 6px 0; }}
  .bracket-wrap {{ overflow-x: auto; margin-top: 10px; }}
  .bracket-simple {{ display: grid; grid-template-columns: 1fr 1fr; gap: 24px; min-width: 640px; }}
  .bracket-league-label {{ font-size: 13px; font-weight: 800; letter-spacing: 0.06em; text-transform: uppercase; margin-bottom: 6px; }}
  .bracket-div {{ margin-bottom: 12px; }}
  .bracket-div-name {{ font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin-bottom: 4px; }}
  .series {{ display: flex; flex-direction: column; gap: 3px; padding: 5px; border: 1px solid var(--border); border-radius: 8px; margin-bottom: 8px; background: var(--panel); }}
  .bracket-box {{ display: flex; align-items: center; gap: 6px; height: 30px; padding: 0 8px; border-radius: 6px; font-size: 13px; font-weight: 700; overflow: hidden; white-space: nowrap; }}
  .bracket-box.lost {{ opacity: 0.45; }}
  .bracket-box.tbd {{ background: var(--border); color: var(--muted); }}
  .bracket-seed {{ display: inline-flex; align-items: center; justify-content: center; min-width: 26px; height: 18px; padding: 0 4px; border-radius: 9px; background: rgba(255,255,255,0.35); font-size: 10.5px; flex: none; }}
  .bracket-right {{ margin-left: auto; display: inline-flex; align-items: center; gap: 6px; flex: none; }}
  .series-wins {{ font-family: "Oswald", sans-serif; font-size: 17px; }}
  .bracket-rounds {{ display: grid; grid-template-columns: repeat(4, minmax(170px, 1fr)); gap: 16px; min-width: 760px; align-items: center; }}
  .bracket-hdr {{ font-size: 11.5px; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); text-align: center; margin-bottom: 6px; }}
</style>
</head>
<body>
<header>
  <div><h1>NHL Playoff Picture</h1></div>
  <div class="btn-group"><button id="theme-toggle"></button></div>
</header>
<nav class="page-nav">
  <a href="/" class="{a_standings}">Standings</a>
  <a href="/scores" class="{a_scores}">Scores</a>
  <a href="/picture" class="{a_picture}">Playoff Picture</a>
  <a href="/clinch" class="{a_clinch}">Clinch Board</a>
</nav>
<div class="meta">{season_label} &middot; updated {updated} &middot; refreshing in <span id="countdown">{refresh}s</span> {error}</div>
{ticker}
{body}
<footer>Data: NHL (api-web.nhle.com) &middot; polled every {poll}s, page reloads every {refresh}s</footer>
<script>
function applyTheme(theme) {{
  document.documentElement.setAttribute('data-theme', theme);
  document.getElementById('theme-toggle').textContent = theme === 'dark' ? 'Light' : 'Dark';
  try {{ localStorage.setItem('nhlPlayoffTheme', theme); }} catch (e) {{}}
}}
document.getElementById('theme-toggle').addEventListener('click', function() {{
  var current = document.documentElement.getAttribute('data-theme') || 'light';
  applyTheme(current === 'dark' ? 'light' : 'dark');
}});
applyTheme(document.documentElement.getAttribute('data-theme') || 'light');
(function() {{ var R = {refresh}; var el = document.getElementById('countdown'); var K = 'refreshAt';
  // one refresh time per app, kept in the browser, so changing tabs doesn't restart the count
  var at = 0; try {{ at = +localStorage.getItem(K) || 0; }} catch (e) {{}}
  var now = Date.now(); if (at <= now || at > now + R * 1000) {{ at = now + R * 1000; try {{ localStorage.setItem(K, at); }} catch (e) {{}} }}
  function tick() {{ var s = Math.max(0, Math.ceil((at - Date.now()) / 1000)); if (el) el.textContent = s + 's';
    if (s === 0) {{ try {{ localStorage.setItem(K, Date.now() + R * 1000); }} catch (e) {{}} location.reload(); }} }}
  tick(); setInterval(tick, 1000); }})();
</script>
</body>
</html>
"""


def render_ticker(data):
    if not cache.events or data is None:
        return ""
    rows = "".join(
        f'<div class="ticker-row {e["kind"]}">{logo(data["teams"], e["tid"])}<span class="ticker-time">{esc(e["time"])}</span>'
        f'<span class="msg"><b>{esc(e["nick"])}</b> {esc(e["text"])}</span></div>'
        for e in cache.events)
    return f'<div class="ticker">{rows}</div>'


def render_page(active, body_fn, **kwargs):
    data, updated, error = cache.snapshot()
    error_html = f'&middot; <span style="color:#dc2626">last poll error: {esc(error)}</span>' if error else ""
    if data is None:
        body = '<p class="empty">Loading the season from the NHL&hellip; (the first load works out every team\'s playoff math, give it a moment)</p>'
        team_css, season_label = "", ""
    else:
        body = body_fn(data, **kwargs)
        team_css = team_color_css(data["teams"])
        s = str(data["season"] or "")
        season_label = f"{s[:4]}-{s[6:]} season" if len(s) == 8 else ""
    return PAGE_TEMPLATE.format(
        refresh=PAGE_REFRESH_SECONDS, poll=POLL_SECONDS, updated=updated, error=error_html,
        team_css=team_css, season_label=season_label, ticker=render_ticker(data), body=body,
        a_standings="active" if active == "standings" else "", a_scores="active" if active == "scores" else "",
        a_picture="active" if active == "picture" else "", a_clinch="active" if active == "clinch" else "",
    )


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                page = render_page("standings", render_standings)
            elif url.path == "/scores":
                data = cache.snapshot()[0]
                day = data["today"] if data else E.eastern_today()
                want = query.get("date", [day])[0]
                try:
                    datetime.strptime(want, "%Y-%m-%d")
                    day = want
                except ValueError:
                    pass
                page = render_page("scores", render_scores, day=day)
            elif url.path == "/picture":
                page = render_page("picture", render_picture)
            elif url.path == "/clinch":
                page = render_page("clinch", render_clinch)
            else:
                self.send_response(404)
                self.end_headers()
                return
        except Exception:
            traceback.print_exc()
            self.send_response(500)
            self.end_headers()
            return
        body = page.encode("utf-8")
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
    print(f"NHL playoff picture at {url}")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    server.serve_forever()


if __name__ == "__main__":
    main()
