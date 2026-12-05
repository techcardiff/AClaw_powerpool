"""Tiered funnel for regular and ATOM alphas: fix the check that failed.

Our regular near misses almost all fail LOW_SUB_UNIVERSE_SHARPE: the signal earns
in small, illiquid names (switching to TOP1000 cut Sharpe from ~2.4 to ~1.2).
Settings sweeps can't fix where an alpha makes money, so the funnel changes the
expression for that check and only uses settings where settings are the cause:

  sub-universe sharpe   trade liquid names only, TOP1000
  concentrated weight   rank(), truncation 0.05
  low fitness/turnover  ts_decay_linear smoothing, higher decay
  low sharpe only       other neutralizations
  self-correlation, faded last-2y edge   stop: no change fixes these

Power Pool near misses outside USA (pp_parents): results that pass the Power Pool rules
but sit below the quality bar on Sharpe or fitness, and results above the bar whose only
Power Pool problem is LOW_SUB_UNIVERSE_SHARPE (BRAIN refuses those). They get INDUSTRY
neutralization only. 47 runs to 1 Nov: smoothing (decay 10, ts_decay_linear 5) cost
0.2-0.26 Sharpe and 0.1 fitness in GLB, trading larger names only cost 0.65 Sharpe,
truncation 0.05 changed nothing and MARKET neutralization cost 0.13; INDUSTRY was about
neutral on average, improved 2 of 10, and gave 9qxKPxmq (submitted 31 Oct).

Each parent gets each fix at most once (tried expression+settings pairs are
skipped) and fixes can stack up to MAX_DEPTH levels.
"""
from __future__ import annotations

import json
import sqlite3

from .expr import analyze
from .pp import MAX_OPS
from .verdict import quality_gate, regular_verdict, verdict

MAX_DEPTH = 2
LIQUID_ONLY = 0.3            # trade only names above this adv20 rank
PP_MIN_SHARPE = 1.1          # Power Pool near misses worth retrying
PP_GAPS = ("sharpe ", "fitness ", "turnover ")   # quality-bar gaps a neutralization can close
PP_MAX_FIELDS = 3
GROUPS = {"market", "sector", "industry", "subindustry", "country", "exchange"}
SUB_FAIL = "sub-universe sharpe (BRAIN refuses the submission)"


def _depth(conn: sqlite3.Connection, resim_id: int) -> int:
    d, rid = 0, resim_id
    while rid is not None and d < 10:
        row = conn.execute("select parent_resim_id, purpose from resims where id=?", (rid,)).fetchone()
        if row is None or not (row[1] or "").startswith(("funnel", "tune")):
            break
        d, rid = d + 1, row[0]
    return d


def fixes(expr: str, settings: dict, fails: list[str], checks: dict) -> list[tuple[str, str, dict]]:
    """Candidate (why, expression, settings) fixes for one result, best first."""
    if "SELF_CORRELATION" in fails:
        return []
    two_y = (checks.get("LOW_2Y_SHARPE") or {})
    if two_y.get("result") == "FAIL" and (two_y.get("value") or 0) < 1.0:
        return []
    out: list[tuple[str, str, dict]] = []
    s = dict(settings)
    if "LOW_SUB_UNIVERSE_SHARPE" in fails:
        # all funnel runs to 30 Oct: trade-liquid-only fixed the check in 23 of 133 and kept
        # the bar in 19; size-bucket neutralization fixed 3 of 132 (dropped); TOP1000 fixed
        # 103 of 116 but halved Sharpe, so none stayed above the bar
        out.append(("liquidity: trade liquid names only",
                    f"trade_when(rank(adv20) > {LIQUID_ONLY}, {expr}, -1)", s))
        if s.get("universe") == "TOP3000":
            out.append(("liquidity: TOP1000 universe", expr, dict(s, universe="TOP1000")))
    if "CONCENTRATED_WEIGHT" in fails:
        out.append(("concentration: rank()", f"rank({expr})", s))
        if (s.get("truncation") or 0.08) > 0.05:
            out.append(("concentration: truncation 0.05", expr, dict(s, truncation=0.05)))
    if "LOW_FITNESS" in fails or "HIGH_TURNOVER" in fails:
        out.append(("turnover: ts_decay_linear 5", f"ts_decay_linear({expr}, 5)", s))
        if (s.get("decay") or 0) < 10:
            out.append(("turnover: decay 10", expr, dict(s, decay=10)))
    if fails and set(fails) <= {"LOW_SHARPE"}:
        for nn in ("INDUSTRY", "SECTOR"):
            if s.get("neutralization") != nn:
                out.append((f"sharpe: neutralization {nn}", expr, dict(s, neutralization=nn)))
    return [o for o in out if analyze(o[1]).ok]


def _pp_shape(expr: str) -> bool:
    a = analyze(expr)
    return a.ok and a.n_ops <= MAX_OPS and len(a.names - GROUPS) <= PP_MAX_FIELDS


def pp_fixes(expr: str, settings: dict, sub_fail: bool = False) -> list[tuple[str, str, dict]]:
    """INDUSTRY neutralization for a Power Pool near miss (sub_fail: one failing only the
    sub-universe check); nothing when it already uses INDUSTRY."""
    if settings.get("neutralization") == "INDUSTRY" or not _pp_shape(expr):
        return []
    why = "pp liquidity" if sub_fail else "pp sharpe"
    return [(f"{why}: neutralization INDUSTRY", expr, dict(settings, neutralization="INDUSTRY"))]


