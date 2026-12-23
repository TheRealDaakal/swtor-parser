"""
analysis/corpus.py

Indexes the ENTIRE CombatLogs folder into one queryable dataset -- the thing
a per-session parser structurally can't offer. BARAS's Data Explorer shows
you the session you just ran; this shows you every session you've ever run.

Design notes:

- Encounter boundaries come from the log's OWN timestamps, not wall clock.
  StatsTracker's live path is correct for tailing (real gaps between lines
  arrive in real time) but replaying a finished file takes milliseconds, so
  wall-clock rollover would lump an entire raid night into one "encounter".

- The index stores SUMMARIES plus a pointer back to (file, line range). It
  deliberately does NOT store every event: the corpus here is 1.4GB, and
  re-parsing one encounter on demand is fast. Death forensics uses that
  pointer to re-read just the window it needs (see forensics.py).

- Results are cached under the app data dir, keyed by each file's
  (size, mtime). Re-running only re-parses files that actually changed, so
  the first scan costs minutes and every later one costs ~nothing. This is
  what makes a responsive UI over 200+ files possible.
"""

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import storage
from anonymize import is_anonymized_copy
from boss_definitions import load_definitions
from boss_intelligence import BossEncounterState
from log_merger import LogClock
from log_parser import parse_line
from log_watcher import session_logs
from stats import Encounter, MIN_ENCOUNTER_SECONDS, NEW_PULL_MIN_GAP_SECONDS

# Bump to invalidate every cached entry after a parser change, or after a boss
# definition change that alters how pulls are named or labelled (the cache is
# keyed on file size+mtime only, so an unchanged log would keep its old
# outcomes for ever). 12: Kephess, Valk & Jos, Foundry Guardian, Voss Mystics
# and Engine Antechamber kills were being labelled resets and wipes.
# 13: a pull that picks up a boss at the health the last one left it on is
# joined to it (see CONTINUE_MAX_HP). 14: a boss at 0 health (its body) no
# longer recognises a pull, which made phantom resets after kills.
CACHE_VERSION = 14
MIN_FILE_BYTES = 50_000         # skip near-empty logs (login blips)

# NEW_PULL_MIN_GAP_SECONDS / MIN_ENCOUNTER_SECONDS now live in stats.py --
# the live tracker (StatsTracker.feed) needs the exact same EnterCombat-
# based pull-splitting this replay path uses, not a second copy that can
# drift out of sync (it already had: offline used this signal, live never
# did, and the same log split into 93 pulls offline vs 75 live).

_DATE_RE = re.compile(r"combat_(\d{4})-(\d{2})-(\d{2})_(\d{2})_(\d{2})_(\d{2})")

BUNDLED_BOSS_DIR = Path(__file__).resolve().parent.parent / "boss_definitions_bundled"


def default_log_dir() -> Optional[str]:
    import log_watcher
    return log_watcher.find_log_dir()


def _cache_path() -> Path:
    return Path(storage.data_dir()) / "corpus_index.json"


def _file_key(path: str) -> str:
    st = os.stat(path)
    return f"{int(st.st_size)}:{int(st.st_mtime)}"


def session_datetime(basename: str):
    """(date, time) parsed out of SWTOR's own log filename, or (None, None)."""
    m = _DATE_RE.search(basename)
    if not m:
        return None, None
    y, mo, d, h, mi, s = m.groups()
    return f"{y}-{mo}-{d}", f"{h}:{mi}:{s}"


