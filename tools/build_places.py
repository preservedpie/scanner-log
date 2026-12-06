#!/usr/bin/env python3
"""Build scanner_log/data/places.json from OpenStreetMap (Overpass API).

Local = named roads/places within LOCAL_RADIUS of the town centre.
A local name is "distinctive" if the same name does NOT appear anywhere else within
WIDE_RADIUS (so "Main Street" or "Subway" only count as local alongside other evidence).

Data (c) OpenStreetMap contributors, ODbL.
Usage: tools/build_places.py LAT LON [LOCAL_M WIDE_M] > /etc/scanner-log/places.json
  LAT LON: centre of your home town (also a good HOME_LATLON). Defaults: 4500 m local, 30000 m wide.
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

if len(sys.argv) not in (3, 5):
    sys.exit(__doc__)
LAT, LON = float(sys.argv[1]), float(sys.argv[2])
LOCAL, WIDE = (int(sys.argv[3]), int(sys.argv[4])) if len(sys.argv) == 5 else (4500, 30000)

KEYS = ("amenity", "shop", "leisure", "office", "craft", "tourism", "building", "landuse", "waterway", "historic")


def overpass(radius: int, with_center: bool = True) -> list[dict]:
    sel = "".join(f'nwr["{k}"]["name"](around:{radius},{LAT},{LON});' for k in KEYS)
    out = "out tags center;" if with_center else "out tags;"
    q = f'[out:json][timeout:240];(way["highway"]["name"](around:{radius},{LAT},{LON});{sel});{out}'
    req = urllib.request.Request("https://overpass-api.de/api/interpreter",
                                 urllib.parse.urlencode({"data": q}).encode(),
                                 {"User-Agent": "scanner-log-gazetteer/0.1", "Accept": "application/json"})
    for attempt in range(4):
        try:
            return json.load(urllib.request.urlopen(req, timeout=300))["elements"]
        except urllib.error.HTTPError as e:
            if e.code not in (429, 502, 503, 504) or attempt == 3:
                raise
            time.sleep(30 * (attempt + 1))


def kind(t: dict) -> str:
    if "highway" in t:
        return "road"
    return next((f"{k}:{t[k]}" for k in KEYS if k in t), "place")


def main() -> None:
    local = overpass(LOCAL)
    wide = overpass(WIDE, with_center=False)
    local_ids = {(e["type"], e["id"]) for e in local}
    elsewhere: dict[str, int] = {}
    for e in wide:
        if (e["type"], e["id"]) not in local_ids:
            n = e["tags"]["name"].lower()
            elsewhere[n] = elsewhere.get(n, 0) + 1
    out: dict[str, dict] = {}
    for e in local:
        name = e["tags"]["name"]
        k = kind(e["tags"])
        if name in out:
            continue
        c = e.get("center") or {"lat": e.get("lat"), "lon": e.get("lon")}
        out[name] = {"name": name, "kind": k, "lat": c.get("lat"), "lon": c.get("lon"),
                     "distinctive": name.lower() not in elsewhere}
    json.dump({"center": [LAT, LON], "local_radius_m": LOCAL, "wide_radius_m": WIDE,
               "source": "OpenStreetMap contributors (ODbL) via Overpass",
               "places": sorted(out.values(), key=lambda p: p["name"])}, sys.stdout, indent=1)


if __name__ == "__main__":
    main()
