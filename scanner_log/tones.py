"""Detect fire/EMS paging tones (two-tone sequential, "Quick Call II" style) in call audio.

A tone-out is a steady single tone (~0.5-1.5 s, "A") followed by another (~1-8 s, "B"), in the
roughly 280-3000 Hz range. Speech never holds one pure frequency that long, so this is decided
entirely in code: no LLM, no guessing.

`detect(audio)` returns the steady tones found (freq Hz, start s, duration s); `pairs()` turns
them into (A, B) pages, stored per call in `call_tones`. Pairs are named on the /tones page
(`tone_names`), which suggests a name from the speech that follows each pair: dispatchers say
the agency right after the tones ("Springfield, Ambulance 12, respond to ...").

Backfill older calls:  python -m scanner_log.tones [days]
"""
from __future__ import annotations

import re
import sys
import time
from collections import Counter
from dataclasses import dataclass

import numpy as np

RATE = 16000
FRAME = 0.05            # s, analysis window and hop
MIN_TONE = 0.4          # s, shortest steady tone we count
PURITY = 0.55           # share of frame energy within +-1 bin of the peak (+ harmonics ignored)
FMIN, FMAX = 250.0, 3200.0
TOL = 0.015             # relative frequency tolerance when matching a known pair (1.5%)


@dataclass(frozen=True)
class Tone:
    freq: float
    start: float
    duration: float