def replay_pulls(path: str, definitions) -> List[dict]:
    """Replays one log file and splits it into real per-pull Encounter
    objects (see NEW_PULL_MIN_GAP_SECONDS/MIN_ENCOUNTER_SECONDS above for
    why this, and not StatsTracker's live wall-clock rollover, is what
    replay needs). Returns one dict per pull:
        {"encounter": Encounter, "boss_name": str|None, "boss_id": str|None,
         "phases": [str, ...], "first_ts": str|None}
    Used both by scan_file() (which reduces these to corpus summary rows)
    and by anything that wants the full Encounter back -- e.g. importing
    an old session log into history exactly as if it had been captured
    live."""
    # Real calendar anchor for every pull in this file, parsed from SWTOR's
    # own log filename (e.g. "combat_2026-08-03_20_15_30_....txt") -- None
    # if the filename doesn't match (an old/renamed file), in which case
    # pulls from it just get no real_start_time (see Encounter.apply).
    # LogClock's `now` below is seconds-since-midnight-of-this-file's-date
    # (extended across rollovers), so midnight_epoch + now reconstructs an
    # absolute local Unix epoch for every event, not just the first.
    date_str, _time_str = session_datetime(os.path.basename(path))
    midnight_epoch = (
        time.mktime(datetime.strptime(date_str, "%Y-%m-%d").timetuple())
        if date_str else None
    )

    def events():
        # Monotonic across midnight and mid-session clock adjustments -- raw
        # seconds-of-day goes backwards at both, which silently deletes any
        # pull spanning the jump. See LogClock.
        clock = LogClock()
        with open(path, "r", encoding="cp1252", errors="replace") as f:
            for i, line in enumerate(f, 1):
                event = parse_line(line, line_number=i)
                if event is not None:
                    yield clock(event.timestamp or ""), event

    return replay_events(events(), definitions, path, midnight_epoch)


# A pull that picks up a boss at the health the previous pull left it on is
# the same fight, not a new one. Combat can drop mid-fight (most of the raid
# dead, the rest briefly out of combat), and splitting there turned one
# Vunsilla Akossa kill into a "wipe" plus a 4-minute "kill", and a reset plus
# a wipe into two failures. A real wipe or reset puts the boss back to full,
# so a boss still below full at exactly the same health, on the same spawn,
# is the fight carrying on.
CONTINUE_MAX_HP = 0.99           # a boss at full proves nothing; one at 0 is a corpse
                                 # being looted (seen on Thrasher), not a fight
CONTINUE_HP_TOLERANCE = 0.005    # same health, allowing for rounding
_SPAWN_RE = re.compile(r"\{(\d+)\}:(\d+)\|")


def _spawn_id(raw: str, npc_id: Optional[str]) -> Optional[str]:
    """The per-spawn instance id of the NPC with this type id on this line
    ('Name {type id}:instance id|...'), so a respawned boss is not mistaken
    for the one the last pull left half dead."""
    for m in _SPAWN_RE.finditer(raw or ""):
        if m.group(1) == str(npc_id):
            return m.group(2)
    return None


class _Pull:
    """Everything replay_events() tracks for one pull."""
    def __init__(self, path: Optional[str]):
        self.encounter = Encounter()
        self.encounter.log_path = path
        self.boss_name = None
        self.boss_id = None
        self.still_alive = None   # kill_names not yet seen dying; None until recognized
        self.phases: List[str] = []
        self.first_ts = None
        self.boss_hp: Dict[tuple, float] = {}   # (name, spawn id) -> last health fraction
        self.events: List[tuple] = []            # kept only while it may continue a pull

    def may_continue(self) -> bool:
        """Whether the next pull could be this fight carrying on."""
        killed = self.still_alive is not None and not self.still_alive
        return (self.boss_id is not None and not killed
                and any(0 < hp < CONTINUE_MAX_HP for hp in self.boss_hp.values()))


