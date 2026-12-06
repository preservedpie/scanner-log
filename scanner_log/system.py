"""Diagnostics for the System page: systemd units, recorder/whisper health, analyzer jobs,
the LLM host, storage and version. Everything here is read-only except request_analyze()
and retry_failed_transcripts(), which the web UI exposes as buttons.

The web process runs as the unprivileged `scanner` user, so it never calls `systemctl start`:
it writes DATA_DIR/analyze.request and scanner-log-analyze.path starts the analyzer service.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from collections import deque
from importlib import metadata
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/var/lib/scanner-log"))
SRC_DIR = Path(os.environ.get("SRC_DIR", "/opt/scanner-log/src"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
REQUEST_FILE = DATA_DIR / "analyze.request"
LOG_FILE = DATA_DIR / "analyze.log"

UNITS = ["scanner-log-recorder.service", "scanner-log-web.service", "scanner-log-analyze.service",
         "scanner-log-analyze.timer", "scanner-log-analyze.path"]
UNIT_PROPS = ["Id", "ActiveState", "SubState", "Result", "ActiveEnterTimestamp", "ExecMainStartTimestamp",
              "NRestarts", "NextElapseUSecRealtime", "LastTriggerUSec", "UnitFileState", "MemoryCurrent"]


# ------------------------------------------------------------------ pure helpers (unit tested)

def parse_systemctl_show(text: str) -> list[dict]:
    """`systemctl show A B` prints KEY=VALUE blocks separated by blank lines."""
    out, cur = [], {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                out.append(cur)
            cur = {}
        elif "=" in line:
            k, v = line.split("=", 1)
            cur[k] = v
    if cur:
        out.append(cur)
    return out


def unix_ts(v: str | None) -> float | None:
    """systemctl --timestamp=unix gives '@1733300000'; empty / 'n/a' / '0' mean never."""
    if not v or not v.startswith("@"):
        return None
    try:
        t = float(v[1:])
    except ValueError:
        return None
    return t or None


def git_head(src: Path) -> tuple[str | None, str | None]:
    """(branch, short sha) by reading .git directly: the checkout is root-owned and git refuses
    'dubious ownership' when run as the scanner user."""
    g = src / ".git"
    try:
        head = (g / "HEAD").read_text().strip()
    except OSError:
        return None, None
    if not head.startswith("ref: "):
        return None, head[:7]
    ref = head[5:]
    branch = ref.rsplit("/", 1)[-1]
    try:
        return branch, (g / ref).read_text().strip()[:7]
    except OSError:
        pass
    try:
        for line in (g / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return branch, line[:7]
    except OSError:
        pass
    return branch, None


def tail(path: Path, n: int = 120) -> list[str]:
    try:
        with open(path, errors="replace") as f:
            return [line.rstrip("\n") for line in deque(f, n)]
    except OSError:
        return []


def job_state(progress: dict | None, unit: dict | None, now: float) -> str:
    """'running' / 'queued' / 'idle'. Trust systemd when we can see it; else the progress row
    (a progress update in the last 40 min that isn't 'idle')."""
    if unit and unit.get("ActiveState") in ("activating", "active", "deactivating") \
            and unit.get("Id", "").endswith(".service"):
        return "running"
    if REQUEST_FILE.exists():
        return "queued"
    if unit is None and progress and progress.get("phase") != "idle" and now - progress.get("at", 0) < 2400:
        return "running"
    return "idle"


# ------------------------------------------------------------------ actions

def request_analyze(mode: str = "full") -> None:
    tmp = REQUEST_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"mode": "digest" if mode == "digest" else "full", "at": time.time(), "by": "web"}))
    tmp.replace(REQUEST_FILE)  # atomic: the .path unit never sees a half-written file


def retry_failed_transcripts(conn) -> int:
    n = conn.execute("UPDATE calls SET transcribed_at=NULL WHERE transcribe_error IS NOT NULL "
                     "AND audio_path IS NOT NULL").rowcount
    conn.commit()
    return n


# ------------------------------------------------------------------ gatherers

