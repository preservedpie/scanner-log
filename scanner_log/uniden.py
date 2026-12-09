"""Small client for the Uniden BCD436HP / BCD536HP remote-command protocol (serial over USB).

Only what scanner-log needs:
  GLG                      reception status (polled by the recorder)
  GSI                      scanner info XML: what is being received *with database indexes*
  GLT,SYS|DEPT|...,<idx>   list the systems / departments / channels under an index (XML, paged)
  AVD,<type>,<idx>,<st>    avoid: st 1 = avoid (saved on the scanner), 2 = temporary, 3 = stop avoiding

XML replies arrive as one or more `<CMD>,<XML>,...` packets, each with a
`<Footer No="n" EOT="0|1"/>`; we keep reading until EOT="1" (GSI has no footer: until </ScannerInfo>).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

FULL_DB = "4294967295"          # list index of "Full Database"
_ATTR = re.compile(r'(\w+)="([^"]*)"')
_ELEM = re.compile(r"<(\w+)\s([^<>]*?)/?>")


@dataclass(frozen=True)
class Item:
    kind: str          # SYS, DEPT, CFREQ, TGID, SITE, ...
    index: str
    name: str
    avoid: str         # "Off", "T-Avoid", "Avoid" (as the scanner reports it)
    attrs: dict


def parse_items(xml: str) -> list[Item]:
    out = []
    for m in _ELEM.finditer(xml):
        kind, attrs = m.group(1), dict(_ATTR.findall(m.group(2)))
        if kind in ("Footer", "GLT", "ScannerInfo", "XML") or "Index" not in attrs:
            continue
        out.append(Item(kind, attrs["Index"], attrs.get("Name", "").strip(), attrs.get("Avoid", ""), attrs))
    return out


def parse_gsi(xml: str) -> dict[str, Item]:
    """GSI -> {'System': Item, 'Department': Item, 'TGID'|'ConvFrequency': Item, 'Site': Item} (what's present)."""
    return {i.kind: i for i in parse_items(xml)}


class Scanner:
    """Wraps an open pyserial port. Not thread-safe: one owner (the recorder's serial thread)."""

    def __init__(self, port):
        self.s = port

    def cmd(self, line: str) -> str:
        self.s.reset_input_buffer()
        self.s.write(line.encode("ascii") + b"\r")
        return self.s.read_until(b"\r").decode("latin-1").strip()

    def xml(self, line: str, timeout: float = 8.0) -> str:
        self.s.reset_input_buffer()
        self.s.write(line.encode("ascii") + b"\r")
        buf, end = "", time.time() + timeout
        while time.time() < end:
            chunk = self.s.read(4096).decode("latin-1")
            if chunk:
                buf += chunk
                if 'EOT="1"' in buf or "</ScannerInfo>" in buf or buf.strip().endswith((",ERR", ",NG")):
                    break
        return buf

    def gsi(self) -> dict[str, Item]:
        return parse_gsi(self.xml("GSI", timeout=3))

    def list(self, kind: str, index: str = FULL_DB) -> list[Item]:
        return parse_items(self.xml(f"GLT,{kind},{index}"))

    def avoid(self, kind: str, index: str, status: int) -> str:
        return self.cmd(f"AVD,{kind},{index},{status}")
