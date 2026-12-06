"""scanner-log recorder: capture scanner audio, tag it with GLG metadata, save calls, transcribe.

Threads:
  serial  - polls GLG every POLL_INTERVAL and keeps the latest Reception
  audio   - reads raw PCM from arecord, feeds the segmenter, writes finished calls
  whisper - transcribes saved calls (also picks up any backlog after a restart)
"""
from __future__ import annotations

import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import serial

from .db import connect
from .glg import Reception, parse_glg
from .segmenter import Call, CallSegmenter

log = logging.getLogger("scanner-log")

CFG = {
    "SERIAL_PORT": os.environ.get("SERIAL_PORT", "/dev/bcd436hp"),
    "AUDIO_DEVICE": os.environ.get("AUDIO_DEVICE", "hw:CARD=HLMSC4,DEV=1"),
    "DATA_DIR": Path(os.environ.get("DATA_DIR", "/var/lib/scanner-log")),
    "POLL_INTERVAL": float(os.environ.get("POLL_INTERVAL", "0.2")),
    "HANG_TIME": float(os.environ.get("HANG_TIME", "1.5")),
    "MIN_DURATION": float(os.environ.get("MIN_DURATION", "0.8")),
    "WHISPER_MODEL": os.environ.get("WHISPER_MODEL", "small.en"),
    "WHISPER_THREADS": int(os.environ.get("WHISPER_THREADS", "4")),
    "WHISPER_PROMPT": os.environ.get(
        "WHISPER_PROMPT",
        # Add local town/street names via WHISPER_PROMPT in /etc/scanner-log.env to improve accuracy.
        "Police, fire and EMS radio dispatch. 10-4, copy, en route, on scene.",
    ),
    "AUDIO_RETAIN_DAYS": int(os.environ.get("AUDIO_RETAIN_DAYS", "90")),
}

IN_RATE, IN_CH, OUT_RATE = 48000, 2, 16000
CHUNK_SECONDS = 0.1


class SerialPoller(threading.Thread):
    def __init__(self, port: str, interval: float):
        super().__init__(name="serial", daemon=True)
        self.port, self.interval = port, interval
        self.latest: Reception | None = None
        self.healthy = False
        self.raw = ""

    def run(self) -> None:
        while True:
            try:
                with serial.Serial(self.port, 115200, timeout=0.5) as s:
                    log.info("serial open on %s", self.port)
                    while True:
                        s.write(b"GLG\r")
                        line = s.read_until(b"\r").decode("latin-1")
                        if line.startswith("GLG"):
                            self.raw = line.strip()
                            self.latest = parse_glg(line)
                            self.healthy = True
                        time.sleep(self.interval)
            except (serial.SerialException, OSError) as e:
                self.healthy = False
                self.latest = None
                log.warning("serial error (%s); retrying in 5s", e)
                time.sleep(5)


def to_mono_16k(raw: bytes) -> np.ndarray:
    a = np.frombuffer(raw, dtype="<i2").reshape(-1, IN_CH).astype(np.int32)
    mono = a.mean(axis=1)
    n = len(mono) - len(mono) % 3
    # 48k -> 16k: average each group of 3 samples (cheap low-pass + decimate, fine for voice radio)
    return mono[:n].reshape(-1, 3).mean(axis=1).astype(np.int16)


def save_call(conn, call: Call, data_dir: Path) -> tuple[int, Path]:
    ts = datetime.fromtimestamp(call.started_at)
    rel = Path(ts.strftime("%Y/%m/%d")) / f"{ts.strftime('%H%M%S')}_{call.meta.freq_tgid.replace('/', '-')}.mp3"
    path = data_dir / "audio" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    audio = call.audio()
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "s16le", "-ar", str(OUT_RATE),
         "-ac", "1", "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", "32k", str(path)],
        input=audio.tobytes(), check=True,
    )
    m = call.meta
    cur = conn.execute(
        "INSERT INTO calls (started_at, duration, freq_tgid, modulation, system, department, channel,"
        " sys_tag, chan_tag, nac, audio_path) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (call.started_at, len(audio) / OUT_RATE, m.freq_tgid, m.modulation, m.system, m.department,
         m.channel, m.sys_tag, m.chan_tag, m.nac, str(rel)),
    )
    conn.commit()
    return cur.lastrowid, path


def load_audio(path: Path) -> np.ndarray:
    """Decode to 16 kHz mono float32 with ffmpeg (avoids faster-whisper's PyAV decoder,
    which breaks on PyAV version mismatches)."""
    pcm = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-f", "s16le",
                          "-ac", "1", "-ar", str(OUT_RATE), "pipe:1"], capture_output=True, check=True).stdout
    return np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0


