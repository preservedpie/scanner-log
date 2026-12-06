"""Split a continuous audio stream into calls using the scanner's squelch/metadata state.

Pure logic (no I/O) so it can be unit tested: feed it audio chunks along with the
latest Reception (or None) and it returns any calls that just finished.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace

import numpy as np

from .glg import Reception


@dataclass
class Call:
    started_at: float  # unix time
    meta: Reception
    chunks: list[np.ndarray] = field(default_factory=list)
    last_active: float = 0.0

    def audio(self) -> np.ndarray:
        return np.concatenate(self.chunks) if self.chunks else np.zeros(0, np.int16)


class CallSegmenter:
    def __init__(self, rate: int = 16000, hang: float = 1.5, min_duration: float = 0.8,
                 preroll: float = 0.3, max_duration: float = 300.0):
        self.rate = rate
        self.hang = hang
        self.min_samples = int(min_duration * rate)
        self.max_samples = int(max_duration * rate)
        self.preroll_samples = int(preroll * rate)
        self._preroll: deque[np.ndarray] = deque()
        self._preroll_len = 0
        self.current: Call | None = None

    def _push_preroll(self, chunk: np.ndarray) -> None:
        self._preroll.append(chunk)
        self._preroll_len += len(chunk)
        while self._preroll and self._preroll_len - len(self._preroll[0]) >= self.preroll_samples:
            self._preroll_len -= len(self._preroll.popleft())

    def _finish(self) -> Call | None:
        call, self.current = self.current, None
        if call is None:
            return None
        # Drop the trailing hang-time silence beyond a short tail.
        total = sum(len(c) for c in call.chunks)
        active_samples = total - int(max(0.0, (self._last_now - call.last_active) - 0.3) * self.rate)
        if active_samples < self.min_samples:
            return None
        audio = call.audio()[:max(active_samples, 0)]
        call.chunks = [audio]
        return call

    def feed(self, chunk: np.ndarray, rx: Reception | None, now: float) -> list[Call]:
        self._last_now = now
        done: list[Call] = []
        cur = self.current

        if rx is not None and rx.active:
            if cur is not None and rx.freq_tgid != cur.meta.freq_tgid:
                if (c := self._finish()) is not None:
                    done.append(c)
                cur = None
            if cur is None:
                pre = list(self._preroll)
                pre_s = sum(len(c) for c in pre) / self.rate
                cur = self.current = Call(started_at=now - pre_s, meta=rx, chunks=pre)
                self._preroll.clear()
                self._preroll_len = 0
            else:
                # Names can fill in a moment after the channel opens; keep the most complete.
                cur.meta = replace(rx, system=rx.system or cur.meta.system,
                                   department=rx.department or cur.meta.department,
                                   channel=rx.channel or cur.meta.channel)
            cur.chunks.append(chunk)
            cur.last_active = now
            if sum(len(c) for c in cur.chunks) >= self.max_samples:
                if (c := self._finish()) is not None:
                    done.append(c)
        else:
            if cur is not None:
                cur.chunks.append(chunk)
                if now - cur.last_active >= self.hang:
                    if (c := self._finish()) is not None:
                        done.append(c)
            else:
                self._push_preroll(chunk)
        return done
