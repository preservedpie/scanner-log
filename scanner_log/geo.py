"""Estimate where an incident is, how far it is from home, and build a Google Maps link.

The incident `location` is whatever the LLM heard in the radio traffic ("123 Maple Street / Oak
Street, Springfield", "County Road X-ray"...). We clean it up, try a few progressively looser
queries against OpenStreetMap Nominatim (results cached in the DB, negative ones too), and fall
back to the coordinates of local gazetteer places the text matched (places.py). The result is an
*estimate* and is labelled with how precise it is: address, road, place, town or local.

Only incident addresses heard on the radio are sent to Nominatim; the home point never leaves
the box. Nominatim usage policy: max 1 request/s, identify the app, cache results.

Configure in /etc/scanner-log.env (see config.py for HOME_LATLON / GEO_REGION):
  GEOCODE=1                      # 0 disables Nominatim lookups (gazetteer fallback still works)
  GEOCODE_VIEWBOX=lon1,lat1,lon2,lat2   # search box (default: about 80 x 160 km around HOME_LATLON)
  GEOCODE_MAX_PER_RUN=40         # live lookups per analyzer run
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

from . import config, places

log = logging.getLogger("scanner-log-geo")

NOMINATIM = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
VIEWBOX = os.environ.get("GEOCODE_VIEWBOX", "")
ENABLED = os.environ.get("GEOCODE", "1") not in ("0", "false", "no", "")
MAX_PER_RUN = int(os.environ.get("GEOCODE_MAX_PER_RUN", "40"))
UA = "scanner-log/0.4 (homelab radio log; low volume, cached)"
NEG_TTL = 30 * 86400  # retry failed queries after a month (OSM gets edited)


def home() -> tuple[float, float] | None:
    """HOME_LATLON, else the centre of the place list, else None (then no distances are shown)."""
    h = config.home_latlon()
    if h:
        return h
    try:
        lat, lon = json.loads(places.DATA.read_text())["center"]
        return float(lat), float(lon)
    except Exception:
        return None


def viewbox() -> str:
    if VIEWBOX:
        return VIEWBOX
    h = home()
    return f"{h[1] - 1.0:.2f},{h[0] + 0.75:.2f},{h[1] + 1.0:.2f},{h[0] - 0.75:.2f}" if h else ""


def _sfx() -> str:
    return f", {config.GEO_REGION}" if config.GEO_REGION else ""


# ------------------------------------------------------------------ cleaning spoken locations

NATO = {"alpha": "A", "alfa": "A", "bravo": "B", "charlie": "C", "delta": "D", "echo": "E", "foxtrot": "F",
        "golf": "G", "hotel": "H", "india": "I", "juliet": "J", "juliett": "J", "kilo": "K", "lima": "L",
        "mike": "M", "november": "N", "oscar": "O", "papa": "P", "quebec": "Q", "romeo": "R", "sierra": "S",
        "tango": "T", "uniform": "U", "victor": "V", "whiskey": "W", "xray": "X", "x-ray": "X", "yankee": "Y",
        "zulu": "Z"}
# "County Road" etc. followed by up to 3 words that may spell a letter code.
_CODE = re.compile(r"\b(county(?: road| highway| trunk)?|highway|hwy|cty|cth)((?:\s+[a-z][a-z-]*){1,3})", re.I)
SUFFIX_WORDS = {"street", "st", "road", "rd", "drive", "dr", "lane", "ln", "court", "ct", "avenue", "ave", "way",
                "circle", "place", "trail", "boulevard", "blvd", "highway", "hwy", "parkway", "pkwy", "terrace"}
CUT = re.compile(r"(,?\s*\b(cross[- ]?streets?|crosses of|cross street|near|north of|south of|east of|west of|"
                 r"between|mile marker|exit|area \d+)\b.*$)", re.I)


def _token(w: str) -> tuple[str, str] | None:
    """('nato'|'bare', letters) if the word spells a road letter code, else None."""
    lw = w.lower().replace("-", "")
    if lw in NATO or lw in ("xray",):
        return "nato", NATO.get(lw, "X")
    if lw.endswith("xray") and 4 < len(lw) <= 6 and lw[:-3].isalpha():  # "XX-ray" -> XX
        return "bare", lw[:-3].upper()
    if len(lw) <= 2 and lw.isalpha() and lw not in ("of", "in", "at", "to", "on", "an", "by"):
        return "bare", lw.upper()
    return None


def _fix_code(m: re.Match) -> str:
    """Spoken county-road letters -> code: 'X-ray' -> X, 'Double V Victor' -> VV, 'Double B' -> BB,
    'K K' -> KK, 'V Victor' -> V. Words that aren't letters are left alone."""
    words = m.group(2).split()
    double = bool(words) and words[0].lower() == "double"
    if double:
        words = words[1:]
    code, prev, used = "", None, 0
    for w in words:
        tok = _token(w)
        if tok is None:
            break
        kind, letters = tok
        used += 1
        if prev and prev[0] == "bare" and kind == "nato" and prev[1][-1] == letters:
            prev = tok   # "V Victor": the phonetic just confirms the letter
            continue
        if double and code:
            if letters == code[0]:
                continue  # "Double V Victor"
            used -= 1
            break
        code += letters
        prev = tok
    if not code:
        return m.group(0)
    if double and len(code) == 1:
        code *= 2
    prefix = "County Road" if m.group(1).lower() in ("county", "cty", "cth") else m.group(1)
    rest = " ".join(words[used:])
    return f"{prefix} {code}" + (f" {rest}" if rest else "")


