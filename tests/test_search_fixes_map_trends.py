"""Corrections, full-text search, the incident map API and the Trends page. Fictional data only."""
import time

import pytest
from werkzeug.datastructures import MultiDict

from scanner_log import corrections, db, search, trends, web


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = db.connect(tmp_path / "calls.db")
    monkeypatch.setattr(web, "_conn", c)
    return c


def add_call(c, text, channel="Fire Dispatch", dept="Example County", ago=300, mode=None):
    now = time.time()
    return c.execute("INSERT INTO calls (started_at, duration, department, channel, transcript, transcribed_at, mode) "
                     "VALUES (?,?,?,?,?,?,?)", (now - ago, 4, dept, channel, text, now, mode)).lastrowid


# ------------------------------------------------------------------ corrections

def test_apply_whole_words_any_case_longest_first():
    rules = [corrections.compile_rule("County Trump E", "County Trunk EE"), corrections.compile_rule("Trump", "Trunk")]
    assert corrections.apply("crash on county trump e near the bridge", rules) == "crash on County Trunk EE near the bridge"
    assert corrections.apply("Trumpet player on County Trump", rules) == "Trumpet player on County Trunk"
    assert corrections.apply("county, trump e", rules) == "County Trunk EE"
    assert corrections.apply(None, rules) is None


def test_add_rewrites_old_calls_and_remove_restores(conn):
    a = add_call(conn, "units to Exampel Park for a fall")
    b = add_call(conn, "nothing to fix here")
    conn.commit()
    assert corrections.add(conn, "Exampel  Park", "Example Park") == 1
    row = conn.execute("SELECT transcript, transcript_raw FROM calls WHERE id=?", (a,)).fetchone()
    assert tuple(row) == ("units to Example Park for a fall", "units to Exampel Park for a fall")
    assert conn.execute("SELECT transcript_raw FROM calls WHERE id=?", (b,)).fetchone()[0] is None
    assert corrections.counts(conn) == {"Exampel Park": 1}
    assert corrections.remove(conn, "Exampel Park") == 1
    assert tuple(conn.execute("SELECT transcript, transcript_raw FROM calls WHERE id=?", (a,)).fetchone()) == \
        ("units to Exampel Park for a fall", None)
    with pytest.raises(ValueError):
        corrections.add(conn, "Same", "same")


def test_suggestions_find_near_misses_of_local_names():
    vocab = corrections.vocabulary(["Ledgeview Road", "Example Fire Department", "Shelbyville", "Golden Corn Lane"])
    texts = ["fire at Shelbyvile Road", "Shelbyvile again", "Ledge View units", "Ledge View clear",
             "Engine Shelbyville", "Example Example", "Golden Corn Lane fire", "Golden Corn Lane clear"]
    got = {(h, m) for h, m, _ in corrections.suggest(texts, vocab, existing=set())}
    assert ("Shelbyvile", "Shelbyville") in got and ("Ledge View", "Ledgeview") in got
    assert not any(h in ("Example", "Golden Corn", "Golden", "Corn Lane") for h, _ in got)   # correct names stay
    assert not corrections.suggest(texts, vocab, existing={"shelbyvile", "ledge view"})


# ------------------------------------------------------------------ search

@pytest.mark.parametrize("q,want", [
    ("county trunk", '"county"* "trunk"*'),
    ('"county trunk e"', '"county trunk e"'),
    ("fire -alarm", '"fire"* NOT "alarm"*'),
    ("-alarm fire", '"fire"* NOT "alarm"*'),
    ("smoke OR flames", '"smoke"* OR "flames"*'),
    ("10-4", '"10-4"*'),
    ('a"b(c', '"a b c"*'),
    ("-only", None), ("", None), ("OR", None),
])
def test_fts_query(q, want):
    assert search.fts_query(q) == want


def test_fts_search_prefix_phrase_and_trigger_updates(conn):
    a = add_call(conn, "Ambulance 12 respond to a fall on Golden Corn Lane")
    add_call(conn, "Engine 5 fire alarm at the school")
    conn.commit()
    ids = lambda q: [c["id"] for c in web.query_calls(MultiDict({"q": q}))]  # noqa: E731
    assert ids("ambul") == [a]
    assert ids('"golden corn"') == [a]
    assert ids("engine -alarm") == [] and ids("respond -alarm") == [a]
    assert ids("dispatch") != []                                    # channel names are searchable too
    conn.execute("UPDATE calls SET transcript='Medic 12 cancel' WHERE id=?", (a,))   # trigger keeps the index current
    conn.commit()
    assert ids("ambul") == [] and ids("medic") == [a]
    assert web.count_calls(MultiDict({"q": "medic"})) == 1


def test_search_page_filters_and_highlight(conn):
    add_call(conn, "smoke showing from the garage")
    add_call(conn, "smoke detector check", mode="log")
    conn.commit()
    c = web.app.test_client()
    html = c.get("/?q=smok&range=7").get_data(as_text=True)
    assert "<mark>smoke</mark> showing" in html and "2 calls match" in html
    assert "1 call matches" in c.get("/?q=smok&hidelog=1").get_data(as_text=True)
    assert c.get('/?q="unbalanced').status_code == 200


# ------------------------------------------------------------------ map + trends + pages

def test_api_incidents_and_pages_render(conn):
    now = time.time()
    cid = add_call(conn, "Engine 5 respond to Example Park")
    for title, lat, kind in [("Grass fire", 44.01, "address"), ("Unclear call", None, None)]:
        iid = conn.execute("INSERT INTO incidents (created_at, updated_at, first_call_at, last_call_at, title, category,"
                           " interest, near, geo_lat, geo_lon, geo_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (now, now, now - 300, now - 200, title, "fire", 4, 1, lat, -88.0 if lat else None, kind)).lastrowid
        conn.execute("INSERT INTO incident_calls VALUES (?,?)", (iid, cid))
    conn.commit()
    c = web.app.test_client()
    data = c.get("/api/incidents?days=7").get_json()
    assert [(i["title"], i["lat"] is not None, i["calls"]) for i in data] == [("Grass fire", True, 1), ("Unclear call", False, 1)]
    for page in ("/map", "/trends", "/trends?days=90", "/corrections", f"/corrections?call={cid}", "/api/trends"):
        assert c.get(page).status_code == 200, page
    assert c.get("/static/leaflet/leaflet.js").status_code == 200


def test_trends_colours_follow_entity_not_rank(conn):
    for i in range(5):
        add_call(conn, "x", dept="Big County")
    add_call(conn, "x", dept="Small Town")
    conn.commit()
    t = trends.build(conn, 14)
    s = {x["name"]: x for x in t["calls"]["series"]}
    assert s["Big County"]["color"] == trends.SLOTS[0] and s["Small Town"]["color"] == trends.SLOTS[1]
    assert sum(s["Big County"]["values"]) == 5 and "Other" not in s
    assert t["kpis"][0]["label"] == "calls" and t["kpis"][0]["value"] == 6
    assert len(t["heat"]["values"]) == 7 and len(t["heat"]["values"][0]) == 24


def test_stack_folds_the_rest_into_other():
    days = ["2026-01-01", "2026-01-02"]
    counts = {("2026-01-01", "a"): 2, ("2026-01-01", "z"): 1, ("2026-01-02", "y"): 4}
    series = trends.stack(days, counts, ["a", "b"])
    assert [s["name"] for s in series] == ["a", "b", "Other"]
    assert series[-1]["values"] == [1, 4] and series[-1]["color"] == trends.OTHER
