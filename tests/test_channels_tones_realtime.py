"""Channel rules + scanner avoid sync, the Uniden XML parser, paging-tone detection, real-time alerts.
All names are fictional (the repo is public)."""
import numpy as np

from scanner_log import channels, realtime, tones, uniden
from scanner_log.db import connect
from scanner_log.glg import parse_glg
from scanner_log.places import Place, _variants, match

# ------------------------------------------------------------------ uniden XML

GLT = ('GLT,<XML>,<?xml version="1.0" encoding="utf-8"?><GLT>  <DEPT Index="101" Name="Example County" Avoid="Off" '
       'Q_Key="None" />  <DEPT Index="105" Name="State Police: Far Region " Avoid="T-Avoid" />  '
       '<Footer No="1" EOT="1"/></GLT>')
GSI = ('GSI,<XML>,<?xml version="1.0" encoding="utf-8"?><ScannerInfo Mode="Scan Mode">  <MonitorList Name="Full Database" '
       'Index="4294967295" ListType="FullDb" />  <System Name="Statewide Trunk" Index="900" Avoid="Off" />  '
       '<Department Name="State Police: Far Region" Index="105" Avoid="Off" />  <TGID Name="Far Post 1" Index="5001" '
       'Avoid="Off" TGID="TGID:1234" />  <Property F="Off" VOL="9" /></ScannerInfo>')


def test_parse_glt_and_gsi():
    items = uniden.parse_items(GLT)
    assert [(i.kind, i.index, i.name, i.avoid) for i in items] == [
        ("DEPT", "101", "Example County", "Off"), ("DEPT", "105", "State Police: Far Region", "T-Avoid")]
    g = uniden.parse_gsi(GSI)
    assert g["System"].index == "900" and g["Department"].index == "105" and g["TGID"].index == "5001"


# ------------------------------------------------------------------ rules + avoid sync

def rx(dept, chan, tg="1234"):
    return parse_glg(f"GLG,{tg},FM,0,,Simulcast,{dept},{chan},1,0,,,")


class FakeScanner:
    def __init__(self):
        self.sent = []

    def cmd(self, line):
        self.sent.append(line)
        return "AVD,OK"


def test_rule_precedence_and_cleanup(tmp_path):
    conn = connect(tmp_path / "c.db")
    channels.set_rule(conn, "Example County", "", "log")
    channels.set_rule(conn, "Example County", "Fire Dispatch", "normal")
    r = channels.load_rules(conn)
    assert channels.mode_for(r, "Example County", "Law Dispatch") == "log"
    assert channels.mode_for(r, "Example County", "Fire Dispatch") == "normal"
    assert channels.mode_for(r, "Other County", "Anything") == "normal"
    # setting a channel to what its department already says drops the channel rule
    channels.set_rule(conn, "Example County", "Fire Dispatch", "log")
    assert ("Example County", "Fire Dispatch") not in channels.load_rules(conn)
    channels.set_rule(conn, "Example County", "", "normal")
    assert channels.load_rules(conn) == {}


def test_learn_then_sync_avoid_and_undo(tmp_path):
    conn = connect(tmp_path / "c.db")
    assert channels.learn(conn, rx("State Police: Far Region", "Far Post 1"), uniden.parse_gsi(GSI))
    # GSI caught a different channel than GLG reported -> not learned
    assert not channels.learn(conn, rx("Example County", "Law Dispatch"), uniden.parse_gsi(GSI))
    sc = FakeScanner()
    channels.set_rule(conn, "State Police: Far Region", "", "avoid")
    channels.sync(conn, sc)
    assert sc.sent == ["AVD,DEPT,105,0,1"]
    channels.sync(conn, sc)                       # already applied: nothing more to send
    assert len(sc.sent) == 1
    channels.set_rule(conn, "State Police: Far Region", "", "normal")
    channels.sync(conn, sc)
    assert sc.sent[-1] == "AVD,DEPT,105,0,3"
    assert conn.execute("SELECT COUNT(*) FROM scanner_avoids").fetchone()[0] == 0


def test_channel_avoid_uses_channel_index(tmp_path):
    conn = connect(tmp_path / "c.db")
    channels.learn(conn, rx("State Police: Far Region", "Far Post 1"), uniden.parse_gsi(GSI))
    channels.set_rule(conn, "State Police: Far Region", "Far Post 1", "avoid")
    assert channels.desired_avoids(conn) == {("TGID", "5001"): "State Police: Far Region › Far Post 1"}