def _frames(audio: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per-frame peak frequency (Hz, refined by parabolic interpolation) and purity (0..1)."""
    n = int(RATE * FRAME)
    if len(audio) < n:
        return np.zeros(0), np.zeros(0)
    x = audio.astype(np.float64)
    nfr = len(x) // n
    fr = x[: nfr * n].reshape(nfr, n) * np.hanning(n)
    nfft = 4096
    spec = np.abs(np.fft.rfft(fr, nfft)) ** 2
    freqs = np.fft.rfftfreq(nfft, 1 / RATE)
    band = (freqs >= FMIN) & (freqs <= FMAX)
    sb = spec[:, band]
    k = sb.argmax(axis=1)
    total = spec.sum(axis=1) + 1e-12
    idx = np.arange(nfr)
    # Energy around the peak (Hann main lobe at nfft 4096 for an 800-sample frame is ~+-10 bins).
    w = 12
    cs = np.concatenate([np.zeros((nfr, 1)), np.cumsum(sb, axis=1)], axis=1)
    peak_e = cs[idx, np.minimum(k + w + 1, sb.shape[1])] - cs[idx, np.maximum(k - w, 0)]
    purity = peak_e / total
    # parabolic interpolation on log magnitude for a sub-bin frequency estimate
    off = band.argmax()
    kk = np.clip(k + off, 1, spec.shape[1] - 2)
    a, b, c = (np.log(spec[idx, kk - 1] + 1e-12), np.log(spec[idx, kk] + 1e-12), np.log(spec[idx, kk + 1] + 1e-12))
    denom = a - 2 * b + c
    with np.errstate(divide="ignore", invalid="ignore"):
        delta = np.where(np.abs(denom) > 1e-12, 0.5 * (a - c) / denom, 0.0)
    f = (kk + delta) * RATE / nfft
    # silence/quiet frames can't be tones
    loud = np.sqrt(fr.var(axis=1)) > 0.01 * (np.abs(x).max() + 1e-9)
    return f, np.where(loud, purity, 0.0)


def detect(audio: np.ndarray) -> list[Tone]:
    """Steady tones in 16 kHz mono audio (int16 or float)."""
    f, p = _frames(audio)
    tones, i, n = [], 0, len(f)
    while i < n:
        if p[i] < PURITY:
            i += 1
            continue
        j = i + 1
        while j < n and p[j] >= PURITY and abs(f[j] - f[i]) <= max(6.0, 0.01 * f[i]):
            j += 1
        dur = (j - i) * FRAME
        if dur >= MIN_TONE:
            tones.append(Tone(round(float(np.median(f[i:j])), 1), round(i * FRAME, 2), round(dur, 2)))
        i = j
    return tones


def pairs(tones: list[Tone], max_gap: float = 0.6) -> list[tuple[float, float]]:
    """Consecutive A (short) -> B (longer) tones with a small gap = one page. Long single tones
    (B-only, "long tone" pages) come back as (f, 0.0)."""
    out, i = [], 0
    while i < len(tones):
        a = tones[i]
        if i + 1 < len(tones):
            b = tones[i + 1]
            if b.start - (a.start + a.duration) <= max_gap and a.duration <= 2.0 and abs(a.freq - b.freq) > 15:
                out.append((a.freq, b.freq))
                i += 2
                continue
        if a.duration >= 2.0:
            out.append((a.freq, 0.0))
        i += 1
    return out


def close(x: float, y: float) -> bool:
    return (x == 0 and y == 0) or (x > 0 and y > 0 and abs(x - y) <= TOL * y)


def same_pair(p: tuple[float, float], q: tuple[float, float]) -> bool:
    return close(p[0], q[0]) and close(p[1], q[1])


def name_for(pair: tuple[float, float], names: dict[tuple[float, float], str]) -> str | None:
    for known, name in names.items():
        if same_pair(pair, known):
            return name
    return None


def fmt_pair(pair: tuple[float, float]) -> str:
    return f"{pair[0]:.1f}" + (f" / {pair[1]:.1f} Hz" if pair[1] else " Hz (long tone)")


def group(rows: list[tuple[float, float]]) -> list[list[tuple[float, float]]]:
    """Cluster measured pairs that are the same page (frequency estimates wobble by ~0.5 Hz)."""
    groups: list[list[tuple[float, float]]] = []
    for p in rows:
        for g in groups:
            if same_pair(p, g[0]):
                g.append(p)
                break
        else:
            groups.append([p])
    return groups


_LEAD = re.compile(r"^\s*([A-Za-z][A-Za-z .'-]{2,40}?)\s*[,.]")


def suggest(transcripts: list[str]) -> list[tuple[str, int]]:
    """Most common lead phrase ("Springfield, Ambulance 12, respond..." -> "Springfield") in the speech
    after a pair's pages. A hint for naming, not a decision."""
    c: Counter[str] = Counter()
    for t in transcripts:
        m = _LEAD.match(t or "")
        if m and not re.match(r"(?i)(ambulance|engine|medic|battalion|respond|attention|this is|copy|10-|channel)\b",
                              m.group(1)):
            c[m.group(1).strip().title()] += 1
    return c.most_common(3)


# ---------------------------------------------------------------- storage

def record(conn, call_id: int, audio: np.ndarray) -> list[tuple[float, float]]:
    found = pairs(detect(audio))
    conn.executemany("INSERT OR IGNORE INTO call_tones (call_id, a, b) VALUES (?,?,?)",
                     [(call_id, a, b) for a, b in found])
    conn.execute("UPDATE calls SET tones_checked=1 WHERE id=?", (call_id,))
    return found


def load_names(conn) -> dict[tuple[float, float], str]:
    return {(r["a"], r["b"]): r["name"] for r in conn.execute("SELECT a, b, name FROM tone_names")}


def backfill(days: float) -> None:
    import os
    from pathlib import Path

    from .db import connect
    from .recorder import load_audio
    data_dir = Path(os.environ.get("DATA_DIR", "/var/lib/scanner-log"))
    conn = connect(data_dir / "calls.db")
    rows = conn.execute("SELECT id, audio_path FROM calls WHERE tones_checked IS NULL AND audio_path IS NOT NULL"
                        " AND started_at > ? ORDER BY id", (time.time() - days * 86400,)).fetchall()
    hits = 0
    for n, r in enumerate(rows, 1):
        try:
            hits += bool(record(conn, r["id"], load_audio(data_dir / "audio" / r["audio_path"])))
        except Exception as e:  # missing/corrupt file: mark checked and move on
            print(f"call {r['id']}: {e}", file=sys.stderr)
            conn.execute("UPDATE calls SET tones_checked=1 WHERE id=?", (r["id"],))
        if n % 200 == 0:
            conn.commit()
            print(f"{n}/{len(rows)} calls, {hits} with tones", flush=True)
    conn.commit()
    print(f"done: {len(rows)} calls, {hits} with tones")


if __name__ == "__main__":
    backfill(float(sys.argv[1]) if len(sys.argv) > 1 else 7)
