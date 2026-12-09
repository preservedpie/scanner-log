"""Real-time alerts, decided in code as soon as a call is transcribed (no waiting for the hourly
LLM pass). Deliberately stricter than the analyzer's "near": a phone buzz needs one of

  * page    - paging tones whose pair is named and marked near home (tone_names.near = 1),
              unless the speech says it's a test page
  * dispatch - the home town (HOME_NAME/HOME_ALIASES) or a watch place is named on a fire/EMS
               channel together with "respond..." (a dispatch, not a roll call or radio check)
  * major   - the home town or a watch place is named together with big-event words
              (fire, shots, crash, trapped, evacuate, ...) on any channel

Generic or merely "distinctive" road names alone are not enough here: on a week of real traffic
they fired for same-named roads 30+ km away. The hourly analyzer still covers those.
One alert per channel per COOLDOWN.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass

from . import config, places
from .notify import notify

log = logging.getLogger("scanner-log")

COOLDOWN = float(os.environ.get("REALTIME_COOLDOWN_MIN", "10")) * 60
ENABLED = os.environ.get("REALTIME_ALERTS", "1") != "0"
FIRE_EMS = re.compile(r"fire|ems|rescue|paging|ambulance|first respond", re.I)
RESPOND = re.compile(r"\brespond(ing)?\b", re.I)
# Agencies are paged with their own tones for scheduled tests ("this is only a test"): no alert.
TEST_PAGE = re.compile(r"\b(only a test|test page|pager test|testing)\b", re.I)
MAJOR = re.compile(
    r"\b(fire|flames|smoke|shots?( fired)?|shooting|gun|stab\w*|crash|rollover|entrap\w*|trapped|"
    r"evacuat\w*|missing|amber alert|standoff|swat|hazmat|drown\w*|explosion|collapse)\b", re.I)


@dataclass(frozen=True)
class Decision:
    kind: str       # page | dispatch | major
    title: str


def watch_names() -> set[str]:
    return {p.name for p in places.load_places() if p.weight >= 3}


def decide(text: str, department: str, channel: str, near_pages: list[str], m: places.Match,
           watch: set[str]) -> Decision | None:
    """Pure: should this call buzz the phone? `near_pages` = names of near-home tone pairs heard in it."""
    if near_pages and not TEST_PAGE.search(text):
        return Decision("page", f"Page: {', '.join(near_pages)}")
    local = [h for h in m.hits if h == config.HOME_NAME or h in watch]
    if not local or not text:
        return None
    where = ", ".join(dict.fromkeys(local))
    if FIRE_EMS.search(f"{department} {channel}") and RESPOND.search(text):
        return Decision("dispatch", f"Dispatch near you: {where}")
    if MAJOR.search(text) and len(text.split()) >= 5:
        return Decision("major", f"Near you: {where}")
    return None


def recently_alerted(conn, department: str, channel: str, now: float) -> bool:
    return conn.execute("SELECT 1 FROM alerts WHERE external_id LIKE ? AND created_at>?",
                        (f"rt:{department}|{channel}#%", now - COOLDOWN)).fetchone() is not None


def call_id_of(external_id: str | None) -> int | None:
    """rt:<department>|<channel>#<call id> -> call id (for linking the alert to its call)."""
    if external_id and external_id.startswith("rt:") and "#" in external_id:
        return int(external_id.rsplit("#", 1)[1])
    return None


def check(conn, call_id: int) -> Decision | None:
    if not ENABLED:
        return None
    c = conn.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
    if c is None:
        return None
    text = c["transcript"] or ""
    near_pages = [r[0] for r in conn.execute(
        "SELECT n.name FROM call_tones t JOIN tone_names n ON n.near=1 AND ABS(n.a-t.a) <= 0.015*n.a "
        "AND ((n.b=0 AND t.b=0) OR (n.b>0 AND ABS(n.b-t.b) <= 0.015*n.b)) WHERE t.call_id=?", (call_id,))]
    d = decide(text, c["department"], c["channel"], near_pages, places.match(text), watch_names())
    now = time.time()
    if d is None or recently_alerted(conn, c["department"], c["channel"], now):
        return None
    msg = f'{c["channel"]} · {time.strftime("%-I:%M %p", time.localtime(c["started_at"]))}\n{text or "(tones only)"}'
    delivered = notify(d.title, msg, f"/?before={call_id + 1}")
    conn.execute("INSERT INTO alerts (created_at, external_id, title, message, delivered) VALUES (?,?,?,?,?)",
                 (now, f"rt:{c['department']}|{c['channel']}#{call_id}", d.title, msg, delivered))
    conn.commit()
    log.info("REALTIME ALERT (%s) call %d: %s", delivered or "ui-only", call_id, d.title)
    return d
