"""Channel filtering: what to do with each department / channel, and keeping the scanner in step.

Modes (channel_rules; a channel rule beats its department's rule):
  normal  record, transcribe, analyze (default)
  log     record audio only: no Whisper, no LLM, not in the digest. Cheap, reversible.
  avoid   the scanner itself skips it (AVD), so it never ties up the receiver. Calls that slip
          through before the scanner knows are treated as `log`.

The scanner's database indexes are learned with GSI while a channel is being received (the
`channels` table), so an avoid can only be pushed once a department/channel has been heard
at least once. Everything heard has been, by definition.
"""
from __future__ import annotations

import time

MODES = ("normal", "log", "avoid")
AVD_ON, AVD_OFF = 1, 3          # AVD status: saved avoid / stop avoiding


def load_rules(conn) -> dict[tuple[str, str], str]:
    return {(r["department"], r["channel"]): r["mode"] for r in conn.execute("SELECT * FROM channel_rules")}


def mode_for(rules: dict[tuple[str, str], str], department: str, channel: str) -> str:
    return rules.get((department, channel)) or rules.get((department, "")) or "normal"


def set_rule(conn, department: str, channel: str, mode: str) -> None:
    """channel='' sets the department. A channel set to the same mode as its department drops its
    own rule; a department set to normal drops its rule."""
    if mode not in MODES:
        raise ValueError(mode)
    rules = load_rules(conn)
    inherited = rules.get((department, ""), "normal") if channel else "normal"
    if mode == inherited:
        conn.execute("DELETE FROM channel_rules WHERE department=? AND channel=?", (department, channel))
    else:
        conn.execute("INSERT INTO channel_rules (department, channel, mode, updated_at) VALUES (?,?,?,?) "
                     "ON CONFLICT(department, channel) DO UPDATE SET mode=excluded.mode, updated_at=excluded.updated_at",
                     (department, channel, mode, time.time()))
    conn.commit()


def desired_avoids(conn) -> dict[tuple[str, str], str]:
    """(kind, index) -> label for everything the rules say the scanner should skip, as far as the
    indexes are known. A department rule avoids the department index; a channel rule the channel."""
    rules = load_rules(conn)
    known = [dict(r) for r in conn.execute("SELECT * FROM channels")]
    out: dict[tuple[str, str], str] = {}
    for c in known:
        dept_mode, chan_mode = rules.get((c["department"], "")), rules.get((c["department"], c["channel"]))
        if chan_mode == "avoid" and c["chan_kind"] and c["chan_index"]:
            out[(c["chan_kind"], c["chan_index"])] = f'{c["department"]} › {c["channel"]}'
        elif dept_mode == "avoid" and c["dept_index"]:
            out[("DEPT", c["dept_index"])] = c["department"]
    # A channel explicitly set back to normal/log inside an avoided department can't be heard
    # anyway (the scanner skips the whole department); that's shown in the UI, not fixed here.
    return out


def plan(desired: dict[tuple[str, str], str], applied: set[tuple[str, str]]) -> list[tuple[str, str, int, str]]:
    """AVD commands to send: (kind, index, status, label). Pure, unit tested."""
    on = [(k, i, AVD_ON, desired[(k, i)]) for (k, i) in sorted(desired) if (k, i) not in applied]
    off = [(k, i, AVD_OFF, "") for (k, i) in sorted(applied) if (k, i) not in desired]
    return off + on


def avd_command(kind: str, index: str, status: int) -> str:
    # Verified on a BCD436HP (fw 1.28.14): AVD,<kind>,<index>,0,<status> -> AVD,OK
    return f"AVD,{kind},{index},0,{status}"


def sync(conn, scanner) -> list[str]:
    """Bring the scanner's avoids in line with the rules. Returns log lines."""
    applied = {(r["kind"], r["idx"]) for r in conn.execute("SELECT kind, idx FROM scanner_avoids")}
    out = []
    for kind, idx, status, label in plan(desired_avoids(conn), applied):
        reply = scanner.cmd(avd_command(kind, idx, status))
        ok = reply.endswith(",OK")
        if status == AVD_ON and ok:
            conn.execute("INSERT OR REPLACE INTO scanner_avoids (kind, idx, label, applied_at, reply) VALUES (?,?,?,?,?)",
                         (kind, idx, label, time.time(), reply))
        elif status == AVD_OFF and (ok or reply.endswith(",ERR")):  # ERR: index no longer exists
            conn.execute("DELETE FROM scanner_avoids WHERE kind=? AND idx=?", (kind, idx))
        out.append(f"{avd_command(kind, idx, status)} -> {reply} {label}")
    conn.commit()
    return out


def learn(conn, rx, gsi: dict) -> bool:
    """Store the scanner indexes for the channel GLG says we're receiving, if GSI agrees on the names."""
    dept, sysi = gsi.get("Department"), gsi.get("System")
    chan = gsi.get("TGID") or gsi.get("ConvFrequency")
    if not (dept and chan and sysi) or dept.name != rx.department or chan.name != rx.channel:
        return False  # the scanner moved on between GLG and GSI; try again next time
    kind = "TGID" if chan.kind == "TGID" else "CFREQ"
    now = time.time()
    conn.execute(
        "INSERT INTO channels (department, channel, system_name, system_index, dept_index, chan_kind, chan_index,"
        " freq_tgid, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(department, channel) DO UPDATE SET"
        " system_name=excluded.system_name, system_index=excluded.system_index, dept_index=excluded.dept_index,"
        " chan_kind=excluded.chan_kind, chan_index=excluded.chan_index, freq_tgid=excluded.freq_tgid,"
        " last_seen=excluded.last_seen",
        (rx.department, rx.channel, sysi.name, sysi.index, dept.index, kind, chan.index, rx.freq_tgid, now, now))
    conn.commit()
    return True