@dataclass
class Parsed:
    street: str        # "123 Maple Street" or "Highway KK and Highway 55" or a business name
    town: str | None   # trailing ", Springfield" if it looks like a town


def parse(location: str) -> Parsed | None:
    s = re.sub(r"\([^)]*\)", " ", location or "")
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)          # "1,234 Lakeview Lane" -> 1234
    s = re.sub(r"\bin the (town|village|city) of\b", ",", s, flags=re.I)
    town = None
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if len(parts) >= 2:
        last = re.sub(r"^(town|village|city) of\s+", "", parts[-1], flags=re.I).strip()
        words = last.lower().split()
        if (0 < len(words) <= 3 and not re.search(r"\d", last) and not (set(words) & SUFFIX_WORDS)
                and not CUT.search(last)):
            town = last
            parts = parts[:-1]
    s = ", ".join(parts)
    s = CUT.sub("", s)
    s = re.split(r"\s+/\s+", s)[0]                     # "123 Maple Street / Oak Avenue"
    s = re.sub(r"^double\s+([a-z])\b", lambda m: f"County Road {m.group(1).upper() * 2}", s.strip(), flags=re.I)
    s = _CODE.sub(_fix_code, s)
    s = re.sub(r"\s+", " ", s).strip(" ,.-")
    if not s and not town:
        return None
    return Parsed(s, town)


def queries(location: str) -> list[tuple[str, str]]:
    """Progressively looser (query, precision-if-matched) pairs, best first."""
    p = parse(location)
    if p is None:
        return []
    out: list[tuple[str, str]] = []
    t = f", {p.town}" if p.town else ""
    words = p.street.split()
    if len(words) == 1 and not re.search(r"\d", p.street):
        # One bare word ("Allouez", "Mary"): only worth trying as a town.
        p = Parsed("", p.town or p.street)
    if p.street:
        has_num = re.match(r"^[NSEW]?\d+[A-Za-z]?\s+\S", p.street)
        out.append((f"{p.street}{t}{_sfx()}", "address" if has_num else "road"))
        bare = re.sub(r"^[NSEW]?\d+[A-Za-z]?\s+", "", p.street)
        if bare != p.street:
            out.append((f"{bare}{t}{_sfx()}", "road"))
        if " and " in bare.lower():  # intersection: Nominatim can't do those, use the first road
            first = re.split(r"\s+and\s+", bare, flags=re.I)[0]
            out.append((f"{first}{t}{_sfx()}", "road"))
    if p.town:
        out.append((f"{p.town}{_sfx()}", "town"))
    seen: set[str] = set()
    return [(q, k) for q, k in out if not (q.lower() in seen or seen.add(q.lower()))]


