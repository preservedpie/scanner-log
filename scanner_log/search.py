"""Turn what someone types in the search box into an FTS5 query (db.calls_fts).

  county trunk        -> both words, as prefixes ("trunk" also finds "trunks")
  "county trunk e"    -> that exact phrase
  fire -alarm         -> fire, but not alarm
  smoke OR flames     -> either

Anything FTS5 would choke on is quoted, so user input can't produce a syntax error; callers still
fall back to LIKE if it does.
"""
from __future__ import annotations

import re

_TOKEN = re.compile(r'(-?)"([^"]*)"|(\S+)')


def fts_query(q: str) -> str | None:
    parts: list[str] = []
    positives = 0
    for m in _TOKEN.finditer(q or ""):
        neg, phrase, word = m.group(1), m.group(2), m.group(3)
        if word == "OR":
            if parts and parts[-1] != "OR":
                parts.append("OR")
            continue
        if word is not None:
            neg = "-" if word.startswith("-") and len(word) > 1 else ""
            word = word.lstrip("-")
            text = re.sub(r"[^\w'-]+", " ", word).strip()
            if not text:
                continue
            term = f'"{text}"*'   # a quoted string is a phrase; * makes its last token a prefix
        else:
            text = re.sub(r'["]', "", phrase).strip()
            if not text:
                continue
            term = f'"{text}"'
        if neg:
            parts.append(f"NOT {term}")
        else:
            parts.append(term)
            positives += 1
    while parts and parts[-1] == "OR":
        parts.pop()
    if not positives:
        return None
    # FTS5 needs a positive term before NOT: move negatives to the end
    pos = [p for p in parts if not p.startswith("NOT ")]
    neg = [p for p in parts if p.startswith("NOT ")]
    return " ".join(pos + neg)


def highlight_terms(q: str) -> list[str]:
    """Words/phrases to mark in results (positive ones only)."""
    out = []
    for m in _TOKEN.finditer(q or ""):
        if m.group(1) or (m.group(3) or "").startswith("-") or m.group(3) == "OR":
            continue
        t = (m.group(2) if m.group(2) is not None else m.group(3)).strip()
        if t:
            out.append(t)
    return out
