"""Work lanes for the continuous runner.

Lane A  general Power Pool inventory (no theme in weeks 1-6): harvested PP-shaped
        alphas, Qwen rewrites and explore ideas, plus Qwen revisions of explore
        ideas that showed some signal (see revise.py).
Lane C  regular alphas in spare capacity: harvested alphas whose old simulation
        already looked regular-grade (any shape), and settings sweeps for near misses.

Both lanes skip field families that are known to collide: families folded into an
alpha already submitted (Power Pool correlation) and families of the account's own
submitted alphas (self-correlation).
"""
from __future__ import annotations

import json
import re
import sqlite3

from . import hints
from .brain import BASE, Brain
from .expr import GROUPING_FIELDS, analyze
from .harvest import SUSPICIOUS_SHARPE
from .select import _stems, shortlist
from .verdict import regular_verdict, verdict

MIGRATIONS = [
    "alter table resims add column lane text",
    "alter table resims add column purpose text",
    "alter table resims add column parent_resim_id integer",
    "alter table candidates add column parent_id integer",
    "alter table candidates add column depth integer default 0",
    """create table if not exists account_submitted (
        account text, alpha_id text, expr text, canon text, stems text, tags text,
        sharpe real, date_submitted text, primary key (account, alpha_id))""",
    "create table if not exists runner_state (key text primary key, value text, updated_at timestamp default current_timestamp)",
    """create table if not exists sim_retries (
        account text, candidate_id integer, expr text, n integer, last_error text,
        updated_at timestamp default current_timestamp, primary key (account, candidate_id, expr))""",
]


def migrate(conn: sqlite3.Connection) -> None:
    for sql in MIGRATIONS:
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            pass                                   # column already there
    conn.commit()


def set_state(conn: sqlite3.Connection, **kv) -> None:
    for k, v in kv.items():
        conn.execute("insert into runner_state(key, value) values (?,?) on conflict(key) do update set "
                     "value=excluded.value, updated_at=current_timestamp", (k, json.dumps(v, default=str)))
    conn.commit()