def pp_parents(conn: sqlite3.Connection, account: str, theme=None) -> list[sqlite3.Row]:
    """Non-USA results that pass the Power Pool rules but miss the quality bar only on
    Sharpe, fitness or turnover; best Sharpe x fitness first. With `theme`: only results in its
    region(s) that match it, judged against the theme bar (THEME_BAR)."""
    from . import theme as th
    rows = conn.execute("""select r.*, c.region as cregion, c.id as cid, c.fields from resims r join candidates c
                           on c.id = r.candidate_id where r.account=? and r.status='done' and c.region<>'USA'
                             and r.sharpe >= ? order by r.sharpe * r.fitness desc limit 200""",
                        (account, PP_MIN_SHARPE)).fetchall()
    out = []
    for r in rows:
        st = json.loads(r["settings"] or "{}")
        if theme is not None and not (r["cregion"] in theme.regions
                                      and th.theme_names(r["checks"], theme, r["cregion"], st.get("delay"))):
            continue
        v, why = verdict(r["sharpe"], r["checks"])
        gaps = quality_gate(r["sharpe"], r["fitness"], r["turnover"], r["checks"], returns=r["returns"],
                            universe=st.get("universe"), theme_match=theme is not None)
        near_bar = gaps and all(g.startswith(PP_GAPS) and "implausible" not in g for g in gaps)
        if ((v == "pp_ok" and near_bar) or (v == "not_pp" and why == [SUB_FAIL] and not gaps)) \
                and _depth(conn, r["id"]) < MAX_DEPTH:
            out.append(r)
    return out


def parents(conn: sqlite3.Connection, account: str, scope: tuple[str, int] | None = None) -> list[sqlite3.Row]:
    """Finished results worth fixing: regular near misses, best Sharpe first.
    scope (region, delay): only results in that region and delay (regular_focus)."""
    where, args = "", [account]
    if scope is not None:
        where, args = " and c.region=? and c.delay=?", [account, scope[0], scope[1]]
    rows = conn.execute(f"""select r.*, c.region as cregion, c.id as cid, c.fields from resims r join candidates c
                            on c.id = r.candidate_id where r.account=? and r.status='done' and r.sharpe >= 1.2{where}
                            order by r.sharpe desc limit 400""", args).fetchall()
    return [r for r in rows if regular_verdict(r["checks"])[0] == "near" and _depth(conn, r["id"]) < MAX_DEPTH]


def tried(conn: sqlite3.Connection, account: str) -> set[tuple[str, str]]:
    return {(e.replace(" ", ""), st) for e, st in conn.execute("select expr, settings from resims where account=?", (account,))}


def _candidate_for(conn: sqlite3.Connection, parent: sqlite3.Row, expr: str, why: str) -> int:
    """A changed expression needs its own candidate row (region/delay/universe come from the parent)."""
    if expr == parent["expr"]:
        return parent["candidate_id"]
    p = conn.execute("select * from candidates where id=?", (parent["candidate_id"],)).fetchone()
    s = analyze(expr)
    key = f"{p['region']}|{p['delay']}|{s.canonical}"
    conn.execute("""insert or ignore into candidates(key, expr, region, delay, universe, neutralization, decay, truncation,
                        n_ops, fields, categories, datasets, single_category, single_dataset, problems, n_seen, sources,
                        reasoning, family, flags, status, parent_id, depth)
                    values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'[]',1,?,?,?,'[]','funnel',?,?)""",
                 (key, expr, p["region"], p["delay"], p["universe"], p["neutralization"], p["decay"], p["truncation"],
                  s.n_ops, p["fields"], p["categories"], p["datasets"], p["single_category"], p["single_dataset"],
                  json.dumps([f"funnel:{parent['alpha_id']}"]), f"{why} (from {parent['alpha_id']})",
                  p["family"], p["id"], (p["depth"] or 0) + 1))
    return conn.execute("select id from candidates where key=?", (key,)).fetchone()[0]


def _regular_fixes(p) -> list[tuple[str, str, dict]]:
    checks = {c.get("name"): c for c in json.loads(p["checks"] or "[]") or []}
    return fixes(p["expr"], json.loads(p["settings"]), regular_verdict(p["checks"])[1], checks)


def _pp_fixes(p) -> list[tuple[str, str, dict]]:
    return pp_fixes(p["expr"], json.loads(p["settings"]), sub_fail=verdict(p["sharpe"], p["checks"])[1] == [SUB_FAIL])


def next_jobs(conn: sqlite3.Connection, account: str, room: int, budget=None,
              power_pool: bool = False, theme=None, scope: tuple[str, int] | None = None
              ) -> list[tuple[int, str, str, dict, int]]:
    """Up to `room` (candidate_id, purpose, expr, settings, parent_resim_id) jobs from the best parent
    that still has untried fixes. `budget` (lanes.Budget) caps parents on used-up fields.
    power_pool: fix Power Pool near misses outside USA (pp_parents) instead of regular ones.
    scope (region, delay): regular near misses in that scope only (regular_focus)."""
    seen = tried(conn, account)
    total = room
    for p in (pp_parents(conn, account, theme) if power_pool else parents(conn, account, scope)):
        room = min(total, budget.room(p)) if budget is not None else total
        if room <= 0:
            continue
        jobs = []
        for why, expr, st in (_pp_fixes if power_pool else _regular_fixes)(p):
            if (expr.replace(" ", ""), json.dumps(st)) in seen:
                continue
            jobs.append((_candidate_for(conn, p, expr, why), f"funnel: {why}", expr, st, p["id"]))
            if len(jobs) >= room:
                break
        if jobs:
            if budget is not None:
                budget.take(p, len(jobs))
            conn.commit()
            return jobs
    return []