def maps_url(location: str | None, lat: float | None = None, lon: float | None = None) -> str | None:
    """Google Maps search link. Uses the cleaned spoken location (Google is good at fuzzy text);
    falls back to coordinates when the location is empty."""
    qs = queries(location or "")
    if qs:
        q = qs[0][0]
    elif lat is not None and lon is not None:
        q = f"{lat:.5f},{lon:.5f}"
    else:
        return None
    return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(q)


# ------------------------------------------------------------------ distance

def haversine_mi(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def bearing(a: tuple[float, float], b: tuple[float, float]) -> str:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    y = math.sin(lon2 - lon1) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(lon2 - lon1)
    deg = (math.degrees(math.atan2(y, x)) + 360) % 360
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][round(deg / 45) % 8]


def describe(inc: dict) -> dict | None:
    """What the UI shows for an incident row (needs the geo_* columns)."""
    maps = maps_url(inc.get("location"), inc.get("geo_lat"), inc.get("geo_lon"))
    out: dict = {"maps": maps}
    h = home()
    if inc.get("geo_lat") is not None and h:
        pt = (inc["geo_lat"], inc["geo_lon"])
        d, b = haversine_mi(h, pt), bearing(h, pt)
        out.update(mi=d, dir=b, kind=inc.get("geo_kind"), label=inc.get("geo_label"),
                   text="<0.3 mi" if d < 0.3 else f"≈{d:.1f} mi {b}" if d < 10 else f"≈{d:.0f} mi {b}")
    return out if (maps or "mi" in out) else None


# ------------------------------------------------------------------ geocoding

_last_request = 0.0
_budget = MAX_PER_RUN


def _fetch(q: str, bounded: bool) -> list[dict]:
    global _last_request
    wait = 1.1 - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    params = {"q": q, "format": "jsonv2", "limit": 5}
    if viewbox():
        params.update(viewbox=viewbox(), bounded=1 if bounded else 0)
    req = urllib.request.Request(f"{NOMINATIM}?{urllib.parse.urlencode(params)}", headers={"User-Agent": UA})
    try:
        return json.load(urllib.request.urlopen(req, timeout=20))
    finally:
        _last_request = time.time()


def lookup(conn, q: str, fetch=_fetch) -> dict | None:
    """Cached Nominatim lookup: {'lat','lon','type','label'} or None. Raises LookupError when the
    per-run budget is used up (so callers leave the incident for the next run)."""
    global _budget
    row = conn.execute("SELECT result, fetched_at FROM geocache WHERE query=?", (q.lower(),)).fetchone()
    if row and (row["result"] is not None or time.time() - row["fetched_at"] < NEG_TTL):
        return json.loads(row["result"]) if row["result"] else None
    if not ENABLED:
        return None
    if _budget <= 0:
        raise LookupError("geocode budget used up")
    _budget -= 1
    try:
        res = fetch(q, True)
    except Exception as e:  # network trouble: don't cache, try again next run
        log.warning("geocode %r failed: %s", q, e)
        raise LookupError(str(e)) from e
    best = None
    if res:
        h = home()
        # Several towns can share a road name: the scanner hears mostly nearby traffic, so take the closest.
        r = min(res, key=lambda r: haversine_mi(h, (float(r["lat"]), float(r["lon"])))) if h else res[0]
        best = {"lat": float(r["lat"]), "lon": float(r["lon"]), "type": r.get("addresstype") or r.get("type"),
                "label": r.get("display_name", "")[:160]}
    conn.execute("INSERT INTO geocache (query, result, fetched_at) VALUES (?,?,?) ON CONFLICT(query) DO UPDATE "
                 "SET result=excluded.result, fetched_at=excluded.fetched_at",
                 (q.lower(), json.dumps(best) if best else None, time.time()))
    return best


def _gazetteer_point(hits: list[str]) -> tuple[float, float, str] | None:
    if config.HOME_NAME in hits and home():
        lat, lon = home()
        return lat, lon, config.HOME_NAME
    if not places.DATA.exists():
        return None
    by_name = {p["name"]: p for p in json.loads(places.DATA.read_text())["places"] if p.get("lat") is not None}
    pts = [by_name[h] for h in hits if h in by_name]
    if not pts:
        return None
    return (sum(p["lat"] for p in pts) / len(pts), sum(p["lon"] for p in pts) / len(pts),
            ", ".join(p["name"] for p in pts))