def replay_events(events, definitions, path: Optional[str] = None,
                  midnight_epoch: Optional[float] = None) -> List[dict]:
    """replay_pulls() for any time-ordered (seconds, event) stream, which is
    what a merge of several logs is. midnight_epoch is added to the seconds to
    get calendar time; None means there isn't any."""
    boss_state = BossEncounterState(definitions)
    out: List[dict] = []

    def counts(p: _Pull) -> bool:
        current = p.encounter
        # Same gate the live tracker applies -- see Encounter.is_real_fight().
        return bool(current.players) and current.duration() >= MIN_ENCOUNTER_SECONDS \
            and current.is_real_fight()

    def flush(p: _Pull):
        current = p.encounter
        if not counts(p):
            return
        # "unknown" (not "wipe") when no boss was recognized: trash and
        # leveling content isn't a wipe just because nothing named died.
        #
        # A failed pull splits further into "wipe" (the raid was defeated)
        # and "reset" (the group disengaged and re-pulled) -- see
        # Encounter.raid_was_defeated(). Without that split the wipe
        # population is half no-death resets, which is what made "wipes
        # have fewer deaths than kills" look like a bug in the data.
        if p.boss_id is None:
            outcome = "unknown"
        elif p.still_alive is not None and not p.still_alive:
            outcome = "kill"
        elif current.raid_was_defeated():
            outcome = "wipe"
        else:
            outcome = "reset"
        out.append({
            "encounter": current,
            "boss_name": p.boss_name,
            "boss_id": p.boss_id,
            "outcome": outcome,
            "phases": p.phases[:],
            "first_ts": p.first_ts,
        })

    def apply(p: _Pull, now, event, real_time):
        if p.first_ts is None:
            p.first_ts = event.timestamp
        p.encounter.apply(event, at_time=now, real_time=real_time)

    def count_death(p: _Pull, event):
        if (p.still_alive and event.is_death and event.target
                and boss_state.active_boss.counts_toward_kill(event.target, event.target_npc_id)):
            p.still_alive.discard(event.target)

    def boss_reading(p: _Pull, event):
        """(name, spawn id), health fraction -- or None -- when this event
        shows the health of one of the bosses this pull must kill."""
        if (boss_state.active_boss is None or not event.target or not event.hp_max
                or event.hp_current is None
                or event.target not in boss_state.active_boss.kill_names()):
            return None
        spawn = _spawn_id(event.raw, event.target_npc_id)
        if spawn is None:
            return None
        return (event.target, spawn), event.hp_current / event.hp_max

    current = _Pull(path)
    # The previous pull, kept back while this one may be it carrying on: until
    # this pull first shows that boss's health, or ends without showing it.
    held: Optional[_Pull] = None

    def release():
        nonlocal held
        if held is not None:
            flush(held)
            held = None
        current.events = []

    last_enter_combat = None
    for now, event in events:
        # A fresh EnterCombat means a new pull (see NEW_PULL_MIN_GAP_SECONDS).
        new_pull = False
        if event.is_combat_start:
            if (last_enter_combat is not None
                    and (now - last_enter_combat) >= NEW_PULL_MIN_GAP_SECONDS
                    and current.encounter.players):
                new_pull = True
            last_enter_combat = now

        if new_pull or (current.encounter.players and current.encounter.past_trailing_window(now)):
            if held is not None and current.boss_id is None and not counts(current):
                # A scrap between the halves (healing up, a few stray hits)
                # that would be dropped anyway: keep waiting, and keep its
                # events for the fight if it does carry on.
                carried = current.events
                current = _Pull(path)
                current.events = carried
                boss_state.reset()
                real_time = midnight_epoch + now if midnight_epoch is not None else None
                apply(current, now, event, real_time)
                current.events.append((now, event, real_time))
                boss_state.feed(event)
                continue
            release()
            if current.may_continue():
                held = current
            else:
                flush(current)
            current = _Pull(path)
            boss_state.reset()

        real_time = midnight_epoch + now if midnight_epoch is not None else None
        apply(current, now, event, real_time)
        if held is not None:
            current.events.append((now, event, real_time))
        change = boss_state.feed(event)
        if boss_state.active_boss is not None and current.boss_name is None:
            current.boss_name = boss_state.active_boss.name
            current.boss_id = boss_state.active_boss.id
            # Names still owed a death before this pull counts as a kill.
            # Recorded here rather than re-derived later because this
            # replay already walks every event -- see
            # BossDefinition.kill_names() for why it isn't boss_names.
            current.still_alive = set(boss_state.active_boss.kill_names())
        count_death(current, event)
        if change is not None and change.phase_name not in current.phases:
            current.phases.append(change.phase_name)

        reading = boss_reading(current, event)
        if reading is None:
            continue
        key, hp = reading
        if held is not None and key in held.boss_hp:
            before = held.boss_hp[key]
            if 0 < before < CONTINUE_MAX_HP and abs(hp - before) <= CONTINUE_HP_TOLERANCE:
                # The same fight: replay this pull's events onto the held one.
                p, held = held, None
                # Its combat did not end after all; any ExitCombat in this
                # half sets it again.
                p.encounter.exit_combat_time = None
                for t, ev, rt in current.events:
                    apply(p, t, ev, rt)
                    count_death(p, ev)
                p.events = []
                if current.still_alive is not None and p.still_alive is not None:
                    p.still_alive &= current.still_alive
                p.phases += [ph for ph in current.phases if ph not in p.phases]
                p.boss_hp.update(current.boss_hp)
                current = p
            else:
                release()
        current.boss_hp[key] = hp
    release()
    flush(current)
    return out


