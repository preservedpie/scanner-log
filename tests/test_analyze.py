from scanner_log.analyze import attach_short_neighbours, should_alert, validate
from scanner_log import analyze


def inc(ids, existing=0, **kw):
    return dict({"existing_id": existing, "title": "t", "summary": "s", "category": "fire",
                 "location": "", "call_ids": ids, "interest": 3, "status": "active"}, **kw)


def test_validate_drops_foreign_ids_and_dupes():
    out = validate([inc([1, 2, 99]), inc([2, 3])], {1, 2, 3}, set())
    assert [i["call_ids"] for i in out] == [[1, 2], [3]]


def test_validate_unknown_existing_becomes_new():
    out = validate([inc([1], existing=42), inc([2], existing=7)], {1, 2}, {7})
    assert [i["existing_id"] for i in out] == [0, 7]


def test_validate_rejects_degenerate_everything_incident():
    ids = list(range(30))
    out = validate([inc(ids), inc([1])], set(ids), set())
    assert len(out) == 1 and out[0]["call_ids"] == [1]


def test_validate_clamps_interest_and_category():
    out = validate([inc([1], interest=9, category="aliens")], {1}, set())
    assert out[0]["interest"] == 5 and out[0]["category"] == "other"


def test_should_alert():
    assert should_alert(True, 3, None)            # kitten in a storm drain near home
    assert not should_alert(False, 3, None)       # same thing in Shelbyville
    assert should_alert(False, 5, None)           # big event anywhere
    assert not should_alert(True, 3, 3)           # already alerted
    assert should_alert(True, 5, 3)               # escalated


def test_attach_short_neighbours():
    calls = [
        {"id": 1, "started_at": 100, "freq_tgid": "A", "transcript": "engine 21 respond to Example Park"},
        {"id": 2, "started_at": 110, "freq_tgid": "A", "transcript": "copy"},
        {"id": 3, "started_at": 112, "freq_tgid": "B", "transcript": "copy"},
        {"id": 4, "started_at": 500, "freq_tgid": "A", "transcript": "10-4"},
    ]
    by = {c["id"]: c for c in calls}
    assert attach_short_neighbours([1], by, calls) == [1, 2]


def test_county_alert_needs_spoken_evidence():
    from scanner_log.analyze import major_evidence
    knife = ["suspects in apartment five", "victim holding up in the apartment", "threaten them with it"]
    assert not major_evidence(knife, 3)
    assert not should_alert(False, 5, None, major_evidence(knife, 3))
    fire = ["respond to a structure fire", "smoke showing", "engine 21 on scene"]
    assert should_alert(False, 5, None, major_evidence(fire, 3))
    assert not major_evidence(fire[:1], 1)          # one call isn't enough
    assert should_alert(True, 3, None, False)       # near-home alerts don't need it


def test_volume_note_ordinary_day_says_nothing():
    assert analyze.volume_note(800, [780, 850, 760, 820, 900, 700, 810], partial=False) == ""


def test_volume_note_busy_and_quiet():
    prior = [800, 820, 790, 810, 805]
    assert analyze.volume_note(1200, prior, partial=False).startswith("busier than usual: 1200")
    q = analyze.volume_note(400, prior, partial=True)
    assert q.startswith("quieter than usual: 400") and q.endswith("by this time of day")


def test_volume_note_needs_history():
    # fewer than 3 prior days with data (e.g. right after install) -> no claim either way
    assert analyze.volume_note(5000, [0, 0, 800, 790], partial=False) == ""
