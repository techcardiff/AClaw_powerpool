"""Continuous miner: Lane A first, Lane C in spare capacity.

  python -m ppminer run --account HT52122 --hours 8 --max-sims 300

Each cycle:
  1. Qwen revises explore ideas that showed some signal (revise.py) and tops up explore and
     theme ideas, in a background thread while steps 2-3 run (its ideas feed the next pass)
  2. build a batch: Lane A (PP inventory) + a share of Lane C (regular alphas,
     incl. settings sweeps of near misses); Lane C fills whatever Lane A leaves
  3. simulate the batch in parallel on BRAIN
  4. recheck pending checks, rebuild the pick list, write descriptions for new picks
  5. nothing left to simulate -> Qwen explores more fresh datasets
When the session expires it waits for a new login (dashboard / cookie grab /
Telegram) and carries on; unfinished jobs are put back, not lost.
Nothing is ever submitted by the runner.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import cookies as ck
from . import lanes, marketx, revise, transfer
from .brain import AuthRequired, Brain, settings_for, summarize
from .catalog import Catalog
from .fields import block
from .pp import submit_expr
from .verdict import regular_verdict, verdict

LOGIN_POLL_SECONDS = 300
# BRAIN's /check sometimes never finishes; waiting its full 15 minutes held up whole cycles
# (27 Oct: twice ~15 min in auto-submit). A result whose check is still running is saved
# without checks and rechecked later (after_batch), like a PENDING check.
CHECK_WAIT_SECONDS = 180
# submit passes (autosubmit and regular lanes): every candidate's /check gets a short first wait,
# then the ones BRAIN hadn't finished get a second, longer one at the end of the pass, within a
# budget. 20 Nov: waiting 3 min on each of ~30 pending picks in turn took HT52122's whole
# afternoon pass and its session expired before anything was submitted.
CHECK_FIRST_WAIT = 45
CHECK_SECOND_WAIT = 150
SECOND_SWEEP_BUDGET = 20 * 60

# BRAIN's own failures, not the alpha's: its generic "error while running the simulation.
# Please try again" (27 Oct 16:00-18:40: ~340 sims, whole multi-simulations of any content,
# both accounts) and CANCELLED (siblings of a child that errored). Such a job is put back
# up to MAX_RETRIES times; an alpha error (invalid field, wrong inputs...) stays an error.
TRANSIENT = re.compile(r"Please try again|CANCELLED|rate limited too long")
MAX_RETRIES = 3
# "Your simulation probably took too much resource": one heavy alpha makes BRAIN stop the
# whole multi-simulation and every child reports it (2 Nov: 25 such errors, 10 at once).
# Those children are resent in halves until the heavy one is alone; only it stays an error.
# (From Song's songjianalpha, commit 814bf67.)
RESOURCE = re.compile(r"too much resource", re.I)
SIBLING = re.compile(r"too much resource|CANCELLED", re.I)
CANCELLED = re.compile(r"CANCELLED")
# a batch whose sims nearly all failed this way means BRAIN is struggling: the account
# waits instead of burning the retries of the next batch too
PAUSE_SHARE = 0.9
PAUSE_SECONDS = 20 * 60


def sweeps(items, log_late=None):
    """Two-sweep check order. Yields (item, wait, again): first every item with CHECK_FIRST_WAIT and
    a list `again` to append the item to when its check is still running; then those items once more
    with CHECK_SECOND_WAIT (again is None) until SECOND_SWEEP_BUDGET runs out. log_late(item) is
    called for the ones the budget leaves for the next pass."""
    again: list = []
    for it in list(items):
        yield it, CHECK_FIRST_WAIT, again
    deadline = time.time() + SECOND_SWEEP_BUDGET
    for it in again:
        if time.time() > deadline:
            if log_late:
                log_late(it)
            continue
        yield it, CHECK_SECOND_WAIT, None


def checked(brain: Brain, alpha: dict, wait: int | None = None) -> dict:
    """summarize() with BRAIN's checks, or without them when /check runs past the cap."""
    try:
        return summarize(alpha, brain.check(alpha["id"], max_wait=wait or CHECK_WAIT_SECONDS))
    except TimeoutError:
        return summarize(alpha)


