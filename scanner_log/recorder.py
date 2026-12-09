"""scanner-log recorder: capture scanner audio, tag it with GLG metadata, save calls, transcribe.

Threads:
  serial  - polls GLG every POLL_INTERVAL and keeps the latest Reception; learns the scanner's
            database indexes for new channels (GSI) and keeps its avoids in line with the
            channel rules (channels.py)
  audio   - reads raw PCM from arecord, feeds the segmenter, writes finished calls; calls on
            `log`/`avoid` channels are saved but not queued for Whisper
  whisper - finds paging tones (tones.py), transcribes saved calls (also picks up any backlog
            after a restart), then checks for a real-time alert (realtime.py)
  housekeeper - retention + cleanup (retention.py): hourly, or when the web app drops
            DATA_DIR/cleanup.request. Its own thread so deleting never stalls audio capture.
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

from . import channels, corrections, realtime, retention, tones
from .db import connect
from .glg import Reception, parse_glg
from .segmenter import Call, CallSegmenter
from .uniden import Scanner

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
}

IN_RATE, IN_CH, OUT_RATE = 48000, 2, 16000
CHUNK_SECONDS = 0.1


class SerialPoller(threading.Thread):
    SYNC_EVERY = 30.0       # s between avoid reconciliations
    RETRY_LEARN = 60.0      # s before asking GSI about the same unknown channel again

    def __init__(self, port: str, interval: float, db_path: Path):
        super().__init__(name="serial", daemon=True)
        self.port, self.interval, self.db_path = port, interval, db_path
        self.latest: Reception | None = None
        self.healthy = False
        self.raw = ""

    def run(self) -> None:
        conn = connect(self.db_path)
        known = {(r[0], r[1]) for r in conn.execute("SELECT department, channel FROM channels WHERE dept_index IS NOT NULL")}
        tried: dict[tuple[str, str], float] = {}
        last_sync = 0.0
        while True:
            try:
                with serial.Serial(self.port, 115200, timeout=0.5) as port:
                    sc = Scanner(port)
                    log.info("serial open on %s", self.port)
                    while True:
                        line = sc.cmd("GLG")
                        if line.startswith("GLG"):
                            self.raw = line
                            self.latest = rx = parse_glg(line)
                            self.healthy = True
                            key = (rx.department, rx.channel) if rx and rx.active else None
                            if key and key not in known and time.time() - tried.get(key, 0) > self.RETRY_LEARN:
                                tried[key] = time.time()
                                if channels.learn(conn, rx, sc.gsi()):
                                    known.add(key)
                                    log.info("learned scanner indexes for %s › %s", *key)
                        if time.time() - last_sync > self.SYNC_EVERY:
                            last_sync = time.time()
                            for msg in channels.sync(conn, sc):
                                log.info("scanner avoid: %s", msg)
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


def save_call(conn, call: Call, data_dir: Path, mode: str = "normal") -> tuple[int, Path]:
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
    logged_only = mode != "normal"   # 'log', or 'avoid' that slipped through before the scanner knew
    cur = conn.execute(
        "INSERT INTO calls (started_at, duration, freq_tgid, modulation, system, department, channel,"
        " sys_tag, chan_tag, nac, audio_path, mode, transcribed_at, audio_bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (call.started_at, len(audio) / OUT_RATE, m.freq_tgid, m.modulation, m.system, m.department,
         m.channel, m.sys_tag, m.chan_tag, m.nac, str(rel), "log" if logged_only else None,
         time.time() if logged_only else None, path.stat().st_size),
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
        fixes, fixes_at = [], 0.0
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
                audio = load_audio(self.data_dir / "audio" / row["audio_path"])
                try:
                    if found := tones.record(conn, cid, audio):
                        log.info("call %d tones: %s", cid, ", ".join(tones.fmt_pair(p) for p in found))
                except Exception:
                    log.exception("tone detection failed for call %d", cid)
                segs, _ = model.transcribe(
                    audio, language="en", beam_size=5,
                    vad_filter=True, condition_on_previous_text=False,
                    initial_prompt=CFG["WHISPER_PROMPT"],
                )
                # Drop segments whisper itself thinks are not speech (it hallucinates on static).
                raw = " ".join(s.text.strip() for s in segs if s.no_speech_prob < 0.6).strip()
                if time.time() - fixes_at > 60:
                    fixes, fixes_at = corrections.load(conn), time.time()
                text = corrections.apply(raw, fixes)
                conn.execute("UPDATE calls SET transcript=?, transcript_raw=?, transcribed_at=?, transcribe_error=NULL"
                             " WHERE id=?", (text, raw if text != raw else None, time.time(), cid))
                log.info("call %d transcribed in %.1fs: %s", cid, time.time() - t0, text[:120])
                conn.commit()
                try:
                    realtime.check(conn, cid)
                except Exception:
                    log.exception("real-time alert check failed for call %d", cid)
            except Exception as e:  # keep going; mark so we don't loop on a bad file
                log.exception("transcribe failed for call %d", cid)
                conn.execute("UPDATE calls SET transcribed_at=?, transcribe_error=? WHERE id=?",
                             (time.time(), str(e)[:500], cid))
            conn.commit()


class Housekeeper(threading.Thread):
    """Retention + cleanup, hourly or on request from the web UI (retention.py)."""
    EVERY = 3600.0

    def __init__(self, db_path: Path, data_dir: Path):
        super().__init__(name="housekeeper", daemon=True)
        self.db_path, self.data_dir = db_path, data_dir

    def run(self) -> None:
        conn = connect(self.db_path)
        last = time.time() - self.EVERY + 300      # first scheduled run 5 min after start
        while True:
            try:
                what = retention.take_request(self.data_dir)
                if what is not None:
                    retention.run(conn, self.data_dir, "manual", what)
                    last = time.time()
                elif time.time() - last > self.EVERY:
                    retention.run(conn, self.data_dir, "hourly")
                    last = time.time()
            except Exception:
                log.exception("housekeeper")
            time.sleep(5)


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

    poller = SerialPoller(CFG["SERIAL_PORT"], CFG["POLL_INTERVAL"], db_path)
    poller.start()
    tx = Transcriber(db_path, data_dir)
    tx.start()
    Housekeeper(db_path, data_dir).start()

    seg = CallSegmenter(rate=OUT_RATE, hang=CFG["HANG_TIME"], min_duration=CFG["MIN_DURATION"])
    chunk_bytes = int(IN_RATE * CHUNK_SECONDS) * IN_CH * 2
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    last_status = last_rules = 0.0
    rules: dict = {}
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
                if now - last_rules > 15:
                    rules, last_rules = channels.load_rules(conn), now
                for call in seg.feed(chunk, poller.latest, now):
                    mode = channels.mode_for(rules, call.meta.department, call.meta.channel)
                    cid, path = save_call(conn, call, data_dir, mode)
                    log.info("call %d %.1fs %s | %s | %s | %s%s", cid, len(call.audio()) / OUT_RATE,
                             call.meta.freq_tgid, call.meta.system, call.meta.department, call.meta.channel,
                             "" if mode == "normal" else f" [{mode}: not transcribed]")
                    if mode == "normal":
                        tx.q.put(cid)
                if now - last_status > 2:
                    rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2))) if len(chunk) else 0.0
                    set_status(conn, glg=poller.raw, serial_ok=int(poller.healthy), audio_rms=round(rms, 1),
                               queue=tx.q.qsize(), heartbeat=now)
                    last_status = now
        finally:
            proc.kill()
        log.warning("arecord exited (rc=%s); restarting in 5s", proc.wait())
        time.sleep(5)


if __name__ == "__main__":
    main()
