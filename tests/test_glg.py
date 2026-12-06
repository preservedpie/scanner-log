from scanner_log.glg import parse_glg


def test_idle_returns_none():
    assert parse_glg("GLG,,,,,,,,,,,,\r") is None


def test_not_glg():
    assert parse_glg("STS,0011,...") is None


def test_active_trunked_call():
    rx = parse_glg("GLG,25501,NFM,0,,Example County        ,Sheriff Dispatch  ,Law Dispatch   ,1,0,,,293\r")
    assert rx.freq_tgid == "25501"
    assert (rx.system, rx.department, rx.channel) == ("Example County", "Sheriff Dispatch", "Law Dispatch")
    assert rx.squelch_open and rx.active and rx.nac == "293"


def test_short_reply_and_glyph_bytes():
    rx = parse_glg("GLG,0154.4300,FM,0,,Fire\x06\x07,Ops,Tac 1,0")
    assert rx.system == "Fire" and not rx.active