TOWNISH = {"city", "town", "village", "hamlet", "municipality", "suburb", "neighbourhood", "quarter", "locality",
           "isolated_dwelling"}
ROADISH = {"road", "highway", "residential", "unclassified", "tertiary", "secondary", "primary", "trunk", "motorway",
           "service", "track", "living_street", "motorway_link", "trunk_link", "primary_link", "secondary_link"}
COMPASS = {"north", "south", "east", "west", "n", "s", "e", "w", "county", "state", "highway", "road"}


def plausible(q: str, kind: str, r: dict) -> bool:
    """Nominatim is fuzzy: reject answers that don't contain the words we asked for."""
    if kind == "town":
        return r["type"] in TOWNISH
    street = q.split(",")[0].lower()
    label = r["label"].lower()
    words = [w for w in re.findall(r"[a-z0-9]{2,}", street)
             if w not in SUFFIX_WORDS and w not in COMPASS and w not in ("and", "the", "of")]
    return all(re.search(rf"\b{w}\b", label) for w in words)


def estimate(conn, location: str, hits: list[str], fetch=_fetch) -> dict | None:
    """Best guess {'lat','lon','kind','label'} for an incident, or None."""
    for q, kind in queries(location):
        r = lookup(conn, q, fetch)
        if r and plausible(q, kind, r):
            # A town-level answer to an address query is really just the town.
            if kind in ("address", "road") and r["type"] in TOWNISH | {"county"}:
                kind = "town"
            elif kind == "address" and r["type"] not in ("place", "house", "building", "house_number"):
                kind = "road" if r["type"] in ROADISH else "place"
            elif kind == "road" and r["type"] not in ROADISH:
                kind = "place"
            return {"lat": r["lat"], "lon": r["lon"], "kind": kind, "label": r["label"]}
    g = _gazetteer_point(hits)
    if g:
        return {"lat": g[0], "lon": g[1], "kind": "local", "label": f"local place: {g[2]}"}
    return None


def locate_incident(conn, inc: dict, fetch=_fetch) -> dict:
    """Fill geo_* on the incident if its location text changed since the last estimate."""
    loc = inc.get("location") or ""
    hits = json.loads(inc.get("near_hits") or "[]")
    key = loc + "|" + ",".join(hits)
    if inc.get("geo_for") == key:
        return inc
    try:
        e = estimate(conn, loc, hits, fetch)
    except LookupError:
        return inc
    vals = (e["lat"], e["lon"], e["kind"], e["label"]) if e else (None, None, None, None)
    conn.execute("UPDATE incidents SET geo_lat=?, geo_lon=?, geo_kind=?, geo_label=?, geo_for=? WHERE id=?",
                 (*vals, key, inc["id"]))
    inc.update(geo_lat=vals[0], geo_lon=vals[1], geo_kind=vals[2], geo_label=vals[3], geo_for=key)
    return inc


def main() -> None:
    """Backfill: `python -m scanner_log.geo [days]` (default 7)."""
    from pathlib import Path

    from .db import connect
    global _budget
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    days = float(sys.argv[1]) if len(sys.argv) > 1 else 7
    _budget = 10_000
    conn = connect(Path(os.environ.get("DATA_DIR", "/var/lib/scanner-log")) / "calls.db")
    rows = [dict(r) for r in conn.execute("SELECT * FROM incidents WHERE first_call_at >= ? ORDER BY id",
                                          (time.time() - days * 86400,))]
    found = 0
    for inc in rows:
        locate_incident(conn, inc)
        conn.commit()
        d = describe(inc)
        found += inc.get("geo_lat") is not None
        log.info("#%d %r -> %s", inc["id"], inc.get("location"),
                 f'{d["text"]} ({inc["geo_kind"]}: {inc["geo_label"]})' if d and "mi" in d else "-")
    log.info("%d/%d incidents located", found, len(rows))


if __name__ == "__main__":
    main()
