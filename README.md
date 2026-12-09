# scanner-log

Logs, records and transcribes everything a **Uniden BCD436HP** scanner hears.

- Polls the scanner's USB serial port with the `GLG` remote command (5×/sec) to get
  squelch state, frequency/TGID, and system › department › channel names.
- Captures the scanner's headphone audio through a USB audio interface (CUBILUX HLMS-C4)
  and cuts it into one MP3 per transmission, using squelch + TGID changes as boundaries.
- Transcribes each call locally with [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
  (CPU, int8; no cloud APIs).
- Stores everything in SQLite and serves a searchable web UI with audio playback on port 8080.
- **Hourly analyzer** (local LLM, `qwen3.5:9b` on Ollama, CPU only) groups calls into
  incidents, rates how interesting they are, decides in code whether they're near your home town,
  alerts, and writes a "today so far" briefing. Also pulls NWS weather alerts.

## Web UI

| Page | What |
|---|---|
| `/today` | briefing, alerts, weather, incidents: *Near you*, *Around the county*, routine (collapsed); browse by day |
| `/incident/<id>` | one incident's radio traffic across channels in time order, with **play all** |
| `/conversations` | back-and-forth on each channel (calls < 2 min apart), filter by day/channel/words, **play all** |
| `/` | every call, live; full-text search (prefix words, `"phrases"`, `-exclude`, `OR`) with range / near-home / paged / hide-log-only filters and a match count; paging tones shown as 🔔 chips; ✎ on a call opens it in Fixes |
| `/map` | incidents on an OpenStreetMap map (Leaflet, vendored), sized/coloured by interest, rough road/town guesses dashed; range, interest, near-home and category filters |
| `/trends` | 7-day stat tiles vs the week before; calls per day by department (channel-setting changes marked); weekday × hour heatmap; incidents per day by category; no-speech share; busiest channels this week vs last |
| `/storage` | (from System) retention policy with a dry-run preview, audio by kind × age, steady-state projection, run cleanup / compact database, purge a department, run history |
| `/corrections` | "Fixes": fix words Whisper keeps getting wrong, applied to all old and new transcripts; suggestions from near-misses of local names |
| `/channels` | everything heard (7 days), per department/channel: **normal**, **log** (audio only) or **avoid** (the scanner skips it) |
| `/tones` | fire/EMS paging tone pairs heard, with a suggested agency name; name them and mark the ones that cover home |
| `/system` | job control + diagnostics: run the analyzer now, rebuild today's summary, retry failed transcriptions; live job progress, run history, analyzer log, recorder/whisper/LLM/storage/service health |

**On-demand runs without privileges:** the web app (user `scanner`) writes
`/var/lib/scanner-log/analyze.request`; `scanner-log-analyze.path` sees it and starts the same
`scanner-log-analyze.service` the hourly timer uses, so runs never overlap (a request made during a
run starts right after it). The analyzer deletes the file as it starts and logs to
`/var/lib/scanner-log/analyze.log`.

## Analyzer: who decides what

Code decides the facts; the LLM only groups, rates and writes.

| Decided by code | Decided by the LLM |
|---|---|
| which calls are new; times; channels; counts | which calls form one incident (validated: ids must be real, one incident per call, "everything is one incident" answers rejected) |
| **near home**: `places.py` matches the town name, local road/place names from OpenStreetMap (`data/places.json`), and your own watch list | title, summary, category, interest 1–5 |
| alert thresholds: near & interest ≥ 3, or anything ≥ 5; re-alert only on escalation | the daily briefing's wording |

Interest scale: 5 major (structure fire, serious crash, standoff) · 4 notable (vehicle fire, rescue, highway blocked) ·
3 interesting/unusual (kitten in a storm drain, loose cows) · 2 routine · 1 trivial.

"Near" evidence: your town's name (`HOME_NAME`/`HOME_ALIASES`, incl. Whisper misspellings) = 3, a *distinctive* local name = 2 (a name that
doesn't exist anywhere else within 30 km), a generic local name (Main Street, Subway) = 1; near at ≥ 2.
Build the place list with `tools/build_places.py LAT LON > /etc/scanner-log/places.json` (Map data © OpenStreetMap
contributors, ODbL). Personal places go in `/etc/scanner-log/places.local.json`: `{"watch": ["Your Street"]}`.

Runs from `scanner-log-analyze.timer` at :05 every hour; a busy hour (~90 calls) takes ~5–7 min on the CPU.
Run by hand: `sudo -u scanner env $(grep -v '^#' /etc/scanner-log.env | xargs) /opt/scanner-log/.venv/bin/scanner-log-analyze`
or simply `systemctl start scanner-log-analyze`. History: `analyzer_runs` table, `/api/status`.

### Map links and distance estimate

Each incident with a location gets a **🗺 map** chip (Google Maps search for the cleaned-up spoken location) and,
when it can be placed, a **≈ distance + direction from home** chip (`≈4.2 mi SW`). `geo.py` does this in code:
it strips cross-street chatter, turns spoken county-road letters into codes ("Double V Victor" → `VV`,
"X-ray" → `X`), then asks OpenStreetMap Nominatim with looser and looser queries (address → road → first road
of an intersection → town), and falls back to the gazetteer coordinates of matched local places. Hover the chip
to see what it matched and how precise it is (address / road / place / town / local); road-level answers are the
middle of some stretch of that road, so treat them as rough. It is display-only: **near** still comes from `places.py`.

Nominatim gets only the incident address (never the home point), at most 1 request/s, 40 per analyzer run,
with every answer cached in the `geocache` table. Settings: `HOME_LATLON`, `GEO_REGION` (e.g. `Wisconsin`),
`GEOCODE=0` to turn lookups off, `GEOCODE_VIEWBOX`, `GEOCODE_MAX_PER_RUN`. Backfill older incidents:
`set -a; . /etc/scanner-log.env; set +a; runuser -u scanner -- env DATA_DIR=$DATA_DIR /opt/scanner-log/.venv/bin/python -m scanner_log.geo 14`.
Alerts include the estimate too.

### Channel filtering (`/channels`)

A scanner in Full Database mode hears everything in range, including statewide systems far away. Per department
or channel (a channel setting beats its department's):

- **normal**: record, transcribe, analyze.
- **log**: keep the audio only. No Whisper, no LLM, not in the digest. Saves CPU; switch back any time.
- **avoid**: the scanner itself skips it, so it never ties up the receiver while something you care about is
  talking. The recorder's serial thread reconciles the scanner with the rules every 30 s
  (`AVD,<DEPT|TGID|CFREQ>,<index>,0,1`, undone with status `3`; tested on a BCD436HP, firmware 1.28.14) and
  remembers what it set in `scanner_avoids`, so it only undoes its own avoids. The scanner's database index for a
  channel is learned with `GSI` the first time it is received, so an avoid takes effect once it's been heard.

### Paging tones (`/tones`)

Fire/EMS pagers are set off by two-tone sequential tones (≈1 s tone A, ≈3 s tone B; some agencies use one long
tone). `tones.py` finds them in every call's audio with an FFT (steady, pure tones ≥ 0.4 s in 250–3200 Hz), in
code, so it works when Whisper hears nothing. Each pair is listed with the most common words spoken after it as a
suggested name. Name the pair, and tick **near home** for the agencies that cover you. Backfill older calls with
`python -m scanner_log.tones 30` (run as the `scanner` user with the env file loaded).

### Real-time alerts

`realtime.py` checks each call as soon as it's transcribed, without waiting for the hourly analyzer. It alerts on:
a page for a near-home tone pair (scheduled test pages are skipped), the home town or a watch place named with
"respond…" on a fire/EMS channel, or the home town/watch place with big-event words (fire, shots, crash,
trapped, …). Same-named roads elsewhere are not enough, unlike the analyzer's "near". One alert per channel per
`REALTIME_COOLDOWN_MIN` (10). `REALTIME_ALERTS=0` turns it off.

### Search, corrections

Search uses an SQLite FTS5 index (`calls_fts`) over transcript, department and channel, kept current by triggers,
so every writer (recorder, corrections, retries) updates it; it's built on first start (~0.2 s per 6k calls).
Corrections (`corrections.py`) are whole-word, case-insensitive phrase → replacement rules stored in the DB (they're
about local names, so they stay out of the repo). Adding one rewrites matching transcripts at once and every new one
from then on; Whisper's original text is kept in `calls.transcript_raw`, so removing a rule restores it.

### Retention and cleanup (`/storage`)

Per call, the first matching class decides how long its audio is kept (0 = forever): **📌 pinned** (call or its
incident; forever), **important** (in a near-home or interest 3+ incident; 365 d, never less than normal),
**paged**, **log-only channel** (30 d), **no speech** (no transcript, no tones, no incident; 14 d, and the row itself
after 90 d), **normal** (90 d, `AUDIO_RETAIN_DAYS`). Transcripts/rows and incidents are kept forever unless you set a
limit; calls in an incident keep their row while the incident exists. The policy is stored in the DB (`settings`),
edited on `/storage` with a **preview** that shows exactly what the next run would delete before you save.

The recorder's housekeeper thread runs `retention.run()` hourly (first run 5 min after start) and when the web app
drops `DATA_DIR/cleanup.request` ("run cleanup now", "compact database", "purge a department"). Every run also deletes
audio files no row points to (older than an hour), clears rows whose file is gone, removes empty folders, stores
missing file sizes, checkpoints the WAL and optimizes the search index; `VACUUM` only on request. Runs are logged in
`cleanup_runs`. Deleting is permanent and never happens on a page load.

### Phone alerts

Alerts always show on `/today`. To also push them to a phone via Home Assistant, create a long-lived token in HA
(profile → Security → Long-lived access tokens, name it `scanner-log`) and set `HA_URL`, `HA_TOKEN`, `HA_NOTIFY`
in `/etc/scanner-log.env` (mode 600). Tapping the notification opens the incident page.

### Not included: court records

Wisconsin Circuit Court Access (WCCA) forbids automated scraping in its terms; the supported route is its paid
data subscription. Not wired in.

## Layout

| Path | What |
|---|---|
| `scanner_log/glg.py` | `GLG` reply parser |
| `scanner_log/uniden.py` | `GSI` / `GLT` / `AVD` remote commands (XML replies) |
| `scanner_log/channels.py` | channel rules, learning scanner indexes, keeping the scanner's avoids in sync |
| `scanner_log/tones.py` | paging-tone detection, pair naming helpers, backfill |
| `scanner_log/realtime.py` | real-time alert rules |
| `scanner_log/search.py`, `corrections.py` | FTS query builder; transcript corrections + suggestions |
| `scanner_log/retention.py` | retention policy, cleanup plan/apply, housekeeping, purge, storage overview |
| `scanner_log/trends.py` | numbers for the Trends page (`static/charts/charts.js` draws them, no dependencies) |
| `scanner_log/static/leaflet/` | Leaflet 1.9.4, vendored (BSD-2), so the map loads no third-party JS |
| `scanner_log/segmenter.py` | squelch/metadata → call boundaries (pure, unit-tested) |
| `scanner_log/recorder.py` | serial poller, audio capture, call writer, whisper worker |
| `scanner_log/web.py` | Flask UI + `/api/calls`, `/api/status` |
| `scanner_log/analyze.py` | hourly incidents / alerts / digest job |
| `scanner_log/config.py` | your area: `HOME_NAME`, `HOME_LATLON`, `AREA`, ... (all from the env file) |
| `scanner_log/places.py` | "near home" matching against the OSM place list |
| `scanner_log/geo.py` | map links + distance estimates |
| `scanner_log/conversations.py` | per-channel conversation grouping |
| `scanner_log/llm.py`, `notify.py` | Ollama client, Home Assistant push |
| `tools/build_places.py` | regenerate the gazetteer from OpenStreetMap |
| `deploy/` | systemd units, env example, `install.sh` |

## Deploy (Debian/Ubuntu, bare metal or an LXC)

```sh
git clone https://github.com/preservedpie/scanner-log.git /opt/scanner-log/src
/opt/scanner-log/src/deploy/install.sh        # re-run after git pull to update
$EDITOR /etc/scanner-log.env                  # set HOME_NAME, HOME_LATLON, AREA, ...
/opt/scanner-log/src/tools/build_places.py LAT LON > /etc/scanner-log/places.json
journalctl -fu scanner-log-recorder
```

Config lives in `/etc/scanner-log.env` (see `deploy/scanner-log.env.example` and `scanner_log/config.py`).
Needs `ffmpeg` and an [Ollama](https://ollama.com) server for the analyzer.
Data: `/var/lib/scanner-log/{calls.db,audio/YYYY/MM/DD/*.mp3,models/}`.

### Host side (if you run it in a Proxmox LXC)

In an unprivileged container, A udev rule on the host makes the scanner's tty and the
audio interface world-accessible and gives the tty a stable name:

```
# /etc/udev/rules.d/99-scanner.rules
SUBSYSTEM=="tty", ATTRS{idVendor}=="1965", ATTRS{idProduct}=="001a", MODE="0666", SYMLINK+="bcd436hp"
SUBSYSTEM=="sound", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="4dc7", MODE="0666"
```

and `/etc/pve/lxc/<ctid>.conf` has:

```
lxc.cgroup2.devices.allow: c 116:* rwm
lxc.cgroup2.devices.allow: c 166:* rwm
lxc.mount.entry: /dev/snd dev/snd none bind,optional,create=dir
lxc.mount.entry: /dev/bcd436hp dev/bcd436hp none bind,optional,create=file
```

If the scanner is unplugged/replugged, restart the container (`pct reboot <ctid>`) so the
tty bind-mount points at the new device node.

## Gotchas

- The scanner's headphone output follows its **volume** setting. At `VOL,0` nothing is recorded.
  Check/set over serial with `VOL` / `VOL,12` (the service does not change it).
- Whisper hallucinates on static; segments with `no_speech_prob >= 0.6` are dropped and
  VAD filtering is on. Add local place names to `WHISPER_PROMPT` for better accuracy.

## Tests

```sh
pip install -e '.[test]' && pytest
```
