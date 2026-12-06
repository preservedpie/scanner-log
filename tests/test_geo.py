import sqlite3

import pytest

from scanner_log import geo
from scanner_log.db import SCHEMA, migrate


def q(loc):
    return [x for x, _ in geo.queries(loc)]


def test_address_with_cross_streets_and_town():
    assert q("123 Maple Street / Oak Avenue / Elm Road, Shelbyville") == [
        "123 Maple Street, Shelbyville, Wisconsin", "Maple Street, Shelbyville, Wisconsin",
        "Shelbyville, Wisconsin"]


def test_cross_street_phrases_are_dropped():
    assert q("42 Birch Road, cross streets Cedar Drive and Pine Drive, Ogdenville")[0] == \
        "42 Birch Road, Ogdenville, Wisconsin"
    assert q("77 West Hill Road, near Mill Road")[0] == "77 West Hill Road, Wisconsin"
    assert q("500 Granite Way (cross streets Quarry Way)")[0] == "500 Granite Way, Wisconsin"
    assert q("1,234 Lakeview Lane (cross streets Shore Avenue and Dock Road), North Haverbrook")[0] == \
        "1234 Lakeview Lane, North Haverbrook, Wisconsin"


def test_town_of():
    assert q("900 River Bend Road, crosses of High Road in the Town of Capital")[0] == \
        "900 River Bend Road, Capital, Wisconsin"


@pytest.mark.parametrize("spoken,code", [
    ("P12, County Road XX-ray", "County Road XX"),
    ("County Road X-ray", "County Road X"),
    ("W100 County Road Double V Victor, Ogdenville", "County Road VV"),
    ("County Double B and E, Ogdenville", "County Road BB and E"),
    ("Highway KK West and Highway 55", "Highway KK West and Highway 55"),
    ("County Road V Victor", "County Road V"),
    ("100 County Trump E", "County Trump E"),
])
def test_county_road_letters(spoken, code):
    assert code in geo.parse(spoken).street


def test_intersection_falls_back_to_first_road():
    assert q("Highway KK West and Highway 55")[-1] == "Highway KK West, Wisconsin"


def test_empty():
    assert geo.queries("") == []
    assert geo.maps_url("") is None
    assert geo.maps_url("", 44.0, -88.5).endswith("44.00000%2C-88.50000")


def test_maps_url_uses_cleaned_text():
    assert geo.maps_url("123 Maple Street / Oak Avenue, Shelbyville") == \
        "https://www.google.com/maps/search/?api=1&query=123%20Maple%20Street%2C%20Shelbyville%2C%20Wisconsin"


def test_distance_and_bearing():
    a, b = (44.0, -88.0), (44.2, -87.8)  # ~17 mi apart
    assert 16 < geo.haversine_mi(a, b) < 18
    assert geo.bearing(a, b) == "NE"


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    migrate(c)
    c.execute("INSERT INTO incidents (id, created_at, updated_at, title, location) VALUES (1, 0, 0, 't', ?)",
              ("123 Maple Street, Shelbyville",))
    return c


def test_locate_falls_back_and_caches(conn, monkeypatch):
    monkeypatch.setattr(geo, "_budget", 10)
    asked = []

    def fake(qs, bounded):
        asked.append(qs)
        if qs.startswith("123"):
            return []  # address not in OSM
        return [{"lat": "44.14", "lon": "-88.00", "addresstype": "road", "display_name": "Maple Street, Shelbyville"}]

    inc = dict(conn.execute("SELECT * FROM incidents WHERE id=1").fetchone())
    geo.locate_incident(conn, inc, fake)
    assert inc["geo_kind"] == "road" and inc["geo_lat"] == 44.14
    assert asked == ["123 Maple Street, Shelbyville, Wisconsin", "Maple Street, Shelbyville, Wisconsin"]
    # Same location again: no lookups at all (geo_for matches); fresh incident: served from cache
    geo.locate_incident(conn, inc, fake)
    inc2 = dict(inc, id=1, geo_for=None)
    geo.locate_incident(conn, inc2, fake)
    assert len(asked) == 2
    d = geo.describe(inc)
    assert d["text"].startswith("≈") and d["dir"] == "N" and d["maps"]


def test_gazetteer_fallback_when_nothing_geocodes(conn, monkeypatch):
    monkeypatch.setattr(geo, "_budget", 10)
    inc = {"id": 1, "location": "", "near_hits": '["Springfield"]'}
    geo.locate_incident(conn, inc, lambda *a: [])
    assert inc["geo_kind"] == "local"
    assert geo.describe(inc)["text"] == "<0.3 mi"


def test_budget_exhausted_leaves_incident_for_next_run(conn, monkeypatch):
    monkeypatch.setattr(geo, "_budget", 0)
    inc = dict(conn.execute("SELECT * FROM incidents WHERE id=1").fetchone())
    geo.locate_incident(conn, inc, lambda *a: [])
    assert inc["geo_for"] is None


def test_single_word_is_only_a_town():
    assert geo.queries("Mary") == [("Mary, Wisconsin", "town")]
    assert q("Double G, Area 76") == ["County Road GG, Wisconsin"]


def test_implausible_answers_rejected():
    r = {"lat": 1, "lon": 2, "type": "cemetery", "label": "Saint Mary's Cemetery, Shelbyville"}
    assert not geo.plausible("Mary, Wisconsin", "town", r)
    road = {"lat": 1, "lon": 2, "type": "unclassified", "label": "Double Winds Way, Town of Shelbyville"}
    assert not geo.plausible("County Road GG, Wisconsin", "road", road)
    assert geo.plausible("123 Maple Street, Shelbyville, Wisconsin", "address",
                         {"type": "place", "label": "123, Maple Street, Shelbyville, Example County"})
