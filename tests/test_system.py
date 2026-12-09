import json
import time

import pytest

from scanner_log import system


def test_parse_systemctl_show_blocks():
    out = system.parse_systemctl_show("Id=a.service\nActiveState=active\n\nId=b.timer\nNextElapseUSecRealtime=@1700000000\n")
    assert out == [{"Id": "a.service", "ActiveState": "active"},
                   {"Id": "b.timer", "NextElapseUSecRealtime": "@1700000000"}]


@pytest.mark.parametrize("v,want", [("@1700000000", 1700000000.0), ("", None), ("n/a", None), ("@0", None), (None, None)])
def test_unix_ts(v, want):
    assert system.unix_ts(v) == want


def test_git_head_loose_and_packed(tmp_path):
    g = tmp_path / ".git"
    (g / "refs/heads").mkdir(parents=True)
    (g / "HEAD").write_text("ref: refs/heads/main\n")
    (g / "packed-refs").write_text("# pack\nabcdef1234567890 refs/heads/main\n")
    assert system.git_head(tmp_path) == ("main", "abcdef1")
    (g / "refs/heads/main").write_text("1234567abcdef\n")
    assert system.git_head(tmp_path) == ("main", "1234567")
    assert system.git_head(tmp_path / "nope") == (None, None)


def test_job_state(tmp_path, monkeypatch):
    monkeypatch.setattr(system, "REQUEST_FILE", tmp_path / "analyze.request")
    now = time.time()
    svc = {"Id": "scanner-log-analyze.service"}
    assert system.job_state({}, {**svc, "ActiveState": "activating"}, now) == "running"
    assert system.job_state({}, {**svc, "ActiveState": "inactive"}, now) == "idle"
    # no systemd visible: fall back to a fresh, non-idle progress row
    assert system.job_state({"phase": "LLM chunk 1/2", "at": now - 60}, None, now) == "running"
    assert system.job_state({"phase": "LLM chunk 1/2", "at": now - 9999}, None, now) == "idle"
    system.request_analyze("digest")
    assert json.loads((tmp_path / "analyze.request").read_text())["mode"] == "digest"
    assert system.job_state({}, {**svc, "ActiveState": "inactive"}, now) == "queued"


def test_take_request(tmp_path, monkeypatch):
    from scanner_log import analyze
    monkeypatch.setattr(analyze, "REQUEST_FILE", tmp_path / "analyze.request")
    assert analyze.take_request() is None
    (tmp_path / "analyze.request").write_text('{"mode":"digest"}')
    assert analyze.take_request() == {"mode": "digest"}
    assert not (tmp_path / "analyze.request").exists()
    (tmp_path / "analyze.request").write_text("garbage")
    assert analyze.take_request() == {}


def test_system_page_renders(tmp_path, monkeypatch):
    from scanner_log import db, web
    conn = db.connect(tmp_path / "calls.db")
    now = time.time()
    conn.execute("INSERT INTO calls (started_at, duration, channel, transcript, transcribed_at, audio_path) "
                 "VALUES (?,?,?,?,?,?)", (now - 100, 3, "Fire Dispatch", "engine 5 respond", now - 90, "x.mp3"))
    conn.execute("INSERT INTO calls (started_at, duration, channel, transcribed_at, transcribe_error, audio_path) "
                 "VALUES (?,?,?,?,?,?)", (now - 50, 2, "Sheriff", now - 40, "boom", "y.mp3"))
    conn.execute("INSERT INTO analyzer_runs (started_at, finished_at, calls, trigger, mode) VALUES (?,?,?,?,?)",
                 (now - 500, now - 400, 10, "manual", "full"))
    conn.commit()
    monkeypatch.setattr(web, "_conn", conn)
    for mod in (system,):
        monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
        monkeypatch.setattr(mod, "REQUEST_FILE", tmp_path / "analyze.request")
        monkeypatch.setattr(mod, "LOG_FILE", tmp_path / "analyze.log")
    monkeypatch.setattr(system, "OLLAMA_URL", "http://127.0.0.1:9")  # nothing listens: page must still render
    (tmp_path / "analyze.log").write_text("2026-12-04 INFO run 1 start\n2026-12-04 ERROR bad\n")
    c = web.app.test_client()
    r = c.get("/system")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "Run analyzer now" in body and "Retry failed transcriptions (1)" in body and "ERROR bad" in body
    r = c.post("/system/analyze", data={"mode": "full"})
    assert r.status_code == 302 and (tmp_path / "analyze.request").exists()
    r = c.post("/system/retry-transcripts")
    assert r.status_code == 302
    assert conn.execute("SELECT transcribed_at FROM calls WHERE transcribe_error IS NOT NULL").fetchone()[0] is None
    assert c.get("/api/system/job").get_json()["state"] == "queued"


def test_api_today(tmp_path, monkeypatch):
    from scanner_log import db, web
    conn = db.connect(tmp_path / "calls.db")
    now = time.time()
    for i, (ch, tx) in enumerate([("Fire Dispatch", "engine 5 respond"), ("Sheriff", ""),
                                  ("Sheriff", "unit 12 clear")]):
        conn.execute("INSERT INTO calls (started_at, duration, channel, transcript, transcribed_at, audio_path) "
                     "VALUES (?,?,?,?,?,?)", (now - 300 + i * 60, 3, ch, tx, now, f"{i}.mp3"))
    for title, interest, near in [("Grass fire", 4, 1), ("Traffic stop", 1, 0), ("Crash", 3, 0)]:
        cur = conn.execute("INSERT INTO incidents (created_at, updated_at, first_call_at, last_call_at, title, "
                           "interest, near) VALUES (?,?,?,?,?,?,?)", (now, now, now - 300, now - 200, title,
                                                                      interest, near))
        conn.execute("INSERT INTO incident_calls (incident_id, call_id) VALUES (?, 1)", (cur.lastrowid,))
    conn.execute("INSERT INTO digests (day, updated_at, text) VALUES (?,?,?)",
                 (time.strftime("%Y-%m-%d"), now, "Quiet day."))
    conn.commit()
    monkeypatch.setattr(web, "_conn", conn)
    d = web.app.test_client().get("/api/today").get_json()
    assert d["calls"] == 3 and d["digest"] == "Quiet day."
    assert [i["title"] for i in d["near"]] == ["Grass fire"]
    assert [i["title"] for i in d["notable"]] == ["Crash"] and d["routine_count"] == 1
    assert [c["transcript"] for c in d["recent"]] == ["unit 12 clear", "engine 5 respond"]
    assert d["recorder_alive"] is False
