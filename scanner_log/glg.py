"""Parse the Uniden BCD436HP / SDS remote-command `GLG` (Get reception status) reply.

GLG,[FRQ_TGID],[MOD],[ATT],[CTCSS_DCS],[NAME1],[NAME2],[NAME3],[SQL],[MUT],[SYS_TAG],[CHAN_TAG],[P25NAC]

When the scanner is scanning and nothing is received every field is empty.
NAME1/2/3 are system / department / channel (or TGID alias) names.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Reception:
    freq_tgid: str
    modulation: str
    system: str
    department: str
    channel: str
    squelch_open: bool
    muted: bool
    sys_tag: str
    chan_tag: str
    nac: str

    @property
    def active(self) -> bool:
        return bool(self.freq_tgid) and self.squelch_open


def _clean(s: str) -> str:
    # The scanner pads names with spaces and sometimes includes display glyph bytes.
    return "".join(ch for ch in s if ch.isprintable()).strip()


def parse_glg(line: str) -> Reception | None:
    """Return a Reception, or None if the line is not a GLG reply or nothing is being received."""
    line = line.strip()
    if not line.startswith("GLG,"):
        return None
    f = line.split(",")
    f += [""] * (13 - len(f))
    f = [_clean(x) for x in f]
    if not f[1]:
        return None
    return Reception(
        freq_tgid=f[1],
        modulation=f[2],
        system=f[5],
        department=f[6],
        channel=f[7],
        squelch_open=f[8] == "1",
        muted=f[9] == "1",
        sys_tag=f[10],
        chan_tag=f[11],
        nac=f[12],
    )
