import numpy as np

from scanner_log.glg import parse_glg
from scanner_log.segmenter import CallSegmenter

RATE = 16000
CH = 1600  # 0.1 s


def rx(tgid="100", ch="Dispatch", sql="1"):
    return parse_glg(f"GLG,{tgid},NFM,0,,Sys,Dept,{ch},{sql},0,,,")


def run(seg, steps, t0=0.0):
    out, t = [], t0
    for meta, n in steps:
        for _ in range(n):
            t += 0.1
            out += seg.feed(np.ones(CH, np.int16), meta, t)
    return out, t


def test_single_call_with_hang_and_preroll():
    seg = CallSegmenter(rate=RATE, hang=1.0, min_duration=0.5, preroll=0.3)
    calls, _ = run(seg, [(None, 10), (rx(), 20), (None, 15)])
    assert len(calls) == 1
    dur = len(calls[0].audio()) / RATE
    # 0.3 preroll + 2.0 active + ~0.3 tail
    assert 2.4 <= dur <= 2.8, dur
    assert calls[0].meta.channel == "Dispatch"


def test_too_short_is_dropped():
    seg = CallSegmenter(rate=RATE, hang=1.0, min_duration=0.8, preroll=0.0)
    calls, _ = run(seg, [(rx(), 3), (None, 15)])
    assert calls == []


def test_tgid_change_splits_calls():
    seg = CallSegmenter(rate=RATE, hang=1.0, min_duration=0.5, preroll=0.0)
    calls, _ = run(seg, [(rx("100"), 10), (rx("200", "Fire"), 10), (None, 15)])
    assert [c.meta.freq_tgid for c in calls] == ["100", "200"]


def test_brief_drop_within_hang_stays_one_call():
    seg = CallSegmenter(rate=RATE, hang=1.5, min_duration=0.5, preroll=0.0)
    calls, _ = run(seg, [(rx(), 10), (None, 5), (rx(), 10), (None, 20)])
    assert len(calls) == 1


def test_names_fill_in_late():
    seg = CallSegmenter(rate=RATE, hang=1.0, min_duration=0.5, preroll=0.0)
    calls, _ = run(seg, [(rx(ch=""), 3), (rx(), 10), (None, 15)])
    assert calls[0].meta.channel == "Dispatch"
