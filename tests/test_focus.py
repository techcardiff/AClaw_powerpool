"""regular_focus: a share of every batch for regular-alpha work in one scope (5 Dec: GLB D1)."""
import datetime as dt
import json
import sqlite3

from ppminer import db, lanes, runner


def _db():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(db.SCHEMA)
    lanes.migrate(c)
    c.execute("""create table if not exists account_datasets (account text, region text, delay int, dataset text, name text,
                 category text, field_count int, value_score real, pyramid_multiplier real, alpha_count int)""")
    return c


def _add(c, cid, region, delay, sharpe, fitness, checks, ds="ds1"):
    st = json.dumps({"region": region, "delay": delay, "universe": "TOP3000", "neutralization": "SUBINDUSTRY", "decay": 0})
    c.execute("""insert into candidates(id, key, expr, region, delay, datasets, fields, categories, status, reasoning)
                 values (?,?,?,?,?,?,'["f"]','["analyst"]','explore','idea')""",
              (cid, f"k{cid}", f"rank(f{cid})", region, delay, json.dumps([ds])))
    c.execute("""insert into resims(candidate_id, account, expr, settings, status, sharpe, fitness, turnover, returns, checks, alpha_id)
                 values (?,'A1',?,?,'done',?,?,0.1,0.05,?,?)""",
              (cid, f"rank(f{cid})", st, sharpe, fitness, json.dumps(checks), f"AL{cid}"))


NEAR = [{"name": "LOW_SHARPE", "result": "PASS", "value": 1.7, "limit": 1.58},
        {"name": "LOW_SUB_UNIVERSE_SHARPE", "result": "FAIL", "value": 0.6, "limit": 0.7}]


def test_parse_focus():
    assert lanes.parse_focus(None) is None
    assert lanes.parse_focus({"scope": "glb/1", "share": 0.3}) == {"region": "GLB", "delay": 1, "share": 0.3}
    assert lanes.parse_focus({"scope": "USA/0"})["delay"] == 0
    assert lanes.parse_focus({"scope": "GLB/1", "share": 5})["share"] == 0.8          # capped
    assert lanes.parse_focus({"scope": "GLB/1", "until": "2000-01-01"}) is None       # expired
    assert lanes.parse_focus({"scope": "GLB/x"}) is None


def test_funnel_parents_scope_keeps_only_that_region_and_delay():
    from ppminer import funnel
    c = _db()
    _add(c, 1, "GLB", 1, 1.7, 1.1, NEAR)
    _add(c, 2, "USA", 1, 1.9, 1.2, NEAR)
    _add(c, 3, "GLB", 0, 1.8, 1.2, NEAR)
    assert {r["alpha_id"] for r in funnel.parents(c, "A1")} == {"AL1", "AL2", "AL3"}
    assert [r["alpha_id"] for r in funnel.parents(c, "A1", ("GLB", 1))] == ["AL1"]


def test_proven_regular_datasets_need_regular_grade_results():
    c = _db()
    for ds in ("good", "weak"):
        c.execute("insert into account_datasets(account, region, delay, dataset, name, category) values ('A1','GLB',1,?,?,'analyst')",
                  (ds, ds))
    _add(c, 1, "GLB", 1, 1.7, 1.1, NEAR, ds="good")
    _add(c, 2, "GLB", 1, 1.3, 1.1, NEAR, ds="weak")         # below 1.58
    assert [r["dataset"] for r in runner.proven_regular_datasets(c, "A1", "GLB", 1)] == ["good"]