def requeue_failed(conn, row, msg: str) -> bool:
    """Put a job back that failed on BRAIN's side; False when it is the alpha's error or
    the job already had MAX_RETRIES tries. Lane A/C jobs are deleted so the next batch
    picks the candidate (or the funnel fix) again; manual jobs (lane M) go back in the queue."""
    if not TRANSIENT.search(msg or ""):
        return False
    key = (row["account"], row["candidate_id"], row["expr"])
    n = (conn.execute("select n from sim_retries where account=? and candidate_id=? and expr=?", key).fetchone() or [0])[0]
    if n >= MAX_RETRIES:
        return False
    conn.execute("""insert into sim_retries(account, candidate_id, expr, n, last_error) values (?,?,?,1,?)
                    on conflict(account, candidate_id, expr) do update set n=n+1, last_error=excluded.last_error,
                    updated_at=current_timestamp""", key + (msg[:300],))
    if row["lane"] == "M":
        conn.execute("update resims set status='queued' where id=?", (row["id"],))
    else:
        conn.execute("delete from resims where id=?", (row["id"],))
    return True


def paused_until(conn, account: str) -> float:
    row = conn.execute("select value from runner_state where key=?", (f"brain_pause:{account}",)).fetchone()
    return float(json.loads(row[0])) if row else 0.0


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def _brain(account: str) -> Brain | None:
    if account not in ck.saved_accounts():
        return None
    b = Brain.from_cookie(ck.load_cookie(account))
    return b if b.is_authenticated() else None


def _enqueue(conn, account, lane, purpose, cand_id, expr, settings, parent=None) -> int:
    return conn.execute("""insert into resims(candidate_id, account, expr, settings, status, lane, purpose, parent_resim_id)
                           values (?,?,?,?,'queued',?,?,?)""",
                        (cand_id, account, expr, json.dumps(settings), lane, purpose, parent)).lastrowid


PURPOSE = {"explore": "explore", "rewrite": "rewrite", "template": "template", "transfer": "transfer"}


def _focus_list(focus) -> list[dict]:
    """regular_focus as parsed (lanes.parse_focuses): None, one focus dict, or a list of them."""
    return [] if not focus else focus if isinstance(focus, list) else [focus]


def focus_jobs(conn, account: str, room: int, focus: dict, others: list[str], budget) -> list[int]:
    """regular_focus: regular-alpha work in one region/delay, first fixes of that scope's regular
    near misses (funnel), then untested ideas there. Lane C, purpose 'focus ...'."""
    from . import funnel
    scope = (focus["region"], focus["delay"])
    tag = f"{focus['region']}/{focus['delay']}"
    ids = []
    for cid, purpose, expr, st, parent in funnel.next_jobs(conn, account, min(3, room), budget, scope=scope):
        ids.append(_enqueue(conn, account, "C", f"focus {tag} {purpose}", cid, expr, st, parent))
    for r in lanes.lane_focus(conn, account, room - len(ids), *scope, others, budget):
        ids.append(_enqueue(conn, account, "C", f"focus {tag} regular {PURPOSE.get(r['status'], 'harvest')}",
                            r["id"], submit_expr(r["expr"], r["sharpe"]), settings_for(r)))
    return ids


def build_batch(conn, account: str, size: int, c_share: float, others: list[str] = (), theme=None,
                focus: dict | None = None) -> list[int]:
    from . import funnel
    # manual jobs from the Search page run first, in the order they were queued
    ids = [r[0] for r in conn.execute("""select id from resims where account=? and status='queued' and lane='M'
                                          order by id limit ?""", (account, size))]
    size -= len(ids)
    if size <= 0:
        return ids
    from .llm import up
    # template / used-up-field caps for the whole batch; with Qwen down there are no new
    # ideas, so templates may fill it (8-9 Nov: batches shrank to 1-4 alphas, then stopped)
    budget = lanes.Budget(conn) if up() else lanes.Budget(conn, templates=size)
    total = size
    for f in _focus_list(focus):  # regular_focus shares first; what they can't fill goes to the lanes below
        got = focus_jobs(conn, account, min(size, max(1, round(total * f["share"]))), f, others, budget)
        ids += got
        size -= len(got)
        if size <= 0:
            conn.commit()
            return ids
    n_c = max(1, round(size * c_share))
    rows_a = lanes.lane_a(conn, account, size - n_c, others, theme, budget)
    for r in rows_a:
        purpose = PURPOSE.get(r["status"], "harvest")
        ids.append(_enqueue(conn, account, "A", purpose, r["id"], submit_expr(r["expr"], r["sharpe"]), settings_for(r)))
    room = size - len([r for r in rows_a])
    # Lane C part 1: the tiered funnel fixes the failing check of the best near miss, and
    # smooths the best Power Pool result outside USA that sits below the quality bar
    # The theme's own near misses go first: from 3 to 6 Nov the funnel ran 1 GLB fix, as the best
    # near miss of any region (nearly always USA/EUR) took the slot every batch
    for pp, th_ in ((True, theme), (True, None), (False, None)):
        if th_ is not None and not th_.regions:
            continue
        for cid, purpose, expr, st, parent in funnel.next_jobs(conn, account, min(3, room), budget, power_pool=pp,
                                                               theme=th_):
            ids.append(_enqueue(conn, account, "C", purpose, cid, expr, st, parent))
            room -= 1
    # Lane C part 2: harvested regular-grade alphas (not already in this batch via Lane A)
    in_batch = {r["id"] for r in rows_a}
    for r in lanes.lane_c(conn, account, max(0, room) + len(in_batch), others):
        if room <= 0:
            break
        if r["id"] in in_batch or budget.room(r) <= 0:
            continue
        budget.take(r)
        ids.append(_enqueue(conn, account, "C", "harvest-regular", r["id"], submit_expr(r["expr"], r["sharpe"]), settings_for(r)))
        room -= 1
    # slots Lane C couldn't fill go back to Lane A
    if room > 0:
        taken = {r["id"] for r in rows_a} | in_batch
        for r in lanes.lane_a(conn, account, room, others, theme, budget, skip_ids=taken):
            if room <= 0:
                break
            purpose = PURPOSE.get(r["status"], "harvest")
            ids.append(_enqueue(conn, account, "A", purpose, r["id"], submit_expr(r["expr"], r["sharpe"]), settings_for(r)))
            room -= 1
    conn.commit()
    return ids


