"""Super alphas: a combination of the account's own submitted alphas, one submission a day.

BRAIN (18 Nov, HT52122 has the SUPER_ALPHA permission, YO50689 not yet):
  * simulation type SUPER with a `selection` expression (which submitted alphas take part) and a
    `combo` expression (how they are weighted); no `regular` code at all
  * selection variables that exist: turnover, self_correlation, prod_correlation, operator_count,
    long_count (sharpe, fitness, region, datacategory do not)
  * submission needs a FULL simulation, a selection and a combo description of >= 100 chars each,
    SELF_CORRELATION and PROD_CORRELATION computed and PASS, and SUPER_SUBMISSION (limit 1 a day)
  * first runs, USA TOP3000, selection limit 20: combo_a(alpha) on all alphas Sharpe 3.9; keeping
    alphas with self_correlation < 0.4 and turnover < 0.3, combo_a over 500 days, Sharpe 5.8
    fitness 7.5. A combination of many alphas earns far above one alpha's numbers, so the single
    alpha caps (fitness <= 6) don't apply here; BRAIN's own checks and correlation decide.

Per account and day (config accounts.<id>.super = {"enabled": true, "dry_run": true}), inside
autosubmit, so it stays the single submitter:
  1. stop if BRAIN's SUPER_SUBMISSION shows today's super alpha already in
  2. simulate the grid variants (selection x combo x scope) not simulated in the last few days
  3. newest first, then best fitness: descriptions, fresh check, every check PASS (warnings only on
     competition/osmosis/theme), correlation PASS; submit one
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

from .brain import BASE, AuthRequired, Brain

SCHEMA = """
create table if not exists super_alphas (
    account text, alpha_id text, selection text, combo text, settings text,
    sharpe real, fitness real, turnover real, checks text, status text default 'simulated',
    detail text, created_at timestamp default current_timestamp, updated_at timestamp,
    primary key (account, alpha_id));