class Transcriber(threading.Thread):
    def __init__(self, db_path: Path, data_dir: Path):
        super().__init__(name="whisper", daemon=True)
        self.q: queue.Queue[int] = queue.Queue()
        self.db_path, self.data_dir = db_path, data_dir

    def run(self) -> None:
        from faster_whisper import WhisperModel

        conn = connect(self.db_path)
        log.info("loading whisper model %s", CFG["WHISPER_MODEL"])
        model = WhisperModel(CFG["WHISPER_MODEL"], device="cpu", compute_type="int8",
                             cpu_threads=CFG["WHISPER_THREADS"],
                             download_root=str(self.data_dir / "models"))
        for (cid,) in conn.execute("SELECT id FROM calls WHERE transcribed_at IS NULL"
                                   " OR transcribe_error IS NOT NULL ORDER BY id"):
            self.q.put(cid)
        while True:
            try:
                cid = self.q.get(timeout=60)
            except queue.Empty:
                # Idle: pick up calls reset for retry from the web UI (System page).
                for (rid,) in conn.execute("SELECT id FROM calls WHERE transcribed_at IS NULL ORDER BY id"):
                    self.q.put(rid)
                continue
            row = conn.execute("SELECT audio_path FROM calls WHERE id=?", (cid,)).fetchone()
            if row is None:
                continue
            t0 = time.time()
            try:
                segs, _ = model.transcribe(
                    load_audio(self.data_dir / "audio" / row["audio_path"]), language="en", beam_size=5,
                    vad_filter=True, condition_on_previous_text=False,
                    initial_prompt=CFG["WHISPER_PROMPT"],
                )
                # Drop segments whisper itself thinks are not speech (it hallucinates on static).
                text = " ".join(s.text.strip() for s in segs if s.no_speech_prob < 0.6).strip()
                conn.execute("UPDATE calls SET transcript=?, transcribed_at=?, transcribe_error=NULL"
                             " WHERE id=?", (text, time.time(), cid))
                log.info("call %d transcribed in %.1fs: %s", cid, time.time() - t0, text[:120])
            except Exception as e:  # keep going; mark so we don't loop on a bad file
                log.exception("transcribe failed for call %d", cid)
                conn.execute("UPDATE calls SET transcribed_at=?, transcribe_error=? WHERE id=?",
                             (time.time(), str(e)[:500], cid))
            conn.commit()


def prune_audio(conn, data_dir: Path, days: int) -> None:
    if days <= 0:
        return
    cutoff = time.time() - days * 86400
    rows = conn.execute("SELECT id, audio_path FROM calls WHERE started_at < ? AND audio_path IS NOT NULL",
                        (cutoff,)).fetchall()
    for r in rows:
        (data_dir / "audio" / r["audio_path"]).unlink(missing_ok=True)
        conn.execute("UPDATE calls SET audio_path=NULL WHERE id=?", (r["id"],))
    conn.commit()
    if rows:
        log.info("pruned audio for %d calls older than %d days", len(rows), days)


def set_status(conn, **kv) -> None:
    now = time.time()
    conn.executemany("INSERT INTO status(key,value,updated_at) VALUES(?,?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                     [(k, str(v), now) for k, v in kv.items()])
    conn.commit()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")
    for noisy in ("httpx", "huggingface_hub", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    data_dir: Path = CFG["DATA_DIR"]
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "calls.db"
    conn = connect(db_path)

    poller = SerialPoller(CFG["SERIAL_PORT"], CFG["POLL_INTERVAL"])
    poller.start()
    tx = Transcriber(db_path, data_dir)
    tx.start()

    seg = CallSegmenter(rate=OUT_RATE, hang=CFG["HANG_TIME"], min_duration=CFG["MIN_DURATION"])
    chunk_bytes = int(IN_RATE * CHUNK_SECONDS) * IN_CH * 2
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    last_status = last_prune = 0.0
    while True:
        proc = subprocess.Popen(
            ["arecord", "-q", "-D", CFG["AUDIO_DEVICE"], "-f", "S16_LE", "-r", str(IN_RATE),
             "-c", str(IN_CH), "-t", "raw"], stdout=subprocess.PIPE)
        log.info("audio capture started on %s", CFG["AUDIO_DEVICE"])
        try:
            while True:
                raw = proc.stdout.read(chunk_bytes)
                if not raw:
                    break
                now = time.time()
                chunk = to_mono_16k(raw)
                for call in seg.feed(chunk, poller.latest, now):
                    cid, path = save_call(conn, call, data_dir)
                    log.info("call %d %.1fs %s | %s | %s | %s", cid, len(call.audio()) / OUT_RATE,
                             call.meta.freq_tgid, call.meta.system, call.meta.department, call.meta.channel)
                    tx.q.put(cid)
                if now - last_status > 2:
                    rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2))) if len(chunk) else 0.0
                    set_status(conn, glg=poller.raw, serial_ok=int(poller.healthy), audio_rms=round(rms, 1),
                               queue=tx.q.qsize(), heartbeat=now)
                    last_status = now
                if now - last_prune > 3600:
                    prune_audio(conn, data_dir, CFG["AUDIO_RETAIN_DAYS"])
                    last_prune = now
        finally:
            proc.kill()
        log.warning("arecord exited (rc=%s); restarting in 5s", proc.wait())
        time.sleep(5)


if __name__ == "__main__":
    main()
