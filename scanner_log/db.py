from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY,
    started_at REAL NOT NULL,
    duration REAL NOT NULL,
    freq_tgid TEXT,
    modulation TEXT,
    system TEXT,
    department TEXT,
    channel TEXT,
    sys_tag TEXT,
    chan_tag TEXT,
    nac TEXT,
    audio_path TEXT,
    transcript TEXT,
    transcribed_at REAL,
    transcribe_error TEXT
);
CREATE INDEX IF NOT EXISTS calls_started ON calls(started_at);
CREATE INDEX IF NOT EXISTS calls_untranscribed ON calls(id) WHERE transcribed_at IS NULL;
CREATE TABLE IF NOT EXISTS status (key TEXT PRIMARY KEY, value TEXT, updated_at REAL);

-- LLM-assembled incidents (one real-world event, possibly many calls/channels)
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    first_call_at REAL,
    last_call_at REAL,
    title TEXT NOT NULL,
    summary TEXT,
    category TEXT,
    location TEXT,
    interest INTEGER,
    status TEXT NOT NULL DEFAULT 'open',      -- open | closed
    near INTEGER NOT NULL DEFAULT 0,          -- computed in code from places.py
    near_hits TEXT,                           -- JSON list of matched place names
    alerted_interest INTEGER                  -- highest interest we've alerted at
);
CREATE INDEX IF NOT EXISTS incidents_last ON incidents(last_call_at);
CREATE TABLE IF NOT EXISTS incident_calls (
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    call_id INTEGER NOT NULL REFERENCES calls(id),
    PRIMARY KEY (incident_id, call_id)
);
CREATE INDEX IF NOT EXISTS incident_calls_call ON incident_calls(call_id);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    incident_id INTEGER REFERENCES incidents(id),
    external_id TEXT,
    title TEXT NOT NULL,
    message TEXT,
    delivered TEXT                            -- e.g. 'ha' or NULL if only shown in the UI
);

-- Day digests ("today so far"), regenerated each analyzer run.
CREATE TABLE IF NOT EXISTS digests (
    day TEXT PRIMARY KEY,                     -- YYYY-MM-DD local
    updated_at REAL NOT NULL,
    text TEXT NOT NULL,
    stats TEXT                                -- JSON facts computed in code
);

-- Third-party sources (NWS weather alerts, ...)
CREATE TABLE IF NOT EXISTS external_events (
    id TEXT PRIMARY KEY,                      -- source:native id
    source TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    starts_at REAL,
    ends_at REAL,
    severity TEXT,
    headline TEXT,
    description TEXT,
    url TEXT
);

-- Nominatim answers (geo.py); result NULL = nothing found
CREATE TABLE IF NOT EXISTS geocache (
    query TEXT PRIMARY KEY,
    result TEXT,
    fetched_at REAL NOT NULL
);

-- What the scanner calls each channel we've heard, with its database indexes (learned with GSI while
-- receiving). Keyed on the GLG names that calls are stored under.
CREATE TABLE IF NOT EXISTS channels (
    department TEXT NOT NULL,
    channel TEXT NOT NULL,
    system_name TEXT,
    system_index TEXT,
    dept_index TEXT,
    chan_kind TEXT,                           -- TGID | CFREQ
    chan_index TEXT,
    freq_tgid TEXT,
    first_seen REAL,
    last_seen REAL,
    PRIMARY KEY (department, channel)
);

-- What to do with a department (channel = '') or a single channel:
--   normal = record + transcribe + analyze; log = record only; avoid = the scanner skips it
CREATE TABLE IF NOT EXISTS channel_rules (
    department TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (department, channel)
);

-- Avoids the recorder has set on the scanner (AVD), so it can undo them when a rule goes away.
-- The serial thread owns the port and reconciles this table with channel_rules every 30 s.
CREATE TABLE IF NOT EXISTS scanner_avoids (
    kind TEXT NOT NULL,                       -- DEPT | TGID | CFREQ
    idx TEXT NOT NULL,
    label TEXT,
    applied_at REAL NOT NULL,
    reply TEXT,
    PRIMARY KEY (kind, idx)
);