"""
SELECTIONS = ("and(self_correlation < 0.4, turnover < 0.3)",
              # 24 Nov: every alpha of the scope; EUR D1 has exactly the 10 BRAIN needs, and any filter
              # left fewer (MP6rpMJk: EUR, all 10, Sharpe 5.42, prod 0.696)
              "1",
              # 24 Nov: outside wpoamxdQ's pool (self < 0.4, turnover < 0.3): self-correlation with it
              # drops to ~0.5; the production filter keeps what the production pool lacks
              "and(self_correlation >= 0.4, prod_correlation < 0.6)",
              "and(turnover >= 0.2, prod_correlation < 0.6)",
              "and(self_correlation < 0.5, prod_correlation < 0.5)",
              # 21 Nov: other subsets of the USA D1 pool than wpoamxdQ's (self < 0.4, turnover < 0.3),
              # since only USA D1 has the 10 component alphas BRAIN needs (EUR D1 has 9)
              "and(prod_correlation < 0.6, turnover > 0.1)",
              "and(operator_count < 5, self_correlation < 0.5)")
COMBOS = ('combo_a(alpha, nlength=500)', 'combo_a(alpha, mode="algo2")')
# 20 Nov: after wpoamxdQ (USA D1) every stored USA D1 variant came back as its twin (prod 0.93,
# self 0.85); a super alpha combines the submitted alphas of its own region/delay, so other
# scopes give different super alphas, and the value factor rewards region/delay diversity
SCOPES = (("USA", 1, "TOP3000"), ("USA", 0, "TOP3000"), ("EUR", 1, "TOP2500"), ("GLB", 1, "TOP3000"),
          ("ASI", 1, "MINVOL1M"))
SELECTION_LIMIT = 20
FRESH_DAYS = 5                       # simulated variants older than this are simulated again
OK_WARNINGS = {"MATCHES_COMPETITION", "OSMOSIS_ALLOCATION", "MATCHES_THEMES", "MATCHES_PYRAMID"}
MUST_PASS = ("SELF_CORRELATION", "PROD_CORRELATION")
MIN_DESCRIPTION = 100
BLIND_TRIES = 2                      # submits per pass with correlation unknown; BRAIN's submit checks decide
MAX_CORRELATION = 0.7                # BRAIN's self/prod correlation limit
# 20 Nov: /check and the correlation endpoints answered none of the 5 stored variants all
# afternoon; 5 min on each in turn found nothing and the new grid never ran. Short waits now,
# and the grid no longer waits for the old variants to be settled.
CHECK_WAIT = 60
CORRELATION_WAIT = 60
# 5 Dec: variants BRAIN refused were kept as 'simulated' and sent again pass after pass (17 refusals
# at self-correlation ~0.99 since 24 Nov, j2apYeno and xAvLr1rn on 2 and 3 Dec), and after FRESH_DAYS
# the grid simulated a submitted variant again, a twin of it. Refused variants are now failed and
# not simulated again for FAILED_DAYS; a submitted variant's key is never simulated again.
FAILED_DAYS = 14


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def settings(region: str = "USA", universe: str = "TOP3000", delay: int = 1, limit: int = SELECTION_LIMIT) -> dict:
    return {"instrumentType": "EQUITY", "region": region, "universe": universe, "delay": delay, "decay": 0,
            "neutralization": "SUBINDUSTRY", "truncation": 0.08, "pasteurization": "ON", "unitHandling": "VERIFY",
            "nanHandling": "OFF", "selectionHandling": "POSITIVE", "selectionLimit": limit, "language": "FASTEXPR",
            "visualization": False, "simulationMode": "FULL"}


# ── descriptions (>= 100 chars each, written from the expressions, never guessed) ──────────
_COND = {
    "self_correlation": "correlation with my other submitted alphas",
    "prod_correlation": "correlation with the alphas already in BRAIN's production pool",
    "turnover": "daily turnover",
    "operator_count": "number of operators",
    "long_count": "number of long positions",
}
_CMP = {"<": "below", "<=": "at most", ">": "above", ">=": "at least"}


def _conditions(selection: str) -> list[str]:
    out = []
    for var, op, val in re.findall(r"(\w+)\s*(<=|>=|<|>)\s*([\d.]+)", selection):
        if var in _COND:
            out.append(f"{_COND[var]} {_CMP[op]} {val}")
    return out


def describe(selection: str, combo: str, st: dict) -> tuple[str, str]:
    conds = _conditions(selection)
    who = (f"my own submitted {st.get('region', 'USA')} delay-{st.get('delay', 1)} alphas "
           f"({st.get('universe', 'TOP3000')})")
    if conds:
        sel = (f"Selection: from {who}, keep only those with {' and '.join(conds)}, up to "
               f"{st.get('selectionLimit', SELECTION_LIMIT)} of them. ")
    else:
        sel = f"Selection: all of {who}, up to {st.get('selectionLimit', SELECTION_LIMIT)} of them. "
    why = []
    if re.search(r"(self|prod)_correlation\s*<", selection):
        why.append("low correlation means each component carries a different signal, so the combination "
                   "diversifies risk instead of repeating one idea")
    if re.search(r"turnover\s*<", selection):
        why.append("capping turnover keeps trading costs down")
    if re.search(r"turnover\s*>", selection):
        why.append("a turnover floor favours faster-trading components that the slower ones don't already cover")
    if re.search(r"operator_count\s*<", selection):
        why.append("few operators keeps to simple expressions, which are less likely to be overfit")
    sel += ("; ".join(why) or "combining many alphas diversifies risk instead of repeating one idea").capitalize() + "."
    n = re.search(r"nlength\s*=\s*(\d+)", combo)
    m = re.search(r"mode\s*=\s*[\"'](\w+)[\"']", combo)
    days = n.group(1) if n else "250"
    cmb = (f"Combination: combo_a weights each selected alpha by balancing its historical return against "
           f"its variability over the most recent {days} trading days"
           + (f" (weighting scheme {m.group(1)})" if m else "")
           + ". Components that earned steadily get more weight and noisy ones less, and the weighted sum "
             "of their positions is the super alpha.")
    return sel, cmb


# ── simulation ────────────────────────────────────────────────────────────────
def simulate(brain: Brain, selection: str, combo: str, st: dict, max_wait: int = 1800) -> dict:
    r = brain._req("POST", f"{BASE}/simulations", json={"type": "SUPER", "settings": st,
                                                        "selection": selection, "combo": combo})
    sim = brain._poll(r.headers["Location"], max_wait=max_wait)
    if "alpha" not in sim:
        raise RuntimeError(f"super simulation failed: {sim.get('status')} {sim.get('message', '')}")
    return brain.alpha(sim["alpha"])


def _key(selection: str, combo: str, st: dict) -> tuple:
    return selection, combo, st.get("region"), st.get("delay"), st.get("universe")


def simulate_grid(conn, brain: Brain, account: str, st: dict | None = None, selections=SELECTIONS,
                  combos=COMBOS, workers: int = 3, log=print, scopes=SCOPES, missing_only: bool = False) -> int:
    """selection x combo, in one scope (st) or in every scope of `scopes`. missing_only: skip the
    variants already simulated (any status) in the last FRESH_DAYS days."""
    migrate(conn)
    sts = [st] if st else [settings(region=r, delay=d, universe=u) for r, d, u in scopes]
    jobs = [(s, c, x) for x in sts for s in selections for c in combos]
    if missing_only:
        have = {_key(r["selection"], r["combo"], json.loads(r["settings"] or "{}")) for r in conn.execute(
            f"""select selection, combo, settings from super_alphas where account=? and (
                  status='submitted'
                  or (status='failed' and alpha_id not like 'err-%'
                      and created_at >= datetime('now', '-{FAILED_DAYS} days'))
                  or (created_at >= datetime('now', '-{FRESH_DAYS} days')
                      and not (status='failed' and detail like '%At least 10 component%'
                               and created_at < datetime('now', '-1 day'))))""", (account,))}
        # a scope refused for having < 10 submitted alphas is tried again after a day, not FRESH_DAYS:
        # HT52122's EUR D1 reached 10 on 23 Nov, two days after its variants were refused
        jobs = [j for j in jobs if _key(*j) not in have]

    def one(job):
        try:
            return job, simulate(brain, job[0], job[1], job[2])
        except AuthRequired:
            raise
        except Exception as e:
            return job, e

    n = 0
    with ThreadPoolExecutor(workers) as ex:
        for (sel, combo, st), a in ex.map(one, jobs):
            if isinstance(a, Exception):
                log(f"  super {st['region']} D{st['delay']} {sel} | {combo}: {str(a)[:150]}")
                if "ERROR" in str(a):
                    # e.g. "At least 10 component alphas are required" (21 Nov: every scope but USA D1):
                    # kept as failed so the grid resends it only after FRESH_DAYS, not every pass
                    import hashlib
                    fake = "err-" + hashlib.md5(repr(_key(sel, combo, st)).encode()).hexdigest()[:12]
                    conn.execute("""insert or replace into super_alphas(account, alpha_id, selection, combo, settings,
                                        status, detail, updated_at) values (?,?,?,?,?,'failed',?,current_timestamp)""",
                                 (account, fake, sel, combo, json.dumps(st), str(a)[:300]))
                    conn.commit()
                continue
            i = a.get("is") or {}
            conn.execute("""insert or replace into super_alphas(account, alpha_id, selection, combo, settings, sharpe,
                                fitness, turnover, checks, status, updated_at)
                            values (?,?,?,?,?,?,?,?,?,'simulated',current_timestamp)""",
                         (account, a["id"], sel, combo, json.dumps(st), i.get("sharpe"), i.get("fitness"),
                          i.get("turnover"), json.dumps(i.get("checks") or [])))
            conn.commit()
            log(f"  super {a['id']} {st['region']} D{st['delay']} sharpe {i.get('sharpe')} fitness {i.get('fitness')} "
                f"TO {i.get('turnover')} | {sel} | {combo}")
            n += 1
    return n


def refused_checks(res: dict) -> dict:
    """{check name: (result, value)} for the checks a refused submission names as FAIL / PENDING / ERROR.
    Brain.submit gives them either as "NAME=RESULT" strings or as BRAIN's own body."""
    out = {}
    for c in ((res.get("body") or {}).get("is") or {}).get("checks") or []:
        if c.get("result") in ("FAIL", "PENDING", "ERROR"):
            out[c.get("name")] = (c["result"], c.get("value"))
    refused = res.get("refused")
    for x in refused if isinstance(refused, list) else []:
        n, _, r = str(x).partition("=")
        if r in ("FAIL", "PENDING", "ERROR"):
            out.setdefault(n, (r, None))
    return out