def scan_file(path: str, definitions) -> List[dict]:
    """Replays one log file and returns a summary per encounter."""
    out: List[dict] = []
    for pull in replay_pulls(path, definitions):
        current = pull["encounter"]
        players, npcs = [], []
        for p in current.players.values():
            dmg_rows, heal_rows = p.ability_breakdown()
            row = {
                "name": p.name,
                "damage": round(p.damage_done),
                "healing": round(p.healing_done),
                "taken": round(p.damage_taken),
                "absorbed": round(p.damage_absorbed),
                "mitigated_pct": round(p.mitigation_pct(), 1),
                "deaths": p.deaths,
                "top_damage": [[a, round(v)] for a, v in dmg_rows[:8]],
                "top_healing": [[a, round(v)] for a, v in heal_rows[:8]],
            }
            (players if p.is_player else npcs).append(row)
        players.sort(key=lambda r: -r["damage"])
        npcs.sort(key=lambda r: -r["damage"])
        out.append({
            "boss": pull["boss_name"],
            "boss_id": pull["boss_id"],
            "outcome": pull["outcome"],
            "phases": pull["phases"],
            "duration": round(current.duration(), 1),
            "start_ts": pull["first_ts"],
            "start_line": current.start_line,
            "end_line": current.end_line,
            "players": players,
            # NPC rows are kept but summarised only -- useful for "how much
            # add damage went out" without bloating the index.
            "npc_count": len(npcs),
            "npc_damage": round(sum(n["damage"] for n in npcs)),
            # Deaths that matter for raid analysis are PLAYER deaths. NPC
            # deaths (add spawns dying) are counted separately, never mixed in.
            "deaths": sum(p["deaths"] for p in players),
            "npc_deaths": sum(n["deaths"] for n in npcs),
        })
    return out


def build_index(log_dir: Optional[str] = None, progress=None, force: bool = False) -> dict:
    """Scans every log file, reusing cached results for unchanged files.
    `progress` is an optional callable(done, total, filename)."""
    log_dir = log_dir or default_log_dir()
    if not log_dir:
        return {"version": CACHE_VERSION, "log_dir": None, "sessions": []}

    cache = {}
    cpath = _cache_path()
    if cpath.exists() and not force:
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if raw.get("version") == CACHE_VERSION:
                cache = {s["file"]: s for s in raw.get("sessions", [])}
        except (json.JSONDecodeError, OSError):
            cache = {}

    definitions = load_definitions(BUNDLED_BOSS_DIR)
    files = session_logs(log_dir)
    sessions = []
    for n, path in enumerate(files, 1):
        base = os.path.basename(path)
        if progress:
            progress(n, len(files), base)
        try:
            if os.path.getsize(path) < MIN_FILE_BYTES:
                continue
            key = _file_key(path)
        except OSError:
            continue
        cached = cache.get(base)
        if cached and cached.get("key") == key:
            sessions.append(cached)
            continue
        try:
            encounters = scan_file(path, definitions)
        except Exception as exc:  # one bad file must not kill the whole scan
            sessions.append({"file": base, "key": key, "error": str(exc),
                             "date": session_datetime(base)[0], "encounters": []})
            continue
        date, tod = session_datetime(base)
        sessions.append({
            "file": base, "key": key, "date": date, "time": tod,
            "path": path, "encounters": encounters,
        })

    index = {"version": CACHE_VERSION, "log_dir": log_dir,
             "built_at": time.time(), "sessions": sessions}
    try:
        cpath.write_text(json.dumps(index), encoding="utf-8")
    except OSError:
        pass
    return index


def load_index() -> Optional[dict]:
    """Returns the cached index without scanning, or None if never built."""
    cpath = _cache_path()
    if not cpath.exists():
        return None
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if raw.get("version") != CACHE_VERSION:
        return None
    # An index built before copies were skipped may still list some.
    raw["sessions"] = [s for s in raw.get("sessions", []) if not is_anonymized_copy(s["file"])]
    return raw