MULTISIM_SIZE = 10          # BRAIN takes up to 10 alphas per multi-simulation


def _chunks(rows: dict, ids: list[int]) -> list[list[int]]:
    """Group jobs into multi-simulations of up to 10 with the same region/universe/delay."""
    groups: dict[tuple, list[int]] = {}
    for i in ids:
        st = json.loads(rows[i]["settings"])
        groups.setdefault((st.get("region"), st.get("universe"), st.get("delay")), []).append(i)
    return [g[k:k + MULTISIM_SIZE] for g in groups.values() for k in range(0, len(g), MULTISIM_SIZE)]


def _bare_fail(a) -> bool:
    return isinstance(a, Exception) and str(a).strip() == "simulation failed: FAIL"


def run_jobs(conn, brain: Brain, account: str, ids: list[int], workers: int, slots: int = 2,
             extra: list[dict] | None = None, mx=None) -> dict:
    """Simulate a batch as BRAIN multi-simulations, `slots` of them in flight (up to 10
    alphas each). DB writes stay on this thread; results are saved as each one lands.
    `extra` (market exploration, saved to markets.db via `mx`) is submitted after the
    batch, so it runs in the first slot that frees up."""
    rows = {i: conn.execute("select * from resims where id=?", (i,)).fetchone() for i in ids}

    def check_one(a):
        # BRAIN's /check takes ~1 min per alpha; one at a time it held each account to
        # ~55 results/hour (2 Nov), so a chunk's checks run `workers` at a time
        if isinstance(a, Exception):
            return a
        try:
            return checked(brain, a)
        except AuthRequired:
            raise
        except Exception as e:
            return e

    def simulate(items, top=True):
        """One entry per item: the alpha or its Exception. Whole-chunk failures BRAIN gives no
        alpha-specific reason for are split up so the innocent alphas still get results."""
        try:
            alphas = brain.multi_simulate(items)
        except AuthRequired:
            raise
        except Exception as e:
            if top and (len(items) == 1 or not RESOURCE.search(str(e))):
                raise
            alphas = [e] * len(items)
        if len(items) > 1 and all(_bare_fail(a) for a in alphas):
            # BRAIN sometimes fails a whole multi-simulation with a bare FAIL and no reason
            # (23 of 24 such chunks, 31 Oct - 2 Nov, had no real error in them); one at a
            # time each alpha gets its result or its own error message
            with ThreadPoolExecutor(max(1, workers)) as cx:
                return list(cx.map(lambda it: brain.multi_simulate([it])[0], items))
        cancelled = [k for k, a in enumerate(alphas) if isinstance(a, Exception) and CANCELLED.search(str(a))]
        if len(items) > 1 and cancelled and len(cancelled) < len(items) \
                and not any(isinstance(a, Exception) and RESOURCE.search(str(a)) for a in alphas):
            # one alpha's error (e.g. a non-group as a group input) gets the rest CANCELLED; they
            # went back to the queue for a later batch (2-3 Nov: 344). Resend them now, without it.
            log(f"  BRAIN: {len(cancelled)} of {len(items)} cancelled next to a failing alpha; resending them")
            for k, a in zip(cancelled, simulate([items[k] for k in cancelled], top=False)):
                alphas[k] = a
            return alphas
        if len(items) > 1 and any(isinstance(a, Exception) and RESOURCE.search(str(a)) for a in alphas):
            redo = [k for k, a in enumerate(alphas) if isinstance(a, Exception) and SIBLING.search(str(a))]
            half = (len(redo) + 1) // 2
            log(f"  BRAIN: multi-simulation of {len(items)} too heavy; resending {len(redo)} in groups of "
                f"{half} and {len(redo) - half}")
            for part in (redo[:half], redo[half:]):
                if part:
                    for k, a in zip(part, simulate([items[k] for k in part], top=False)):
                        alphas[k] = a
        return alphas

    def sim_chunk(chunk):
        alphas = simulate([(rows[i]["expr"], json.loads(rows[i]["settings"])) for i in chunk])
        with ThreadPoolExecutor(max(1, workers)) as cx:
            return list(zip(chunk, cx.map(check_one, alphas)))

    def sim_extra(jobs):
        alphas = brain.multi_simulate([(j["expr"], j["settings"]) for j in jobs])
        with ThreadPoolExecutor(max(1, workers)) as cx:
            return list(zip(jobs, cx.map(check_one, alphas)))

    stats = {"done": 0, "error": 0, "requeued": 0, "retry": 0, "pp_ok": 0, "reg_ok": 0, "market": 0}
    expired = False
    chunks = _chunks(rows, ids)
    with ThreadPoolExecutor(max(1, slots)) as ex:
        futs = {}
        for chunk in chunks:
            for i in chunk:
                conn.execute("update resims set status='running' where id=?", (i,))
            futs[ex.submit(sim_chunk, chunk)] = chunk
        conn.commit()
        extra_fu = ex.submit(sim_extra, extra) if extra and mx is not None else None
        if extra_fu:
            futs[extra_fu] = None
        for fu in as_completed(futs):
            if fu is extra_fu:
                try:
                    for j, res in fu.result():
                        marketx.record(mx, j["id"], res)
                        stats["market"] += not isinstance(res, Exception)
                        if not isinstance(res, Exception):
                            chk = json.dumps(res.get("checks"))
                            log(f"  [X] {j['settings']['region']} {res['alpha_id']} sh={res['sharpe']} to={res['turnover']} "
                                f"PP={verdict(res['sharpe'], chk)[0]} REG={regular_verdict(chk)[0]} | {j['expr'][:70]}")
                except AuthRequired:
                    expired = True
                except Exception as e:
                    for j in extra:
                        marketx.record(mx, j["id"], e)
                    log(f"  [X] market multi-simulation failed: {str(e)[:140]}")
                continue
            chunk = futs[fu]
            try:
                results = fu.result()
            except AuthRequired:
                expired = True
                for i in chunk:
                    conn.execute("delete from resims where id=?", (i,))  # retried after the next login
                stats["requeued"] += len(chunk)
                conn.commit()
                continue
            except Exception as e:                                     # the whole multi-simulation failed
                results = [(i, e) for i in chunk]
            for i, s in results:
                r = rows[i]
                if isinstance(s, Exception):
                    msg = str(s)
                    if requeue_failed(conn, r, msg):
                        conn.commit()
                        stats["retry"] += 1
                        continue
                    conn.execute("update resims set status='error', error=? where id=?", (msg[:500], i))
                    if m := re.search(r"Invalid data field (\w+)", msg):
                        block(conn, account, m.group(1), "BRAIN: invalid data field")
                    conn.commit()
                    stats["error"] += 1
                    log(f"  [{r['lane']}] #{r['candidate_id']} error: {re.sub('<[^>]+>', '', msg)[:140]}")
                    continue
                conn.execute("""update resims set alpha_id=?, sharpe=?, fitness=?, turnover=?, returns=?, drawdown=?,
                                checks=?, pp_corr=?, status='done' where id=?""",
                             (s["alpha_id"], s["sharpe"], s["fitness"], s["turnover"], s["returns"], s["drawdown"],
                              json.dumps(s.get("checks")), s.get("pp_corr"), i))
                conn.commit()            # save each result as it lands; an interrupted batch keeps its finished sims
                chk = json.dumps(s.get("checks"))
                pv, rv = verdict(s["sharpe"], chk)[0], regular_verdict(chk)[0]
                stats["done"] += 1
                stats["pp_ok"] += pv == "pp_ok"
                stats["reg_ok"] += rv == "reg_ok"
                log(f"  [{r['lane']}] #{r['candidate_id']} {s['alpha_id']} sh={s['sharpe']} to={s['turnover']} "
                    f"PP={pv} REG={rv} ({r['purpose']})")
    conn.commit()
    stats["expired"] = expired
    return stats