def judge(checks: list[dict]) -> tuple[str, str]:
    """('ok' | 'wait' | 'fail', reason) for a super submission from BRAIN's /check items."""
    ch = {c.get("name"): c for c in checks or []}
    sub = ch.get("SUPER_SUBMISSION") or {}
    if sub.get("value") is not None and sub.get("limit") is not None and sub["value"] >= sub["limit"]:
        return "done_today", f"SUPER_SUBMISSION {sub['value']}/{sub['limit']}"
    for n in MUST_PASS:
        res = (ch.get(n) or {}).get("result")
        if res in (None, "PENDING"):
            return "wait", f"{n} {res or 'missing'}"
    bad = sorted(n for n, c in ch.items() if c.get("result") == "FAIL"
                 or (c.get("result") in ("WARNING", "PENDING") and n not in OK_WARNINGS))
    if bad:
        return "fail", "not passing: " + ", ".join(f"{n}={ch[n].get('result')}:{ch[n].get('value')}" for n in bad)
    return "ok", ""


def correlations(brain: Brain, aid: str, max_wait: int = CORRELATION_WAIT) -> dict:
    """Max self and prod correlation from BRAIN's correlation endpoints. 19 Nov: /check kept both
    PENDING for 13 hours until they were requested; then they came back in under 20 s (self 0.48,
    prod 0.64) while /check still said PENDING."""
    out = {}
    for kind in ("self", "prod"):
        try:
            j = brain._poll(f"{BASE}/alphas/{aid}/correlations/{kind}", max_wait=max_wait)
            # 24 Nov: the first EUR super alpha (MP6rpMJk) got self max None with no records at
            # all: there is nothing of its kind to collide with, which is a pass, not unknown
            out[kind] = 0.0 if j.get("max") is None and "records" in j and not j["records"] else j.get("max")
        except AuthRequired:
            raise
        except Exception:
            out[kind] = None
    return out


