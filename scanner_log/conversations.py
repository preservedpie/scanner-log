"""Group calls into conversations: consecutive calls on the same talkgroup/frequency
with no more than GAP seconds of silence between the end of one and the start of the next."""
from __future__ import annotations

GAP = 120.0


def group(calls: list[dict], gap: float = GAP) -> list[list[dict]]:
    """calls: dicts with started_at, duration, freq_tgid; any order. Returns conversations,
    each sorted by time, ordered by their first call."""
    open_by_tg: dict[str, list[dict]] = {}
    convs: list[list[dict]] = []
    for c in sorted(calls, key=lambda c: c["started_at"]):
        conv = open_by_tg.get(c["freq_tgid"])
        if conv is not None:
            last = conv[-1]
            if c["started_at"] - (last["started_at"] + last["duration"]) <= gap:
                conv.append(c)
                continue
        conv = [c]
        open_by_tg[c["freq_tgid"]] = conv
        convs.append(conv)
    return convs
