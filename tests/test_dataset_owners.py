import json, sqlite3

from ppminer import lanes


def _db():
    c = sqlite3.connect(":memory:"); c.row_factory = sqlite3.Row
    c.execute("create table candidates (id integer primary key, region, datasets)")
    c.execute("create table resims (account, candidate_id, alpha_id)")
    c.execute("create table account_submitted (account, alpha_id)")
    return c


def _sims(c, acct, region, ds, n, submitted=0):
    cur = c.execute("insert into candidates(region, datasets) values (?, ?)", (region, json.dumps(ds)))
    for i in range(n):
        aid = f"{acct}-{cur.lastrowid}-{i}"
        c.execute("insert into resims values (?, ?, ?)", (acct, cur.lastrowid, aid))
        if i < submitted:
            c.execute("insert into account_submitted values (?, ?)", (acct, aid))


def test_submissions_decide_then_simulations():
    c = _db()
    _sims(c, "YO", "ASI", ["chart_cnn_alpha"], 1085)
    _sims(c, "HT", "ASI", ["chart_cnn_alpha"], 842, submitted=2)       # HT submitted from it: HT's
    _sims(c, "YO", "ASI", ["fundamental72"], 30)
    _sims(c, "HT", "ASI", ["fundamental72"], 10)                       # nobody submitted: most sims
    _sims(c, "HT", "EUR", ["fundamental72"], 5)                        # per region
    own = lanes.dataset_owners(c, ["HT", "YO"])
    assert own[("ASI", "chart_cnn_alpha")] == "HT" and own[("ASI", "fundamental72")] == "YO"
    assert own[("EUR", "fundamental72")] == "HT"
    assert lanes.owned_elsewhere(c, "YO", ["HT"]) == {("ASI", "chart_cnn_alpha"), ("EUR", "fundamental72")}
    rows = [{"region": "ASI", "datasets": '["chart_cnn_alpha", "pv47"]'},
            {"region": "ASI", "datasets": '["fundamental72"]'},
            {"region": "EUR", "datasets": '["chart_cnn_alpha"]'}]
    kept = lanes._mine(rows, lanes.owned_elsewhere(c, "YO", ["HT"]))
    assert [r["datasets"] for r in kept] == ['["fundamental72"]', '["chart_cnn_alpha"]']
    assert lanes.dataset_owners(c, ["HT"]) == {}
