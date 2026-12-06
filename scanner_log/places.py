"""Decide whether radio traffic is about somewhere near home, in code (not by the LLM).

Evidence, scored per text:
  * the home town name itself (HOME_NAME / HOME_ALIASES, incl. speech-to-text spellings) -> 3
  * a distinctive local road/place name (doesn't exist elsewhere nearby)  -> 2
  * a generic local name (Main Street, Subway, ...)                       -> 1
  * a user-listed watch place (home street, school, work) from places.local.json -> 3
"near" means score >= NEAR_SCORE (2): one distinctive name, the town name, or
two generic local names together.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import config

NEAR_SCORE = 2
DATA = config.PLACES_FILE  # built by tools/build_places.py for your area
LOCAL = Path(os.environ.get("PLACES_LOCAL", "/etc/scanner-log/places.local.json"))

# OSM names that are just a category word; useless as evidence on dispatch audio.
CATEGORY_NAMES = {"fire department", "fire station", "post office", "police department", "village hall",
                  "town hall", "school", "church", "park", "cemetery", "library", "garage", "shop", "bar",
                  "restaurant", "gas station", "parking", "playground", "pond", "boat launch"}

TOWN_PATTERNS = config.HOME_ALIASES

SUFFIXES = {
    "street": ["street", "st"], "road": ["road", "rd"], "drive": ["drive", "dr"], "lane": ["lane", "ln"],
    "court": ["court", "ct"], "avenue": ["avenue", "ave"], "way": ["way"], "circle": ["circle"],
    "place": ["place"], "trail": ["trail"],
}


def norm(text: str) -> str:
    text = text.lower().replace("'", "").replace("saint ", "st ").replace("st. ", "st ")
    return " " + re.sub(r"[^a-z0-9]+", " ", text).strip() + " "


@dataclass(frozen=True)
class Place:
    name: str
    weight: int
    patterns: tuple[str, ...]


def _variants(name: str) -> list[str]:
    n = norm(name).strip()
    words = n.split()
    out = {n}
    if len(words) >= 2 and words[-1] in SUFFIXES:
        base = " ".join(words[:-1])
        out |= {f"{base} {s}" for s in SUFFIXES[words[-1]]}
    return sorted(out)


@lru_cache(maxsize=1)
def load_places() -> tuple[Place, ...]:
    places: list[Place] = []
    for p in (json.loads(DATA.read_text())["places"] if DATA.exists() else []):
        # Very short or numeric names ("BP", "1st Street") are too noisy to use alone.
        weight = 2 if p["distinctive"] else 1
        if len(norm(p["name"]).strip()) < 4 or norm(p["name"]).strip() in CATEGORY_NAMES:
            continue
        places.append(Place(p["name"], weight, tuple(_variants(p["name"]))))
    if LOCAL.exists():
        for name in json.loads(LOCAL.read_text()).get("watch", []):
            places.append(Place(name, 3, tuple(_variants(name))))
    return tuple(places)


@dataclass
class Match:
    score: int
    hits: list[str]

    @property
    def near(self) -> bool:
        return self.score >= NEAR_SCORE


def match(text: str, places: tuple[Place, ...] | None = None) -> Match:
    t = norm(text)
    hits: list[str] = []
    score = 0
    if any(re.search(rf" {p} ", t) for p in TOWN_PATTERNS):
        hits.append(config.HOME_NAME)
        score += 3
    for pl in places if places is not None else load_places():
        if any(f" {v} " in t for v in pl.patterns):
            hits.append(pl.name)
            score += pl.weight
    return Match(score, hits)