def do_revisions(conn, catalog, account: str, limit: int, workers: int = 4, theme=None) -> int:
    rows = revise.todo(conn, account, theme)[:limit]
    added = 0
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(revise.revise, _ro(conn), catalog, account, r, theme): r for r in rows}
        for fu in as_completed(futs):
            r = futs[fu]
            try:
                revs = fu.result()
            except Exception as e:
                revise.mark(conn, r["id"], False, f"error: {e}")
                continue
            n = revise.save(conn, catalog, r, revs)
            revise.mark(conn, r["id"], n > 0, f"{n} revisions kept of {len(revs)}" if revs else "dropped: no signal")
            added += n
    return added


def _ro(conn):
    path = _db_path(conn)
    # handed to a worker thread (one connection per job), so not tied to the creating thread
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def after_batch(conn, catalog, brain: Brain, account: str) -> int:
    """Recheck pending PP checks, rebuild picks, describe new picks. Returns number of picks."""
    from .describe import describe, save as save_desc
    from .picks import build, fetch_pnl, passing
    from . import ppcorr
    from .verdict import quality_gate
    fallbacks = 0
    for r in conn.execute("select * from resims where account=? and status='done' and lane is not null", (account,)).fetchall():
        if verdict(r["sharpe"], r["checks"])[0] == "pending":
            s = checked(brain, brain.alpha(r["alpha_id"]))
            if "checks" not in s:
                continue                     # check still running at BRAIN: stays pending for the next pass
            checks = s.get("checks") or []
            # BRAIN often never fills POWER_POOL_CORRELATION in /check; for alphas strong enough
            # to submit, estimate it from correlations/self (limited per cycle: one call each)
            if (ppcorr.needs_fallback(checks) and fallbacks < 12
                    and not quality_gate(r["sharpe"], r["fitness"], r["turnover"], json.dumps(checks),
                                         universe=json.loads(r["settings"] or "{}").get("universe"))):
                fallbacks += 1
                try:
                    checks = ppcorr.fill(brain, conn, r["alpha_id"], checks, account)
                except Exception as e:
                    log(f"  correlations/self for {r['alpha_id']} failed: {e}")
            conn.execute("update resims set checks=? where id=?", (json.dumps(checks), r["id"]))
            # commit each one: auto-submit runs this beside mining, and an open write held
            # across BRAIN calls locked the other threads out ("database is locked")
            conn.commit()
    if fallbacks:
        log(f"[{account}] Power Pool correlation estimated from correlations/self for {fallbacks} alphas")
    rows = passing(conn, account)
    fetch_pnl(conn, brain, account, [r["alpha_id"] for r in rows])
    picks = build(conn, account)
    from .llm import up
    for p in picks if up() else []:          # drafts need Qwen; auto-submit has a fallback
        cid = p["row"]["candidate_id"]
        if conn.execute("select 1 from descriptions where candidate_id=?", (cid,)).fetchone():
            continue
        try:
            save_desc(conn, cid, describe(conn.execute("select * from candidates where id=?", (cid,)).fetchone(), catalog))
        except Exception as e:
            log(f"  describe #{cid} failed: {e}")
    return len(picks)


