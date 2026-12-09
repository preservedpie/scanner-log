"""Retention policy, cleanup, purge, pins, the Storage page. Fictional data only."""
import os
import time

import pytest

from scanner_log import db, retention, web

DAY = 86400
NOW = 1_800_000_000.0


@pytest.fixture
def env(tmp_path, monkeypatch):
    c = db.connect(tmp_path / "calls.db")
    monkeypatch.setattr(web, "_conn", c)
    monkeypatch.setattr(web, "DATA_DIR", tmp_path)
    (tmp_path / "audio").mkdir()
    return c, tmp_path


def call(env, age_days, text="units respond to a fall", mode=None, keep=0, audio=True, dept="Example County"):
    c, d = env
    cid = c.execute("INSERT INTO calls (started_at, duration, department, channel, transcript, transcribed_at, mode, keep)"
                    " VALUES (?,?,?,?,?,?,?,?)", (NOW - age_days * DAY, 3, dept, "Dispatch", text, NOW, mode, keep)).lastrowid
    if audio:
        rel = f"x/{cid}.mp3"
        (d / "audio" / "x").mkdir(exist_ok=True)
        (d / "audio" / rel).write_bytes(b"0" * 1000)
        c.execute("UPDATE calls SET audio_path=?, audio_bytes=1000 WHERE id=?", (rel, cid))
    c.commit()
    return cid


def incident(env, calls, age_days=1, interest=2, near=0, keep=0):
    c, _ = env
    iid = c.execute("INSERT INTO incidents (created_at, updated_at, first_call_at, last_call_at, title, interest, near, keep)"
                    " VALUES (?,?,?,?,?,?,?,?)", (NOW, NOW, NOW - age_days * DAY, NOW - age_days * DAY, "t", interest,
                                                  near, keep)).lastrowid
    c.executemany("INSERT INTO incident_calls VALUES (?,?)", [(iid, x) for x in calls])
    c.commit()
    return iid


P = {"audio_days": 90, "important_audio_days": 365, "log_audio_days": 30, "nospeech_audio_days": 14,
     "nospeech_records_days": 90, "records_days": 0, "incidents_days": 0, "runs_days": 180}


def test_limits():
    assert retention.audio_limit("pinned", P) == 0
    assert retention.audio_limit("important", P) == 365
    assert retention.audio_limit("important", dict(P, important_audio_days=30)) == 90      # never shorter than normal
    assert retention.audio_limit("important", dict(P, audio_days=0)) == 0
    assert retention.audio_limit("nospeech", P) == 14 and retention.audio_limit("log", P) == 30
    assert retention.audio_limit("paged", P) == 90
    base = {"in_incident": 0}
    assert retention.record_limit(base, "normal", P) == 0
    assert retention.record_limit(base, "nospeech", P) == 90
    assert retention.record_limit(base, "nospeech", dict(P, records_days=30)) == 30
    assert retention.record_limit({"in_incident": 1}, "nospeech", P) == 0


def test_plan_by_class(env):
    old_normal = call(env, 100)
    new_normal = call(env, 10)
    nospeech_20 = call(env, 20, text="")
    nospeech_95 = call(env, 95, text="")
    log_40 = call(env, 40, mode="log")
    pinned = call(env, 500, keep=1)
    important = call(env, 200)
    incident(env, [important], interest=4)
    in_pinned_incident = call(env, 400)
    incident(env, [in_pinned_incident], keep=1)
    paged = call(env, 20, text="")
    env[0].execute("INSERT INTO call_tones VALUES (?, 600.0, 500.0)", (paged,))
    pl = retention.plan(env[0], P, NOW)
    assert {(i, cls) for i, _, _, cls in pl.audio} == {(old_normal, "normal"), (nospeech_20, "nospeech"), (log_40, "log")}
    assert [(i, cls) for i, _, _, cls in pl.rows] == [(nospeech_95, "nospeech")]
    untouched = {new_normal, pinned, important, in_pinned_incident, paged}
    assert not untouched & {i for i, *_ in pl.audio + pl.rows}


def test_apply_deletes_files_rows_and_search(env):
    c, d = env
    gone = call(env, 95, text="")
    trimmed = call(env, 100, text="engine five on scene")
    keep = call(env, 1)
    s = retention.apply(c, retention.plan(c, P, NOW), d, NOW)
    assert s["calls_deleted"] == 1 and s["audio"]["normal"]["n"] == 1 and s["audio_bytes"] == 2000
    assert c.execute("SELECT COUNT(*) FROM calls WHERE id=?", (gone,)).fetchone()[0] == 0
    assert c.execute("SELECT audio_path FROM calls WHERE id=?", (trimmed,)).fetchone()[0] is None
    assert not (d / "audio" / f"x/{trimmed}.mp3").exists() and (d / "audio" / f"x/{keep}.mp3").exists()
    # transcript stays searchable after its audio is gone
    assert [r[0] for r in c.execute("SELECT rowid FROM calls_fts WHERE calls_fts MATCH 'engine'")] == [trimmed]