# ── what the account already has ────────────────────────────────────────────
def field_stems(expr: str, catalog, region: str | None) -> str:
    """Field-family signature of a submitted expression. Comments are stripped
    (old studio alphas carry /* HYPOTHESIS ... */ blocks the parser rejects) and
    grouping fields (industry, subindustry, ...) are not data fields."""
    clean = re.sub(r"/\*.*?\*/", " ", expr, flags=re.S)
    clean = re.sub(r"(#|//)[^\n]*", " ", clean)
    s = analyze(clean)
    if s.ok:
        names = s.names
    else:   # still unparseable: fall back to plain identifiers
        names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", clean)) - set(re.findall(r"([A-Za-z_]\w*)\s*\(", clean))
    return _stems(sorted(x for x in names if x not in GROUPING_FIELDS and catalog.get(x, region)))


def restem(conn: sqlite3.Connection, catalog) -> int:
    """Recompute stored field families (after a change to field_stems)."""
    rows = conn.execute("select account, alpha_id, expr from account_submitted").fetchall()
    for acct, aid, expr in rows:
        conn.execute("update account_submitted set stems=? where account=? and alpha_id=?",
                     (field_stems(expr, catalog, "USA"), acct, aid))
    conn.commit()
    return len(rows)



def sync_submitted(conn: sqlite3.Connection, brain: Brain, account: str, catalog) -> int:
    migrate(conn)
    off, n = 0, 0
    while True:
        j = brain._req("GET", f"{BASE}/users/self/alphas", params={"limit": 100, "offset": off, "status": "ACTIVE"}).json()
        for a in j.get("results", []):
            expr = (a.get("regular") or {}).get("code") or ""
            region = (a.get("settings") or {}).get("region")
            conn.execute("""insert or replace into account_submitted values (?,?,?,?,?,?,?,?)""",
                         (account, a["id"], expr, expr.replace(" ", ""), field_stems(expr, catalog, region),
                          json.dumps(a.get("tags")), (a.get("is") or {}).get("sharpe"), a.get("dateSubmitted")))
            n += 1
        conn.commit()                        # per page: no write held open across BRAIN calls
        off += 100
        if off >= j.get("count", 0):
            break
    conn.commit()
    return n


def collide_stems(conn: sqlite3.Connection, account: str) -> tuple[set[str], set[str]]:
    """(power_pool, self) field-family signatures that would fail correlation again."""
    migrate(conn)
    pp = set()
    rows = conn.execute("""select c.fields, r.checks from resims r join candidates c on c.id = r.candidate_id
                           where r.account=? and r.status='done'""", (account,)).fetchall()
    for fields, checks in rows:
        ch = {x.get("name"): x for x in json.loads(checks or "[]") or []}
        if (ch.get("POWER_POOL_CORRELATION") or {}).get("result") in ("FAIL", "WARNING"):
            pp.add(_stems(json.loads(fields)))
    for (members,) in conn.execute("select members from picks where account=? and status='submitted'", (account,)):
        for aid, _ in json.loads(members or "[]"):
            r = conn.execute("""select c.fields from resims r join candidates c on c.id=r.candidate_id
                                where r.alpha_id=?""", (aid,)).fetchone()
            if r:
                pp.add(_stems(json.loads(r[0])))
    own = {s for (s,) in conn.execute("select stems from account_submitted where account=?", (account,)) if s}
    return pp, own


def submitted_exprs(conn: sqlite3.Connection, account: str) -> set[str]:
    return {c for (c,) in conn.execute("select canon from account_submitted where account=?", (account,))}


# ── Lane A ──────────────────────────────────────────────────────────────────
LANE_A_STATUSES = ("pp_ready", "pp_multi", "rewrite", "explore", "template", "transfer")
# The theme share skips templates: to 3 Nov, 1,582 GLB templates gave 2 Power Pool passes and
# no theme match, against 23 passes / 18 matches from 868 Qwen GLB ideas.
THEME_STATUSES = tuple(s for s in LANE_A_STATUSES if s != "template")


def other_accounts(conn: sqlite3.Connection, account: str, others: list[str]) -> tuple[set[int], set[str], set[str]]:
    """What other accounts already used: candidate ids they simulated, field families they
    simulated or submitted, and their submitted expressions. Each consultant account's
    alphas must be its own research, so lanes never hand these to `account`."""
    ids, stems, exprs = set(), set(), set()
    for o in others:
        if o == account:
            continue
        for cid, fields in conn.execute("""select r.candidate_id, c.fields from resims r join candidates c
                                           on c.id = r.candidate_id where r.account=?""", (o,)):
            ids.add(cid)
            stems.add(_stems(json.loads(fields)))
        stems |= {s for (s,) in conn.execute("select stems from account_submitted where account=?", (o,)) if s}
        exprs |= submitted_exprs(conn, o)
    return ids, stems, exprs


def _without(rows, ids: set[int], n: int) -> list[sqlite3.Row]:
    return [r for r in rows if r["id"] not in ids][:n]


def dataset_owners(conn: sqlite3.Connection, accounts) -> dict[tuple[str, str], str]:
    """(region, dataset) -> the one account that mines it. 5 Dec: only gen.py's seeds kept the two
    accounts apart; Qwen's explore and revise ideas (half of the ASI simulations) went anywhere, both
    ran ~1,000 simulations on chart_cnn_alpha, and HT52122's submissions from it made YO50689's clean
    chart_cnn_alpha alphas look like copies in the team's shared correlation pool.
    Owner: the account with the most submitted alphas from the dataset in that region (those are what
    the other's alphas collide with); with none submitted, the one with the most simulations."""
    accounts = list(dict.fromkeys(accounts))
    if len(accounts) < 2:
        return {}
    q = ",".join("?" * len(accounts))
    score: dict[tuple[str, str], dict[str, tuple[int, int]]] = {}
    for acct, region, ds, sub, sims in conn.execute(
            f"""select r.account, k.region, d.value,
                       sum(r.alpha_id in (select alpha_id from account_submitted s where s.account = r.account)),
                       count(*)
                from resims r join candidates k on k.id = r.candidate_id, json_each(k.datasets) d
                where r.account in ({q}) group by 1, 2, 3""", accounts):
        score.setdefault((region, ds), {})[acct] = (sub or 0, sims)
    return {k: max(v, key=lambda a: (v[a], -accounts.index(a))) for k, v in score.items()}


def owned_elsewhere(conn: sqlite3.Connection, account: str, others) -> set[tuple[str, str]]:
    """(region, dataset) pairs another account owns (dataset_owners): left to it."""
    return {k for k, o in dataset_owners(conn, [account, *others]).items() if o != account}


def _theirs(row, owned: set[tuple[str, str]]) -> bool:
    try:
        dss = json.loads(row["datasets"] or "[]")
    except (ValueError, TypeError):
        return False
    return any((row["region"], d) in owned for d in dss)


def _mine(rows, owned: set[tuple[str, str]]) -> list:
    return [r for r in rows if not _theirs(r, owned)] if owned else list(rows)


# Share of Lane A slots by source. On YO50689 (26 Oct) 121 of 232 harvested mixed-category
# alphas cleared the auto-submit quality bar, versus 0 of 630 single-category ones and
# 0 of 283 Qwen rewrites/explore ideas, so most slots go where the strength is.
LANE_A_GROUPS = (
    (("pp_multi",), 0.6),
    (("pp_ready",), 0.2),
    (("rewrite", "explore", "template"), 0.2),
)


def saturated_datasets(conn: sqlite3.Connection, account: str, min_fails: int = 5, rate: float = 0.6) -> set[str]:
    """Dataset combinations whose alphas keep failing Power Pool correlation on this
    account: its Power Pool already holds that family, so more of it can't be submitted."""
    stats: dict[str, list[int]] = {}
    for datasets, checks in conn.execute("""select k.datasets, r.checks from resims r join candidates k on k.id = r.candidate_id
                                            where r.account=? and r.status='done'""", (account,)):
        ppc = next((c for c in json.loads(checks or "[]") or [] if c.get("name") == "POWER_POOL_CORRELATION"), {})
        st = stats.setdefault(datasets, [0, 0])
        if ppc.get("result") in ("FAIL", "WARNING"):
            st[0] += 1
        elif ppc.get("result") == "PASS":
            st[1] += 1
    return {d for d, (f, p) in stats.items() if f >= min_fails and f / (f + p) >= rate}


# With an active Power Pool theme, this share of Lane A goes to candidates that match it
# (any source); the source groups below fill the rest and any theme slots left empty.
THEME_SHARE = 0.5
# Template alphas (theme.theme_ideas, S1 shapes) at most this many per batch: 838 GLB ones
# from 26-29 Oct reached Sharpe 1 in 14 cases (1.7%) and never the quality bar, while
# taking 28% of all simulations. Freed slots go to Qwen ideas and harvested alphas.
MAX_TEMPLATES = 3
# Alphas using a field family that is used up in the team's submitted alphas (hints.overused:
# 10+ Power Pool correlation results with under 25% passing, or 20+ uses and none yet).
# 26-29 Oct: 93 of 144 strong results that failed Power Pool correlation used one, but so
# did 3 of the 7 that passed (YO50689's submitted QPvMO8qw among them), so they are capped
# per batch, strongest first, rather than blocked.
MAX_USED_UP = 3
MAX_TRANSFERS = 3      # market copies of USA alphas per batch (transfer.py)


class Budget:
    """Per-batch caps shared by Lane A, Lane C and the funnel."""

    def __init__(self, conn, templates: int = MAX_TEMPLATES, used_up: int = MAX_USED_UP):
        self.left = {"template": templates, "used_up": used_up}
        self.hidden = hints.overused(conn) if conn is not None else []

    def kinds(self, row) -> list[str]:
        out = ["template"] if row["status"] == "template" else []
        if any(hints.is_overused(f, self.hidden) for f in json.loads(row["fields"] or "[]")):
            out.append("used_up")
        return out

    def room(self, row) -> int:
        return min([self.left[k] for k in self.kinds(row)], default=10**9)

    def take(self, row, n: int = 1) -> None:
        for k in self.kinds(row):
            self.left[k] -= n


def theme_datasets(conn: sqlite3.Connection, theme, accounts: list[str]) -> set[str]:
    """Dataset lists (candidates.datasets) these accounts have simulated or queued in the theme's region(s)."""
    if not accounts or not theme.regions:
        return set()
    return {r[0] for r in conn.execute(
        f"""select distinct k.datasets from resims r join candidates k on k.id = r.candidate_id
            where r.account in ({','.join('?' * len(accounts))}) and k.region in ({','.join('?' * len(theme.regions))})""",
        (*accounts, *sorted(theme.regions)))}


def usable_ideas(conn: sqlite3.Connection, account: str, others: list[str] = (), statuses=("explore",)) -> dict[str, int]:
    """Untested ideas per region that Lane A would actually hand `account` (same filters
    as lane_a). Counting every untested row kept Qwen explore off from 31 Oct: hundreds
    per region looked queued, but the other account's families, saturated datasets and
    the per-dataset cap left 3-7 per batch, and batches shrank from ~28 to 3-7 alphas."""
    pp, _ = collide_stems(conn, account)
    o_ids, o_stems, o_exprs = other_accounts(conn, account, list(others))
    rows = shortlist(conn, None, n=10**6, statuses=statuses, account=account, skip_done=True,
                     exclude_stems=pp | o_stems, exclude_exprs=submitted_exprs(conn, account) | o_exprs,
                     exclude_datasets=saturated_datasets(conn, account), max_per_dataset=3,
                     max_sharpe=SUSPICIOUS_SHARPE)
    out: dict[str, int] = {}
    owned = owned_elsewhere(conn, account, others)
    for r in rows:
        if r["id"] not in o_ids and not _theirs(r, owned):
            out[r["region"]] = out.get(r["region"], 0) + 1
            if r["delay"] is not None and r["delay"] != 1:       # e.g. "USA/0", for explore_delay0
                k = f"{r['region']}/{r['delay']}"
                out[k] = out.get(k, 0) + 1
    return out


def lane_a(conn: sqlite3.Connection, account: str, n: int, others: list[str] = (), theme=None,
           budget: Budget | None = None, skip_ids: set[int] = frozenset()) -> list[sqlite3.Row]:
    budget = budget or Budget(conn)
    pp, _ = collide_stems(conn, account)
    o_ids, o_stems, o_exprs = other_accounts(conn, account, list(others))
    common = dict(account=account, skip_done=True, exclude_stems=pp | o_stems,
                  exclude_exprs=submitted_exprs(conn, account) | o_exprs,   # exact copies: tag, don't re-simulate
                  exclude_datasets=saturated_datasets(conn, account), max_per_dataset=3, max_sharpe=SUSPICIOUS_SHARPE,
                  skip_ids=set(skip_ids))
    owned = owned_elsewhere(conn, account, others)
    pools = [_without(_mine(shortlist(conn, None, n=n * 6, statuses=st, **common), owned), o_ids, n)
             for st, _ in LANE_A_GROUPS]
    picked, seen = [], set()

    def take(rows, k):
        for r in rows:
            if k <= 0 or len(picked) >= n:
                return
            if r["id"] in seen or budget.room(r) <= 0:
                continue
            seen.add(r["id"])
            picked.append(r)
            budget.take(r)
            k -= 1

    # Market copies of USA alphas (transfer.py) skip the Power Pool collision filters: their
    # USA originals are often submitted or in a submitted cluster, and whether BRAIN counts
    # a copy in another region as correlated is what these runs find out. The other
    # account's work stays excluded.
    copies = shortlist(conn, None, n=MAX_TRANSFERS * 3, statuses=("transfer",), account=account, skip_done=True,
                       exclude_stems=o_stems, exclude_exprs=o_exprs, max_per_dataset=3, skip_ids=set(skip_ids))
    take(_without(copies, o_ids, MAX_TRANSFERS), MAX_TRANSFERS)
    if theme is not None:
        # both accounts chase the same theme in one correlation pool: a theme dataset
        # the other account already simulates is left to it
        taken = theme_datasets(conn, theme, [o for o in others if o != account])
        rows = [r for r in _mine(shortlist(conn, theme, n=n * 6, statuses=THEME_STATUSES, **common), owned)
                if r["datasets"] not in taken]
        take(_without(rows, o_ids, n), round(n * THEME_SHARE))
    for rows, (_, share) in zip(pools, LANE_A_GROUPS):
        take(rows, max(1, round(n * share)))
    for rows in pools:                       # unused slots: strongest source first
        take(rows, n)
    return picked[:n]


# ── Lane C ──────────────────────────────────────────────────────────────────
REGULAR_SHARPE, REGULAR_FITNESS = 1.58, 1.0


def parse_focuses(cfg) -> list[dict]:
    """accounts.<id>.regular_focus: one focus (dict) or several (list of dicts), see parse_focus.
    Shares are kept as given; their sum is capped at 0.8 so the theme and other lanes keep room."""
    items = cfg if isinstance(cfg, list) else [cfg]
    out = [f for f in (parse_focus(x) for x in items) if f]
    total = sum(f["share"] for f in out)
    if total > 0.8:
        for f in out:
            f["share"] = f["share"] * 0.8 / total
    return out


def parse_focus(cfg: dict | None) -> dict | None:
    """accounts.<id>.regular_focus = {"scope": "GLB/1", "share": 0.3, "until": "2026-12-31"}:
    reserve that share of every batch for regular-alpha work in one region/delay (e.g. a third
    Osmosis scope), which Lane A's theme share otherwise crowds out (5 Dec: 2,400 ASI theme
    simulations and no GLB in a day). None when absent, malformed or past `until` (New York date)."""
    if not isinstance(cfg, dict) or not cfg.get("scope"):
        return None
    from .quota import ny_now
    if cfg.get("until") and str(ny_now().date()) > str(cfg["until"]):
        return None
    region, _, delay = str(cfg["scope"]).upper().partition("/")
    try:
        share = min(0.8, max(0.0, float(cfg.get("share", 0.3))))
        return {"region": region, "delay": int(delay or 1), "share": share}
    except ValueError:
        return None


def lane_focus(conn: sqlite3.Connection, account: str, n: int, region: str, delay: int, others: list[str] = (),
               budget: Budget | None = None, skip_ids: set[int] = frozenset()) -> list[sqlite3.Row]:
    """Untested ideas in one region/delay for regular_focus, with Lane A's exclusions (the
    account's and the other account's used families, exact copies, used-up datasets).
    Templates are left out: they almost never reach the regular bar."""
    from .theme import Theme
    import datetime as dt
    budget = budget or Budget(conn)
    pp, own = collide_stems(conn, account)
    o_ids, o_stems, o_exprs = other_accounts(conn, account, list(others))
    today = dt.date.today()
    scope = Theme(name=f"focus {region}/{delay}", start=today, end=today, delay=delay, regions={region})
    rows = shortlist(conn, scope, n=n * 3, statuses=THEME_STATUSES, account=account, skip_done=True,
                     exclude_stems=pp | own | o_stems, exclude_exprs=submitted_exprs(conn, account) | o_exprs,
                     exclude_datasets=saturated_datasets(conn, account), max_per_dataset=3,
                     max_sharpe=SUSPICIOUS_SHARPE, skip_ids=set(skip_ids))
    picked = []
    for r in _without(_mine(rows, owned_elsewhere(conn, account, others)), o_ids, n * 3):
        if len(picked) >= n:
            break
        if budget.room(r) <= 0:
            continue
        budget.take(r)
        picked.append(r)
    return picked


def lane_c(conn: sqlite3.Connection, account: str, n: int, others: list[str] = ()) -> list[sqlite3.Row]:
    """Harvested alphas that already looked regular-grade in old sims (any shape).
    Not 'purify': those complex 3-5 dataset alphas failed CONCENTRATED_WEIGHT in 186 of
    200 re-simulations (Oct 26-27: their old metrics don't hold on BRAIN today)."""
    _, own = collide_stems(conn, account)
    o_ids, o_stems, o_exprs = other_accounts(conn, account, list(others))
    statuses = ("pp_ready", "pp_multi", "rewrite")
    rows = shortlist(conn, None, n=n * 3 if o_ids else n, statuses=statuses, account=account, skip_done=True,
                     exclude_stems=own | o_stems, exclude_exprs=submitted_exprs(conn, account) | o_exprs,
                     min_sharpe=REGULAR_SHARPE, min_fitness=REGULAR_FITNESS,
                     max_per_dataset=3, max_per_shape=2, max_sharpe=SUSPICIOUS_SHARPE)
    return _without(rows, o_ids, n)


def tune_variants(settings: dict, fails: list[str], k: int = 4, tried: list[dict] = ()) -> list[tuple[str, dict]]:
    """Settings-only variants aimed at the failing regular checks, skipping any
    settings this alpha was already simulated with (BRAIN would just return the
    same alpha)."""
    out = []

    def add(why, **ch):
        s = dict(settings, **ch)
        if s != settings and all(s != o for _, o in out) and s not in tried:
            out.append((why, s))

    neut = settings.get("neutralization")
    if "LOW_SUB_UNIVERSE_SHARPE" in fails and settings.get("universe") == "TOP3000":
        # weak in the more liquid names: a liquid universe addresses that directly
        add("universe TOP1000 for sub-universe sharpe", universe="TOP1000")
    if "CONCENTRATED_WEIGHT" in fails:
        add("truncation 0.05 against concentrated weight", truncation=0.05)
        add("truncation 0.03", truncation=0.03)
    if "LOW_FITNESS" in fails or "HIGH_TURNOVER" in fails:
        add("slower decay to cut turnover", decay=max(8, (settings.get("decay") or 0) * 2))
        add("decay 15", decay=15)
    if "LOW_SHARPE" in fails or "LOW_SUB_UNIVERSE_SHARPE" in fails:
        for nn in ("SUBINDUSTRY", "INDUSTRY", "SECTOR", "MARKET"):
            if nn != neut:
                add(f"neutralization {nn}", neutralization=nn)
    return out[:k]


def near_misses(conn: sqlite3.Connection, account: str) -> list[sqlite3.Row]:
    """Original (non-tune) results that are regular near misses and were never tuned.
    Tune results are never tuned again: that looped through neutralizations and
    re-simulated the same alphas (235 of 276 Lane C runs on 24-26 Oct)."""
    rows = conn.execute("""select r.* from resims r where r.account=? and r.status='done'
                           and coalesce(r.purpose, '') not like 'tune%'
                           and not exists (select 1 from resims t where t.parent_resim_id = r.id)
                           order by r.sharpe desc""", (account,)).fetchall()
    return [r for r in rows if regular_verdict(r["checks"])[0] == "near"]


def tried_settings(conn: sqlite3.Connection, account: str, candidate_id: int, expr: str) -> list[dict]:
    return [json.loads(st) for (st,) in conn.execute(
        "select settings from resims where account=? and candidate_id=? and expr=?", (account, candidate_id, expr))]


def is_pp(row: sqlite3.Row) -> bool:
    return verdict(row["sharpe"], row["checks"])[0] == "pp_ok"