def explore_delay0(conn, catalog, account: str, regions: list[str], per_region: int = 3, min_queue: int = 10,
                   theme=None, others: list[str] = ()) -> int:
    """Qwen ideas at delay 0 in accounts.<id>.delay0_regions (24 Nov: HT52122's USA D0 had 7 submitted
    alphas, 3 short of counting for Osmosis, and only 9 candidates because nothing mined delay 0).
    Needs that region's delay-0 fields, which the scheduler syncs alongside."""
    from .explore import explore, fresh_datasets, save as save_explore
    added = 0
    usable = lanes.usable_ideas(conn, account, others)
    for region in regions:
        if usable.get(f"{region}/0", 0) >= min_queue:
            continue
        for ds in fresh_datasets(conn, account, region, delay=0)[:per_region]:
            try:
                added += save_explore(conn, ds, explore(_ro(conn), catalog, account, ds, region, delay=0, theme=theme),
                                      region, delay=0)
            except Exception as e:
                log(f"  explore {region} D0/{ds['dataset']} failed: {e}")
    return added


def explore_regions(conn, catalog, account: str, regions: list[str], per_region: int = 3, min_queue: int = 10,
                    theme=None, others: list[str] = ()) -> int:
    """Keep a small stock of explore ideas Lane A can use, in every region the account has synced."""
    from .explore import explore, fresh_datasets, save as save_explore
    added = 0
    usable = lanes.usable_ideas(conn, account, others)
    for region in regions:
        if usable.get(region, 0) >= min_queue:
            continue
        for ds in fresh_datasets(conn, account, region)[:per_region]:
            try:
                added += save_explore(conn, ds, explore(_ro(conn), catalog, account, ds, region, theme=theme), region)
            except Exception as e:
                log(f"  explore {region}/{ds['dataset']} failed: {e}")
    return added


