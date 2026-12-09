"""Fix Whisper's repeat mistakes in code ("County Trump" -> "County Trunk", misheard street and
town names) before anything else reads the text: search, digest, incidents, place matching, alerts.

A rule is a whole-word, case-insensitive phrase -> replacement (table `corrections`, edited on
/corrections). The original Whisper text is kept in calls.transcript_raw the first time a rule
changes a call, so deleting a rule puts the original wording back. Rules stay out of the repo:
they are about local names.

Suggestions (also on /corrections) are words heard several times that look like a local place
name but aren't spelled like one; a hint for a person to accept, never applied automatically.
"""
from __future__ import annotations

import difflib
import re
import time
from collections import Counter
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    wrong: str
    right: str
    pattern: re.Pattern


def compile_rule(wrong: str, right: str) -> Rule:
    words = [re.escape(w) for w in wrong.split()]
    return Rule(wrong, right, re.compile(r"(?<![\w-])" + r"[\s,-]+".join(words) + r"(?![\w-])", re.I))


def load(conn) -> list[Rule]:
    # longer phrases first, so "County Trump E" wins over "Trump"
    rows = conn.execute("SELECT wrong, right FROM corrections ORDER BY LENGTH(wrong) DESC").fetchall()
    return [compile_rule(r[0], r[1]) for r in rows]


def apply(text: str | None, rules: list[Rule]) -> str | None:
    if not text:
        return text
    for r in rules:
        text = r.pattern.sub(lambda _m, r=r: r.right, text)
    return text


def _like(word: str) -> str:
    return "%" + word.split()[0].replace("%", "").replace("_", "") + "%"


def reapply(conn, words: list[str] | None = None) -> int:
    """Re-run all rules over calls whose original text contains one of `words` (all calls if None).
    Returns how many transcripts changed."""
    rules = load(conn)
    sql = "SELECT id, transcript, transcript_raw FROM calls WHERE COALESCE(transcript_raw, transcript) IS NOT NULL"
    params: list = []
    if words:
        sql += " AND (" + " OR ".join(["COALESCE(transcript_raw, transcript) LIKE ?"] * len(words)) + ")"
        params = [_like(w) for w in words]
    changed = 0
    for r in conn.execute(sql, params).fetchall():
        raw = r["transcript_raw"] or r["transcript"]
        new = apply(raw, rules)
        if new != r["transcript"]:
            conn.execute("UPDATE calls SET transcript=?, transcript_raw=? WHERE id=?",
                         (new, raw if new != raw else None, r["id"]))
            changed += 1
    conn.commit()
    return changed


def add(conn, wrong: str, right: str) -> int:
    wrong, right = " ".join(wrong.split()), right.strip()
    if not wrong or wrong.lower() == right.lower():
        raise ValueError("nothing to correct")
    conn.execute("INSERT INTO corrections (wrong, right, created_at) VALUES (?,?,?) "
                 "ON CONFLICT(wrong) DO UPDATE SET right=excluded.right", (wrong, right, time.time()))
    return reapply(conn, [wrong])


def remove(conn, wrong: str) -> int:
    conn.execute("DELETE FROM corrections WHERE wrong=?", (wrong,))
    return reapply(conn, [wrong])


def counts(conn) -> dict[str, int]:
    """Calls each rule currently fixes (its phrase is in the original text)."""
    out = {}
    for r in load(conn):
        n = 0
        for (raw,) in conn.execute("SELECT transcript_raw FROM calls WHERE transcript_raw LIKE ?", (_like(r.wrong),)):
            n += bool(r.pattern.search(raw))
        out[r.wrong] = n
    return out


# ------------------------------------------------------------------ suggestions

_CAP = re.compile(r"\b[A-Z][a-z]{2,}\b")
GENERIC = {"street", "road", "drive", "lane", "avenue", "court", "county", "highway", "trail", "circle", "place",
           "north", "south", "east", "west", "center", "park", "creek", "lake", "river", "fire", "police",
           "department", "dispatch", "ambulance", "rescue", "responders", "first", "station", "school"}


def vocabulary(names: list[str]) -> set[str]:
    """Proper words from place / department / channel names. (A two-word phrase heard for a one-word
    name, "Ledge View" for "Ledgeview", is caught in suggest() by joining what was heard.)"""
    v = set()
    for n in names:
        for w in re.findall(r"[A-Za-z][a-z]{3,}", n):
            if w.lower() not in GENERIC:
                v.add(w.title())
    return v


def suggest(transcripts: list[str], vocab: set[str], existing: set[str], min_count: int = 2,
            limit: int = 30) -> list[tuple[str, str, int]]:
    """(heard, probably-meant, times) for words close to, but not, a known local name. Ordinary
    English words are skipped: if the heard word or the name it resembles also turns up in lowercase
    mid-sentence ("three units", "tree down"), it's a word, not a misheard name."""
    counts_: Counter[str] = Counter()
    lower: Counter[str] = Counter()          # words also used as ordinary lowercase words ("three", "tree")
    for t in transcripts:
        lower.update(re.findall(r"\b[a-z]{3,}\b", t or ""))
        caps = list(_CAP.finditer(t or ""))
        for m in caps:
            if len(m.group(0)) >= 4:
                counts_[m.group(0)] += 1
        for a, b in zip(caps, caps[1:]):       # adjacent capitalized pair, e.g. "Ledge View"
            if t[a.end():b.start()] == " ":
                counts_[f"{a.group(0)} {b.group(0)}"] += 1
    lower_vocab = {w.lower(): w for w in vocab}
    vocab_list = list(vocab)
    out = []
    for heard, n in counts_.most_common():
        if n < min_count or len(out) >= limit:
            continue
        h = heard.lower()
        if h in lower_vocab or h in existing or h.split()[0] in GENERIC:
            continue
        probe = heard.replace(" ", "").title() if " " in heard else heard
        if probe.lower() in lower_vocab:
            out.append((heard, lower_vocab[probe.lower()], n))
            continue
        if " " in heard or lower[h] >= 2:
            continue
        best = difflib.get_close_matches(heard.title(), vocab_list, n=1, cutoff=0.86)
        if best and best[0].lower().rstrip("s") != h.rstrip("s") and lower[best[0].lower()] < 2:
            out.append((heard, best[0], n))
    return out