# ---------------------------------------------------------------- queries

def all_encounters(index: dict):
    """Flattens to (session, encounter) pairs, oldest first."""
    for s in sorted(index.get("sessions", []), key=lambda s: (s.get("date") or "", s.get("time") or "")):
        for e in s.get("encounters", []):
            yield s, e


def boss_encounters(index: dict, boss_id: Optional[str] = None):
    for s, e in all_encounters(index):
        if e.get("boss") and (boss_id is None or e.get("boss_id") == boss_id):
            yield s, e


def boss_summary(index: dict) -> List[dict]:
    """One row per boss: attempts, kills, time spent, and clear times.

    `fastest_kill` / `slowest_kill` deliberately only consider pulls that
    actually ended in a kill -- the fastest PULL on a progression boss is a
    30-second faceplant, which is the opposite of an achievement. `median`
    and `longest` still span every attempt, since "how long do we spend on
    this boss" is a question about all of them.
    """
    by_boss: Dict[str, dict] = {}
    for s, e in boss_encounters(index):
        row = by_boss.setdefault(e["boss_id"], {
            "boss_id": e["boss_id"], "boss": e["boss"], "pulls": 0,
            "kills": 0, "wipes": 0, "resets": 0,
            "total_seconds": 0.0, "deaths": 0, "durations": [],
            "kill_durations": [],
            "first_seen": s.get("date"), "last_seen": s.get("date"),
        })
        row["pulls"] += 1
        row["total_seconds"] += e["duration"]
        row["deaths"] += e.get("deaths", 0)
        row["durations"].append(e["duration"])
        outcome = e.get("outcome")
        if outcome == "kill":
            row["kills"] += 1
            row["kill_durations"].append(e["duration"])
        elif outcome == "wipe":
            row["wipes"] += 1
        elif outcome == "reset":
            row["resets"] += 1
        if s.get("date"):
            row["last_seen"] = s["date"]
    out = []
    for row in by_boss.values():
        d = sorted(row.pop("durations"))
        k = sorted(row.pop("kill_durations"))
        row["longest"] = d[-1] if d else 0
        row["median"] = d[len(d) // 2] if d else 0
        row["fastest_kill"] = k[0] if k else None
        row["slowest_kill"] = k[-1] if k else None
        row["kill_pct"] = round(100.0 * row["kills"] / row["pulls"], 1) if row["pulls"] else 0.0
        row["total_seconds"] = round(row["total_seconds"])
        out.append(row)
    out.sort(key=lambda r: -r["pulls"])
    return out


def player_trend(index: dict, player: str, boss_id: Optional[str] = None,
                 metric: str = "dps") -> List[dict]:
    """Per-encounter time series for one player -- the longitudinal view.
    metric: dps | hps | dtps | deaths
    """
    series = []
    for s, e in boss_encounters(index, boss_id):
        for p in e["players"]:
            if p["name"] != player:
                continue
            dur = max(e["duration"], 0.001)
            value = {
                "dps": p["damage"] / dur,
                "hps": p["healing"] / dur,
                "dtps": p["taken"] / dur,
                "deaths": float(p["deaths"]),
            }.get(metric, 0.0)
            series.append({
                "date": s.get("date"), "time": s.get("time"), "file": s.get("file"),
                "boss": e["boss"], "boss_id": e["boss_id"],
                "duration": e["duration"], "value": round(value, 1),
                "deaths": p["deaths"],
            })
    return series


def players_seen(index: dict) -> List[dict]:
    """Every real player character in the corpus (NPCs already excluded by
    the indexer), with how often they appear and their damage/healing split
    so the UI can tell healers from dps."""
    agg: Dict[str, dict] = {}
    for _s, e in all_encounters(index):
        for p in e["players"]:
            row = agg.setdefault(p["name"], {"name": p["name"], "encounters": 0,
                                             "damage": 0, "healing": 0, "deaths": 0})
            row["encounters"] += 1
            row["damage"] += p["damage"]
            row["healing"] += p["healing"]
            row["deaths"] += p["deaths"]
    rows = list(agg.values())
    for r in rows:
        r["role"] = "healer" if r["healing"] > r["damage"] else "dps"
    rows.sort(key=lambda r: -r["encounters"])
    return rows