def test_plan_orders_undo_first():
    assert channels.plan({("DEPT", "2"): "b"}, {("DEPT", "1")}) == [("DEPT", "1", 3, ""), ("DEPT", "2", 1, "b")]


# ------------------------------------------------------------------ paging tones

def tone(f, secs, rate=16000, amp=8000):
    t = np.arange(int(rate * secs)) / rate
    return amp * np.sin(2 * np.pi * f * t)


def test_detects_two_tone_page_among_noise_and_speechlike_audio():
    rng = np.random.default_rng(1)
    babble = sum(tone(f, 2.0, amp=2000) * rng.random() for f in (220, 470, 900, 1400)) * \
        np.repeat(rng.random(40) > .5, 800)                       # choppy, multi-frequency: not a tone
    audio = np.concatenate([rng.normal(0, 300, 8000), tone(912.1, 1.0), tone(398.0, 3.0),
                            rng.normal(0, 300, 4000), babble]).astype(np.int16)
    found = tones.pairs(tones.detect(audio))
    assert len(found) == 1
    a, b = found[0]
    assert abs(a - 912.1) < 3 and abs(b - 398.0) < 3


def test_long_single_tone_and_naming():
    found = tones.pairs(tones.detect(tone(951.7, 4.0).astype(np.int16)))
    assert len(found) == 1 and abs(found[0][0] - 951.7) < 3 and found[0][1] == 0.0
    names = {(912.0, 398.2): "Example Rescue", (951.5, 0.0): "Long Tone FD"}
    assert tones.name_for((912.4, 397.9), names) == "Example Rescue"
    assert tones.name_for((951.9, 0.0), names) == "Long Tone FD"
    assert tones.name_for((912.4, 670.0), names) is None
    assert len(tones.group([(912.1, 398.0), (912.6, 398.3), (741.3, 489.9)])) == 2


def test_suggest_takes_agency_lead_words():
    s = tones.suggest(["Example Town, Ambulance 213, respond to a fall", "Example Town first responders, respond",
                       "Ambulance 121, Engine 111, respond", ""])
    assert s[0] == ("Example Town", 1) or s[0][0] == "Example Town"


# ------------------------------------------------------------------ real-time alerts

PLACES = (Place("Golden Corn Lane", 2, tuple(_variants("Golden Corn Lane"))),
          Place("My Street", 3, tuple(_variants("My Street"))))


def decide(text, dept="Example County", chan="Fire Paging", pages=()):
    return realtime.decide(text, dept, chan, list(pages), match(text, PLACES), {"My Street"})


def test_realtime_dispatch_in_town():
    d = decide("Springfield first responders and ambulance 12, respond to a fall at 100 Example Street")
    assert d and d.kind == "dispatch"


def test_realtime_ignores_roll_calls_radio_checks_and_distant_same_named_roads():
    assert decide("Shelbyville, Ogdenville, Springfield, North Haverbrook") is None      # roll call, no 'respond'
    assert decide("Springfield.", chan="Law Dispatch") is None
    assert decide("respond to 108 Golden Corn Lane", chan="Fire Dispatch") is None       # road name alone


def test_realtime_major_words_and_watch_place_and_pages():
    assert decide("shots fired near the Springfield park, units en route", chan="Law Dispatch").kind == "major"
    assert decide("smoke showing at 12 My Street, all units respond").kind in ("dispatch", "major")
    assert decide("", pages=["Example Rescue"]).kind == "page"
    assert decide("This is only a test in the event of an emergency", pages=["Example Rescue"]) is None


def test_realtime_check_writes_alert_once_per_cooldown(tmp_path, monkeypatch):
    monkeypatch.setattr(realtime.places, "load_places", lambda: PLACES)
    monkeypatch.setattr(realtime, "notify", lambda *a, **k: None)
    monkeypatch.setattr(realtime.places, "match", lambda text, places=None: match(text, PLACES))
    conn = connect(tmp_path / "c.db")
    for i in (1, 2):
        conn.execute("INSERT INTO calls (id, started_at, duration, department, channel, transcript, transcribed_at) "
                     "VALUES (?, 1000, 5, 'Example County', 'Fire Paging', "
                     "'Springfield fire, respond to a fire alarm', 1001)", (i,))
    assert realtime.check(conn, 1).kind == "dispatch"
    assert realtime.check(conn, 2) is None                       # same channel within the cooldown
    ext = conn.execute("SELECT external_id FROM alerts").fetchone()[0]
    assert realtime.call_id_of(ext) == 1