def proven_theme_datasets(conn, account: str, theme, region: str) -> list[sqlite3.Row]:
    """The account's datasets (account_datasets rows) in `region` that already gave genuine theme
    matches (Power Pool rules passed, theme rule matched), most matches first; among equals, the
    one with fewest untested explore ideas first, so new ideas spread over them."""
    from . import theme as th
    hits: dict[str, int] = {}
    for checks, settings, sharpe, datasets in conn.execute(
            """select r.checks, r.settings, r.sharpe, c.datasets from resims r join candidates c on c.id = r.candidate_id
               where r.account=? and r.status='done' and c.region=? and r.sharpe >= 1""", (account, region)):
        if verdict(sharpe, checks)[0] == "pp_ok" and th.theme_names(checks, theme, region, json.loads(settings).get("delay")):
            for d in json.loads(datasets or "[]"):
                hits[d] = hits.get(d, 0) + 1
    if not hits:
        return []
    queued = {d: n for d, n in conn.execute(
        """select json_each.value, count(*) from candidates c, json_each(c.datasets) where c.status='explore' and c.region=?
             and not exists (select 1 from resims r where r.candidate_id=c.id and r.account=?) group by 1""", (region, account))}
    rows = conn.execute(f"select * from account_datasets where account=? and region=? and dataset in ({','.join('?' * len(hits))})",
                        (account, region, *hits)).fetchall()
    return sorted(rows, key=lambda r: (-hits[r["dataset"]], queued.get(r["dataset"], 0)))


def theme_ideas(conn, catalog, account: str, theme, others: list[str] = (), min_queue: int = 20,
                per_pass: int = 4, proven: int = 2) -> int:
    """Keep enough usable Qwen ideas in the theme's region(s) for Lane A's theme share (about half
    a batch): first on datasets that already gave this account theme matches, then on new ones.
    Templates used to fill it (1,582 GLB ones to 3 Nov, no theme match); from 3 to 6 Nov only new
    datasets were explored, and 420 such GLB ideas gave 1 Power Pool pass, against 23 of 1,059
    before, when proven datasets like analyst_revision_horizons (omEAbKjn) were still in play."""
    from .explore import explore, fresh_datasets, save as save_explore
    added = 0
    usable = lanes.usable_ideas(conn, account, others)
    for region in sorted(theme.regions):
        if usable.get(region, 0) >= min_queue:
            continue
        picks = proven_theme_datasets(conn, account, theme, region)[:proven]
        picks += fresh_datasets(conn, account, region)[:max(0, per_pass - len(picks))]
        for ds in picks:
            try:
                added += save_explore(conn, ds, explore(_ro(conn), catalog, account, ds, region, theme=theme), region)
            except Exception as e:
                log(f"  explore {region}/{ds['dataset']} failed: {e}")
    return added


def proven_regular_datasets(conn, account: str, region: str, delay: int = 1) -> list[sqlite3.Row]:
    """The account's datasets in region/delay that gave regular-grade or near-regular results
    (Sharpe >= 1.58 and fitness >= 1), most such results first, fewest untested ideas first."""
    hits: dict[str, int] = {}
    for (datasets,) in conn.execute(
            """select c.datasets from resims r join candidates c on c.id = r.candidate_id where r.account=?
                 and r.status='done' and c.region=? and c.delay=? and r.sharpe >= ? and r.fitness >= ?""",
            (account, region, delay, lanes.REGULAR_SHARPE, lanes.REGULAR_FITNESS)):
        for d in json.loads(datasets or "[]"):
            hits[d] = hits.get(d, 0) + 1
    if not hits:
        return []
    queued = {d: n for d, n in conn.execute(
        """select json_each.value, count(*) from candidates c, json_each(c.datasets) where c.status='explore'
             and c.region=? and c.delay=? and not exists (select 1 from resims r where r.candidate_id=c.id and r.account=?)
           group by 1""", (region, delay, account))}
    rows = conn.execute(f"""select * from account_datasets where account=? and region=? and delay=?
                            and dataset in ({','.join('?' * len(hits))})""", (account, region, delay, *hits)).fetchall()
    return sorted(rows, key=lambda r: (-hits[r["dataset"]], queued.get(r["dataset"], 0)))


