from scanner_log.conversations import group
from scanner_log.places import Place, _variants, match

PLACES = (
    Place("Example Park", 2, tuple(_variants("Example Park"))),
    Place("Broadway Street", 1, tuple(_variants("Broadway Street"))),
    Place("High Street", 1, tuple(_variants("High Street"))),
    Place("Golden Corn Lane", 2, tuple(_variants("Golden Corn Lane"))),
)


def test_town_name_and_misspelling():
    assert match("units to Springfield for a lift assist", PLACES).near
    assert match("spring field fire respond", PLACES).near


def test_distinctive_alone_is_near():
    m = match("kitten stuck in the storm drain at Example Park", PLACES)
    assert m.near and m.hits == ["Example Park"]


def test_suffix_abbreviation():
    assert match("1220 golden corn ln", PLACES).near


def test_one_generic_is_not_near_two_are():
    assert not match("traffic stop on Broadway Street in Shelbyville", PLACES).near
    assert match("Broadway St and High Street", PLACES).near


def test_no_partial_word_match():
    assert not match("highstreetview", PLACES).near


def c(t, tg, d=5.0):
    return {"started_at": t, "duration": d, "freq_tgid": tg}


def test_group_by_talkgroup_and_gap():
    calls = [c(0, "A"), c(10, "B"), c(20, "A"), c(400, "A"), c(30, "B")]
    convs = group(calls, gap=120)
    assert [[x["started_at"] for x in conv] for conv in convs] == [[0, 20], [10, 30], [400]]