def units() -> dict[str, dict]:
    try:
        r = subprocess.run(["systemctl", "show", "--timestamp=unix", "-p", ",".join(UNIT_PROPS), *UNITS],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {u["Id"]: u for u in parse_systemctl_show(r.stdout) if "Id" in u}


def _get_json(url: str, timeout: float = 3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def llm_info() -> dict:
    info: dict = {"url": OLLAMA_URL, "model": os.environ.get("LLM_MODEL", "qwen3.5:9b"), "ok": False}
    t = time.time()
    try:
        info["version"] = _get_json(f"{OLLAMA_URL}/api/version").get("version")
        info["latency_ms"] = round((time.time() - t) * 1000)
        info["loaded"] = _get_json(f"{OLLAMA_URL}/api/ps").get("models", [])
        info["installed"] = [{"name": m["name"], "size": m.get("size", 0)}
                             for m in _get_json(f"{OLLAMA_URL}/api/tags").get("models", [])]
        info["ok"] = True
    except Exception as e:  # show the error on the page instead of failing it
        info["error"] = str(e)
    return info


_dir_cache: dict[str, tuple[float, tuple[int, int]]] = {}


def dir_size(path: Path, ttl: float = 600) -> tuple[int, int]:
    """(bytes, files), cached: walking months of audio every page load is wasteful."""
    key = str(path)
    if key in _dir_cache and time.time() - _dir_cache[key][0] < ttl:
        return _dir_cache[key][1]
    total = files = 0
    for root, _, names in os.walk(path):
        for n in names:
            try:
                total += os.stat(os.path.join(root, n)).st_size
                files += 1
            except OSError:
                pass
    _dir_cache[key] = (time.time(), (total, files))
    return total, files


def storage() -> dict:
    du = shutil.disk_usage(DATA_DIR)
    db = sum(p.stat().st_size for p in DATA_DIR.glob("calls.db*") if p.is_file())
    audio, audio_files = dir_size(DATA_DIR / "audio")
    models, _ = dir_size(DATA_DIR / "models", ttl=86400)
    return {"disk_total": du.total, "disk_used": du.used, "disk_free": du.free, "db": db, "audio": audio,
            "audio_files": audio_files, "models": models,
            "retention_days": int(os.environ.get("AUDIO_RETENTION_DAYS", "90"))}


def version() -> dict:
    try:
        v = metadata.version("scanner-log")
    except metadata.PackageNotFoundError:
        v = None
    branch, sha = git_head(SRC_DIR)
    return {"package": v, "branch": branch, "commit": sha}


def db_stats(conn, now: float) -> dict:
    def one(sql, *a):
        row = conn.execute(sql, a).fetchone()
        return row[0] if row else None

    hour = now - 3600
    s = {
        "calls_total": one("SELECT COUNT(*) FROM calls"),
        "calls_1h": one("SELECT COUNT(*) FROM calls WHERE started_at >= ?", hour),
        "calls_24h": one("SELECT COUNT(*) FROM calls WHERE started_at >= ?", now - 86400),
        "last_call_at": one("SELECT MAX(started_at) FROM calls"),
        "pending": one("SELECT COUNT(*) FROM calls WHERE transcribed_at IS NULL"),
        "oldest_pending_at": one("SELECT MIN(started_at) FROM calls WHERE transcribed_at IS NULL"),
        "failed": one("SELECT COUNT(*) FROM calls WHERE transcribe_error IS NOT NULL"),
        "no_speech_24h": one("SELECT COUNT(*) FROM calls WHERE started_at >= ? AND transcribed_at IS NOT NULL "
                             "AND COALESCE(transcript,'') = '' AND transcribe_error IS NULL", now - 86400),
        "lag_avg": one("SELECT AVG(transcribed_at - started_at - duration) FROM calls WHERE started_at >= ? "
                       "AND transcribed_at IS NOT NULL AND transcribe_error IS NULL", hour),
        "lag_max": one("SELECT MAX(transcribed_at - started_at - duration) FROM calls WHERE started_at >= ? "
                       "AND transcribed_at IS NOT NULL AND transcribe_error IS NULL", hour),
        "last_analyzed_id": one("SELECT value FROM status WHERE key='analyze_last_call_id'"),
        "incidents_open": one("SELECT COUNT(*) FROM incidents WHERE status='open'"),
        "incidents_total": one("SELECT COUNT(*) FROM incidents"),
        "alerts_24h": one("SELECT COUNT(*) FROM alerts WHERE created_at >= ?", now - 86400),
    }
    s["unanalyzed"] = one("SELECT COUNT(*) FROM calls WHERE id > ?", int(s["last_analyzed_id"] or 0))
    s["recent_failures"] = [dict(r) for r in conn.execute(
        "SELECT id, started_at, channel, transcribe_error FROM calls WHERE transcribe_error IS NOT NULL "
        "ORDER BY id DESC LIMIT 5")]
    # calls per hour, oldest first, for the last 24 hours
    start = int(now // 3600 * 3600) - 23 * 3600
    counts = dict(conn.execute("SELECT CAST((started_at - ?) / 3600 AS INT) AS h, COUNT(*) FROM calls "
                               "WHERE started_at >= ? GROUP BY h", (start, start)).fetchall())
    s["hourly"] = [{"at": start + h * 3600, "n": counts.get(h, 0)} for h in range(24)]
    return s


def runs(conn, limit: int = 40) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM analyzer_runs ORDER BY id DESC LIMIT ?", (limit,)):
        d = dict(r)
        d["seconds"] = (d["finished_at"] - d["started_at"]) if d["finished_at"] else None
        out.append(d)
    return out


def collect(conn) -> dict:
    now = time.time()
    st = {r["key"]: (r["value"], r["updated_at"]) for r in conn.execute("SELECT key, value, updated_at FROM status")}
    try:
        prog = json.loads(st.get("analyze_progress", ("{}", 0))[0])
    except ValueError:
        prog = {}
    u = units()
    hist = runs(conn)
    ok = [r for r in hist if r["finished_at"] and not r["error"]]
    return {
        "now": now,
        "units": u,
        "systemd_ok": bool(u),
        "job": {"state": job_state(prog, u.get("scanner-log-analyze.service") if u else None, now),
                "progress": prog,
                "next_run": unix_ts(u.get("scanner-log-analyze.timer", {}).get("NextElapseUSecRealtime")),
                "avg_seconds": sum(r["seconds"] for r in ok) / len(ok) if ok else None},
        "runs": hist,
        "recorder": {
            "heartbeat_age": now - float(st["heartbeat"][0]) if "heartbeat" in st else None,
            "serial_ok": st.get("serial_ok", ("0",))[0] == "1",
            "glg": st.get("glg", ("",))[0],
            "audio_rms": st.get("audio_rms", ("",))[0],
        },
        "db": db_stats(conn, now),
        "llm": llm_info(),
        "storage": storage(),
        "version": version(),
        "log": tail(LOG_FILE),
    }