def run_account(conn, account: str, dry_run: bool, brain: Brain | None = None, log=None,
                st: dict | None = None) -> dict:
    from . import cookies as ck
    migrate(conn)
    log = log or (lambda *a, **k: None)
    if brain is None:
        brain = Brain.from_cookie(ck.load_cookie(account)) if account in ck.saved_accounts() else None
    if brain is None or not brain.is_authenticated():
        return {"status": "waiting_login"}
    fresh = lambda: conn.execute(
        f"""select * from super_alphas where account=? and status='simulated'
            and created_at >= datetime('now', '-{FRESH_DAYS} days')
            order by created_at desc, fitness desc""", (account,)).fetchall()
    simulated = simulate_grid(conn, brain, account, st, log=lambda m: log("super_sim", detail=m.strip()),
                              missing_only=True)
    rows = fresh()
    blind = 0
    for row in rows:
        aid = row["alpha_id"]
        sel_d, combo_d = describe(row["selection"], row["combo"], json.loads(row["settings"] or "{}"))
        assert len(sel_d) >= MIN_DESCRIPTION and len(combo_d) >= MIN_DESCRIPTION
        if not dry_run:
            brain._req("PATCH", f"{BASE}/alphas/{aid}", json={
                "selection": {"code": row["selection"], "description": sel_d},
                "combo": {"code": row["combo"], "description": combo_d}})
        try:
            c = brain.check(aid, max_wait=CHECK_WAIT)
        except AuthRequired:
            raise
        except Exception:                # timeout, or BRAIN's rate limit (24 Nov 17:08: "rate limited too
            c = None                     # long" on /check ended the lane): treat as still running
        checks = (c.get("is") or {}).get("checks") or [] if c else [
            {"name": n, "result": "PENDING"} for n in MUST_PASS]
        if dry_run:   # without descriptions BRAIN fails the two length checks; judge as if they were set
            checks = [x for x in checks if not x.get("name", "").endswith("DESCRIPTION_LENGTH")]
        verdict, why = judge(checks)
        if c is None:
            why = "BRAIN check still running"
        conn.execute("update super_alphas set checks=coalesce(?, checks), detail=?, updated_at=current_timestamp "
                     "where account=? and alpha_id=?", (json.dumps(checks) if c else None, why or "ok", account, aid))
        conn.commit()
        if verdict == "done_today":
            log("super_quota", aid, why)
            return {"status": "quota_full", "submitted": 0, "simulated": simulated}
        if verdict == "fail":
            conn.execute("update super_alphas set status='failed' where account=? and alpha_id=?", (account, aid))
            conn.commit()
            log("super_skip", aid, why)
            continue
        if verdict == "wait":
            corr = correlations(brain, aid)
            known = [v for v in corr.values() if v is not None]
            if known and max(known) >= MAX_CORRELATION:
                # too close to what is already submitted: retrying never helps, let new variants come
                conn.execute("update super_alphas set status='failed', detail=? where account=? and alpha_id=?",
                             (f"correlations {corr}", account, aid))
                conn.commit()
                log("super_skip", aid, f"correlations {corr} >= {MAX_CORRELATION}; dropped")
                continue
            if None in corr.values():
                # 24 Nov: under throttling BRAIN answered neither /check nor the correlation endpoints
                # for hours. Submitting makes BRAIN run the same checks itself and refuse on a failure,
                # so try it for the best few each pass instead of waiting
                if blind >= BLIND_TRIES:
                    log("super_skip", aid, f"{why}; correlations {corr}; next run")
                    continue
                blind += 1
                why = f"{why}; correlations unknown {corr}; submitting so BRAIN checks it"
            else:
                # /check lags behind the correlation endpoints: both are under the limit, so try; a
                # refusal from BRAIN only moves on to the next variant
                why = f"/check still PENDING, correlations self {corr['self']} prod {corr['prod']}"
            log("super_try", aid, why)
        if dry_run:
            log("super_dry_run", aid, f"would submit super alpha: sharpe {row['sharpe']} fitness {row['fitness']} "
                f"| {row['selection']} | {row['combo']}")
            return {"status": "done", "submitted": 0, "would_submit": aid, "simulated": simulated}
        try:
            res = brain.submit(aid)
        except AuthRequired:
            raise
        except Exception as e:
            res = {"submitted": False, "refused": f"error: {str(e)[:150]}"}
        if not res.get("submitted"):
            bad = refused_checks(res)
            failed = {n: v for n, (r, v) in bad.items() if r == "FAIL"}
            log("super_submit_failed", aid, res)
            if "SUPER_SUBMISSION" in failed:
                return {"status": "quota_full", "submitted": 0, "simulated": simulated}
            # a FAIL (self-correlation with a submitted super alpha, turnover...) won't pass on a retry;
            # only PENDING checks or an HTTP error leave the variant for the next pass
            why = "refused: " + (", ".join(f"{n}={r}:{v}" for n, (r, v) in bad.items()) or str(res.get("refused"))[:200])
            conn.execute(f"update super_alphas set {'status=' + repr('failed') + ', ' if failed else ''}detail=?, "
                         "updated_at=current_timestamp where account=? and alpha_id=?", (why, account, aid))
            conn.commit()
            continue
        conn.execute("update super_alphas set status='submitted', detail=?, updated_at=current_timestamp "
                     "where account=? and alpha_id=?", (f"{res.get('dateSubmitted')}", account, aid))
        conn.commit()
        log("super_submitted", aid, f"sharpe {row['sharpe']} fitness {row['fitness']} | {row['selection']} | {row['combo']}")
        return {"status": "done", "submitted": 1, "simulated": simulated}
    return {"status": "done", "submitted": 0, "simulated": simulated}