def focus_ideas(conn, catalog, account: str, focus: dict, others: list[str] = (), min_queue: int = 15,
                per_pass: int = 3) -> int:
    """Keep untested ideas in the regular_focus scope: Qwen with the regular goal, on datasets that
    already gave regular-grade results there, then on unexplored ones (5 Dec: GLB had none left
    for either account and only 1-2 unexplored datasets)."""
    from .explore import explore, fresh_datasets, save as save_explore
    region, delay = focus["region"], focus["delay"]
    if len(lanes.lane_focus(conn, account, min_queue, region, delay, others)) >= min_queue:
        return 0
    picks = proven_regular_datasets(conn, account, region, delay)[:per_pass]
    picks += fresh_datasets(conn, account, region, delay)[:max(0, per_pass - len(picks))]
    added = 0
    for ds in picks:
        try:
            added += save_explore(conn, ds, explore(_ro(conn), catalog, account, ds, region, delay=delay,
                                                    goal="regular"), region, delay)
        except Exception as e:
            log(f"  explore {region}/{ds['dataset']} (regular focus) failed: {e}")
    return added


def _db_path(conn) -> str:
    return conn.execute("pragma database_list").fetchone()[2]


def prepare(conn, catalog, account: str, regions, others, theme, delay0=(), focus=None) -> None:
    """The idea part of a pass: shape ideas (gen.py), then Qwen's revisions, explore ideas,
    market copies and theme ideas; shape ideas only, more of them, while Qwen is down."""
    from .llm import up
    if not up():
        # 8-9 Nov: Qwen down and nothing left to simulate; fixed shapes on untried fields instead
        from . import gen
        try:
            n = gen.top_up(conn, catalog, account, regions, others, theme)
        except Exception as e:
            n = {}
            log(f"[{account}] shape ideas: {e}")
        log(f"[{account}] Qwen server not answering; shape ideas: "
            + (", ".join(f"{k} {v}" for k, v in n.items()) or "none needed"))
        return
    from . import gen
    try:                         # shape ideas beside Qwen's (no Qwen time; 2.6% vs 3.1% pass rate, 8-10 Nov)
        n = gen.alongside(conn, catalog, account, regions, others, theme)
        if n:
            log(f"[{account}] shape ideas beside Qwen: " + ", ".join(f"{k} {v}" for k, v in n.items()))
    except Exception as e:
        log(f"[{account}] shape ideas: {e}")
    added = do_revisions(conn, catalog, account, limit=8, theme=theme)
    if added:
        log(f"[{account}] Qwen revisions: {added} new explore variants")
    n = explore_regions(conn, catalog, account, list(regions), theme=theme, others=others)
    if n:
        log(f"[{account}] Qwen explore: {n} new ideas across {', '.join(regions)}")
    if delay0:
        n = explore_delay0(conn, catalog, account, list(delay0), others=others)
        if n:
            log(f"[{account}] Qwen explore delay 0: {n} new ideas in {', '.join(delay0)}")
    try:
        n = transfer.ideas(conn, catalog, account)
    except Exception as e:
        n = 0
        log(f"[{account}] market transfer: {e}")
    if n:
        log(f"[{account}] {n} strong USA ideas copied to other markets")
    if theme is not None and theme.regions:
        n = theme_ideas(conn, catalog, account, theme, others)
        if n:
            log(f"[{account}] theme {theme.name}: {n} new Qwen ideas")
    for f in _focus_list(focus):
        n = focus_ideas(conn, catalog, account, f, others)
        if n:
            log(f"[{account}] regular focus {f['region']}/{f['delay']}: {n} new Qwen ideas")


def _prepare_safe(path: str, catalog, account: str, regions, others, theme, delay0=(), focus=None) -> None:
    """prepare() in its own thread, on its own connection (sqlite connections stay in their thread)."""
    from .db import connect
    c = connect(path)
    try:
        prepare(c, catalog, account, regions, others, theme, delay0, focus)
    except Exception as e:
        log(f"[{account}] Qwen ideas: {e}")
    finally:
        c.close()


def cycle(conn, catalog, account: str, *, batch: int = 8, workers: int = 4, c_share: float = 0.375, slots: int = 2,
          regions: list[str] = ("USA",), others: list[str] = (), sims_left: int = 10**9,
          market_regions: list[str] | None = None, theme=None, delay0: list[str] = (),
          focus: dict | None = None) -> dict:
    """One round for one account: revise, top up explore ideas, simulate a batch, refresh picks."""
    brain = _brain(account)
    if brain is None:
        lanes.set_state(conn, status="waiting_login", account=account)
        return {"status": "waiting_login", "sims": 0}
    if paused_until(conn, account) > time.time():
        return {"status": "paused", "sims": 0}
    # Qwen tops up ideas for the NEXT pass while this one simulates: run first, it took
    # 5-7 min of every ~33 min pass (7 Nov) with nothing simulating
    prep = threading.Thread(target=_prepare_safe, name=f"qwen-{account}", daemon=True,
                            args=(_db_path(conn), catalog, account, regions, others, theme, delay0, focus))
    prep.start()
    try:
        return _pass(conn, catalog, brain, account, prep, batch=batch, workers=workers, c_share=c_share,
                     slots=slots, others=others, sims_left=sims_left, market_regions=market_regions, theme=theme,
                     focus=focus)
    finally:
        prep.join()          # never two Qwen threads for one account, even after an error