-- Paging tones found in call audio (tones.py), and names given to tone pairs.
CREATE TABLE IF NOT EXISTS call_tones (
    call_id INTEGER NOT NULL REFERENCES calls(id),
    a REAL NOT NULL,
    b REAL NOT NULL,                          -- 0 = single long tone
    PRIMARY KEY (call_id, a, b)
);
CREATE TABLE IF NOT EXISTS tone_names (
    a REAL NOT NULL,
    b REAL NOT NULL,
    name TEXT NOT NULL,
    near INTEGER NOT NULL DEFAULT 0,          -- 1 = this agency covers home: a page is a real-time alert
    PRIMARY KEY (a, b)
);

-- Whisper fixes (corrections.py): whole-word phrase -> replacement
CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY,
    wrong TEXT NOT NULL UNIQUE,
    right TEXT NOT NULL,
    created_at REAL NOT NULL
);

-- Small key/value settings edited in the web UI (e.g. retention.audio_days).
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated_at REAL);

-- Retention / cleanup runs (retention.py), shown on /storage.
CREATE TABLE IF NOT EXISTS cleanup_runs (
    id INTEGER PRIMARY KEY,
    started_at REAL NOT NULL,
    finished_at REAL,
    trigger TEXT,                             -- hourly | manual
    request TEXT,                             -- JSON of a manual request (purge, vacuum)
    summary TEXT,                             -- JSON: what was deleted
    error TEXT
);

CREATE TABLE IF NOT EXISTS analyzer_runs (
    id INTEGER PRIMARY KEY,
    started_at REAL NOT NULL,
    finished_at REAL,
    from_call_id INTEGER,
    to_call_id INTEGER,
    calls INTEGER,
    incidents_new INTEGER,
    incidents_updated INTEGER,
    llm_seconds REAL,
    error TEXT
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    migrate(conn)
    ensure_fts(conn)
    return conn


# Full-text search over transcripts + channel names (SQLite FTS5, external content = calls).
# Triggers keep it current for every writer (recorder, corrections, retries); built once on first use.
FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS calls_fts USING fts5(
    transcript, department, channel, content='calls', content_rowid='id',
    tokenize="unicode61 remove_diacritics 2 tokenchars '-'");
CREATE TRIGGER IF NOT EXISTS calls_fts_ai AFTER INSERT ON calls BEGIN
    INSERT INTO calls_fts(rowid, transcript, department, channel)
    VALUES (new.id, new.transcript, new.department, new.channel);
END;
CREATE TRIGGER IF NOT EXISTS calls_fts_ad AFTER DELETE ON calls BEGIN
    INSERT INTO calls_fts(calls_fts, rowid, transcript, department, channel)
    VALUES ('delete', old.id, old.transcript, old.department, old.channel);
END;
CREATE TRIGGER IF NOT EXISTS calls_fts_au AFTER UPDATE OF transcript, department, channel ON calls BEGIN
    INSERT INTO calls_fts(calls_fts, rowid, transcript, department, channel)
    VALUES ('delete', old.id, old.transcript, old.department, old.channel);
    INSERT INTO calls_fts(rowid, transcript, department, channel)
    VALUES (new.id, new.transcript, new.department, new.channel);
END;
"""


def ensure_fts(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='calls_fts'").fetchone():
        return
    conn.executescript(FTS)
    conn.execute("INSERT INTO calls_fts(calls_fts) VALUES ('rebuild')")
    conn.commit()


# Columns added after the first release: (table, column, type)
MIGRATIONS = [("analyzer_runs", "trigger", "TEXT"), ("analyzer_runs", "mode", "TEXT"),
              # geo.py estimate of where an incident is
              ("incidents", "geo_lat", "REAL"), ("incidents", "geo_lon", "REAL"),
              ("incidents", "geo_kind", "TEXT"),   # address | road | place | town | local
              ("incidents", "geo_label", "TEXT"),  # what it matched (OSM display name)
              ("incidents", "geo_for", "TEXT"),  # location|hits the estimate was made for
              ("calls", "mode", "TEXT"),           # NULL/normal, or 'log' = not transcribed/analyzed
              ("calls", "tones_checked", "INTEGER"),     # 1 once tones.py has looked at it
              ("calls", "transcript_raw", "TEXT"),       # Whisper's text when a correction changed it
              ("calls", "audio_bytes", "INTEGER"),       # size of the mp3, for storage accounting
              ("calls", "keep", "INTEGER"),              # 1 = pinned: never pruned (retention.py)
              ("incidents", "keep", "INTEGER")]          # 1 = pinned with all its calls


def migrate(conn: sqlite3.Connection) -> None:
    for table, col, typ in MIGRATIONS:
        if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:  # another process added it first
                pass
    conn.commit()