def test_build_batch_reserves_the_focus_share_first(monkeypatch):
    from ppminer import funnel
    calls, queued = {}, []

    def next_jobs(conn, account, room, budget=None, power_pool=False, theme=None, scope=None):
        calls.setdefault("scopes", []).append(scope)
        return [(101, "funnel: liquidity", "x", {"region": "GLB"}, 7)] if scope == ("GLB", 1) else []
    monkeypatch.setattr(funnel, "next_jobs", next_jobs)
    focus_rows = [{"id": 200 + i, "status": "explore", "expr": f"rank(g{i})", "sharpe": None} for i in range(10)]
    monkeypatch.setattr(runner.lanes, "lane_focus", lambda conn, a, n, region, delay, others, budget: focus_rows[:n])
    monkeypatch.setattr(runner.lanes, "lane_a", lambda conn, a, n, *x, **k: [])
    monkeypatch.setattr(runner.lanes, "lane_c", lambda *a, **k: [])
    real_budget = lanes.Budget
    monkeypatch.setattr(runner.lanes, "Budget", lambda conn, **k: real_budget(None, **k))
    monkeypatch.setattr("ppminer.llm.up", lambda: True)
    monkeypatch.setattr(runner, "settings_for", lambda r: {"region": "GLB", "delay": 1})

    def enqueue(conn, account, lane, purpose, cid, expr, st, parent=None):
        queued.append((lane, purpose, cid))
        return len(queued)
    monkeypatch.setattr(runner, "_enqueue", enqueue)
    conn = sqlite3.connect(":memory:")
    conn.execute("create table resims(id, account, status, lane)")
    focus = {"region": "GLB", "delay": 1, "share": 0.3}
    ids = runner.build_batch(conn, "A1", 20, 0.375, focus=focus)
    focus_jobs = [q for q in queued if q[1].startswith("focus GLB/1")]
    assert len(focus_jobs) == 6                              # 30% of 20
    assert focus_jobs[0] == ("C", "focus GLB/1 funnel: liquidity", 101)  # near-miss fix first
    assert all(q[0] == "C" for q in focus_jobs) and ids
    assert calls["scopes"][0] == ("GLB", 1)
    queued.clear()
    runner.build_batch(conn, "A1", 20, 0.375)                # no focus: nothing reserved
    assert not [q for q in queued if q[1].startswith("focus")]


def test_parse_focuses_list_and_share_cap():
    one = lanes.parse_focuses({"scope": "GLB/1", "share": 0.3})
    assert one == [{"region": "GLB", "delay": 1, "share": 0.3}]
    two = lanes.parse_focuses([{"scope": "USA/0", "share": 0.3}, {"scope": "GLB/1", "share": 0.2},
                               {"scope": "ASI/1", "until": "2000-01-01"}])
    assert [(f["region"], f["delay"]) for f in two] == [("USA", 0), ("GLB", 1)]
    big = lanes.parse_focuses([{"scope": "USA/0", "share": 0.6}, {"scope": "GLB/1", "share": 0.6}])
    assert abs(sum(f["share"] for f in big) - 0.8) < 1e-9
    assert lanes.parse_focuses(None) == []


def test_regular_goal_uses_the_delay_0_bar():
    from ppminer.explore import regular_goal
    assert "Sharpe >= 1.58" in regular_goal(1) and "Delay 0" not in regular_goal(1)
    assert "Sharpe >= 2.69" in regular_goal(0) and "fitness >= 1.5" in regular_goal(0) and "Delay 0" in regular_goal(0)


def test_build_batch_takes_several_focus_scopes(monkeypatch):
    from ppminer import funnel
    queued = []
    monkeypatch.setattr(funnel, "next_jobs", lambda *a, **k: [])
    monkeypatch.setattr(runner.lanes, "lane_focus",
                        lambda conn, a, n, region, delay, others, budget:
                        [{"id": hash((region, delay, i)) % 10**6, "status": "explore", "expr": "rank(x)", "sharpe": None}
                         for i in range(n)])
    monkeypatch.setattr(runner.lanes, "lane_a", lambda conn, a, n, *x, **k: [])
    monkeypatch.setattr(runner.lanes, "lane_c", lambda *a, **k: [])
    real_budget = lanes.Budget
    monkeypatch.setattr(runner.lanes, "Budget", lambda conn, **k: real_budget(None, **k))
    monkeypatch.setattr("ppminer.llm.up", lambda: True)
    monkeypatch.setattr(runner, "settings_for", lambda r: {})
    monkeypatch.setattr(runner, "_enqueue", lambda conn, account, lane, purpose, *a: queued.append(purpose) or len(queued))
    conn = sqlite3.connect(":memory:")
    conn.execute("create table resims(id, account, status, lane)")
    focus = lanes.parse_focuses([{"scope": "USA/0", "share": 0.3}, {"scope": "GLB/1", "share": 0.2}])
    runner.build_batch(conn, "A1", 20, 0.375, focus=focus)
    assert sum(p.startswith("focus USA/0") for p in queued) == 6
    assert sum(p.startswith("focus GLB/1") for p in queued) == 4