def _pass(conn, catalog, brain, account, prep, *, batch, workers, c_share, slots, others, sims_left,
          market_regions, theme, focus=None) -> dict:
    ids = build_batch(conn, account, min(batch, sims_left), c_share, others, theme, focus)
    if not ids:                  # nothing queued yet (first pass, or Qwen fell behind): wait for it
        prep.join()
        ids = build_batch(conn, account, min(batch, sims_left), c_share, others, theme, focus)
    if not ids:
        return {"status": "empty", "sims": 0}
    lanes.set_state(conn, status="simulating", account=account, batch=len(ids))
    log(f"[{account}] batch of {len(ids)}: " + ", ".join(f"{k}={v}" for k, v in _lane_counts(conn, ids).items()))
    extra, mx = [], None
    if market_regions:          # template alphas in other markets, in the slot the batch leaves free
        mx = marketx.connect()
        try:
            extra = marketx.next_chunk(conn, mx, account, market_regions)
        except Exception as e:
            log(f"[{account}] market exploration: {e}")
        if extra:
            log(f"[{account}] market exploration: {len(extra)} template alphas in {extra[0]['settings']['region']}")
    st = run_jobs(conn, brain, account, ids, workers, slots, extra, mx)
    if prep.is_alive():
        log(f"[{account}] batch simulated; waiting for Qwen to finish the next pass's ideas")
    if st["expired"]:
        return {"status": "waiting_login", "sims": st["done"] + st["error"]}
    n_picks = after_batch(conn, catalog, brain, account)
    lanes.set_state(conn, status="idle", account=account, last_batch=st, picks=n_picks)
    log(f"[{account}] batch done: {st} | picks {n_picks}")
    if st["retry"] >= PAUSE_SHARE * len(ids):
        lanes.set_state(conn, **{f"brain_pause:{account}": time.time() + PAUSE_SECONDS})
        log(f"[{account}] BRAIN failed {st['retry']}/{len(ids)} sims on its side; pausing {PAUSE_SECONDS // 60} min")
    return {"status": "ok", "sims": st["done"] + st["error"]}


def run(db_path: str, catalog_dir: str, account: str, hours: float, max_sims: int, batch: int = 8,
        workers: int = 4, c_share: float = 0.25, regions: list[str] = ("USA",), others: list[str] = ()) -> None:
    from .db import connect
    conn = connect(db_path)
    lanes.migrate(conn)
    catalog = Catalog(catalog_dir)
    catalog.add_account_fields(conn, account)
    conn.execute("delete from resims where account=? and (status='running' or (status='queued' and coalesce(lane,'')<>'M'))",
                 (account,))  # stale from a crash; queued manual jobs are kept
    conn.commit()
    t_end, sims, synced = time.time() + hours * 3600, 0, False
    log(f"runner start: account {account}, {hours}h, max {max_sims} sims, batch {batch}, Lane C share {c_share}, "
        f"regions {', '.join(regions)}")
    while time.time() < t_end and sims < max_sims:
        if not synced and (b := _brain(account)):
            log(f"synced {lanes.sync_submitted(conn, b, account, catalog)} submitted alphas of {account}")
            synced = True
        r = cycle(conn, catalog, account, batch=batch, workers=workers, c_share=c_share, regions=regions,
                  others=others, sims_left=max_sims - sims)
        sims += r["sims"]
        if r["status"] == "waiting_login":
            log(f"session for {account} not live - waiting for a new login (checking every {LOGIN_POLL_SECONDS // 60} min)")
            time.sleep(LOGIN_POLL_SECONDS)
        elif r["status"] == "empty":
            log("nothing left to simulate or explore - stopping")
            break
    lanes.set_state(conn, status="stopped", account=account, sims=sims)
    log(f"runner stopped after {sims} simulations")


def _lane_counts(conn, ids):
    out = {}
    for i in ids:
        lane = conn.execute("select lane from resims where id=?", (i,)).fetchone()[0]
        out[f"lane {lane}"] = out.get(f"lane {lane}", 0) + 1
    return out