def test_incident_expiry_frees_its_calls(env):
    c, d = env
    a = call(env, 400)
    incident(env, [a], age_days=400)
    p = dict(P, incidents_days=365, records_days=180)
    pl = retention.plan(c, p, NOW)
    assert len(pl.incidents) == 1 and [i for i, *_ in pl.rows] == [a]
    retention.apply(c, pl, d, NOW)
    assert c.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM incident_calls").fetchone()[0] == 0


def test_purge_department(env):
    c, d = env
    far = [call(env, 1, dept="Far Region"), call(env, 2, dept="Far Region")]
    pinned = call(env, 3, dept="Far Region", keep=1)
    in_inc = call(env, 1, dept="Far Region")
    incident(env, [in_inc])
    near = call(env, 1, dept="Example County")
    pl = retention.purge_plan(c, "Far Region", "all")
    assert sorted(i for i, *_ in pl.rows) == sorted(far) and [i for i, *_ in pl.audio] == [in_inc]
    retention.apply(c, pl, d)
    ids = {r[0] for r in c.execute("SELECT id FROM calls")}
    assert ids == {pinned, in_inc, near}
    assert retention.purge_plan(c, "Example County", "audio").rows == []


def test_housekeeping_orphans_and_missing(env):
    c, d = env
    a = call(env, 1)
    b = call(env, 1)
    (d / "audio" / f"x/{b}.mp3").unlink()                     # row points at a missing file
    orphan = d / "audio" / "y" / "stray.mp3"
    orphan.parent.mkdir()
    orphan.write_bytes(b"1" * 500)
    young = d / "audio" / "x" / "being-written.mp3"
    young.write_bytes(b"2")
    old = time.time() - 2 * 3600
    os.utime(orphan, (old, old))
    c.execute("UPDATE calls SET started_at=? , audio_bytes=NULL WHERE id IN (?,?)", (old, a, b))
    c.commit()
    h = retention.housekeeping(c, d, vacuum=True)
    assert h["orphans"] == 1 and h["orphan_bytes"] == 500 and h["missing_cleared"] == 1 and h["sized"] == 1
    assert not orphan.exists() and not orphan.parent.exists() and young.exists()
    assert c.execute("SELECT audio_path FROM calls WHERE id=?", (b,)).fetchone()[0] is None
    assert "vacuum_saved" in h


def test_run_records_history_and_requests(env):
    c, d = env
    call(env, 1000)          # run() uses the real clock; NOW is in the future, so make it old enough either way
    retention.request(d, action="vacuum")
    what = retention.take_request(d)
    assert what == {"action": "vacuum"} and retention.take_request(d) is None
    out = retention.run(c, d, "manual", what)
    r = c.execute("SELECT trigger, error, summary FROM cleanup_runs").fetchone()
    assert r[0] == "manual" and r[1] is None and '"normal"' in r[2] and "vacuum_saved" in out["housekeeping"]


def test_policy_overrides_and_storage_page(env):
    c, d = env
    call(env, 100)
    cl = web.app.test_client()
    assert cl.get("/storage").status_code == 200
    r = cl.post("/storage/policy", data={**{k: str(v) for k, v in P.items()}, "audio_days": "30", "action": "preview"})
    assert r.status_code == 200 and b"Preview only" in r.data
    assert retention.policy(c)["audio_days"] == 90                       # preview saved nothing
    cl.post("/storage/policy", data={**{k: str(v) for k, v in P.items()}, "audio_days": "30", "action": "save"})
    assert retention.policy(c)["audio_days"] == 30
    assert cl.post("/storage/policy", data={"audio_days": "x"}).status_code == 302
    cl.post("/storage/run", data={"action": "purge", "department": "Example County", "scope": "all"})
    assert not (d / retention.REQUEST).exists()                          # no confirmation tick: nothing requested
    cl.post("/storage/run", data={"action": "purge", "department": "Example County", "scope": "all", "confirm": "yes"})
    assert retention.take_request(d) == {"action": "purge", "department": "Example County", "scope": "all"}


def test_pin_toggle(env):
    c, _ = env
    a = call(env, 1)
    cl = web.app.test_client()
    cl.post(f"/pin/call/{a}")
    assert c.execute("SELECT keep FROM calls WHERE id=?", (a,)).fetchone()[0] == 1
    cl.post(f"/pin/call/{a}")
    assert c.execute("SELECT keep FROM calls WHERE id=?", (a,)).fetchone()[0] == 0
    assert cl.post("/pin/nope/1").status_code == 404
