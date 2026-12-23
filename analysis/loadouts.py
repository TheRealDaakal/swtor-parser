"""
analysis/loadouts.py

Which personal defensives does a player actually HAVE?

survival.py used to answer that with "the ones we happened to see them cast
this pull", which can never reveal the case that matters most -- a tool they
owned and never pressed. This module answers it from two kinds of evidence,
both read straight from the logs, and says which one backs each claim:

  seen_cast     this player was seen casting it (this pull, or in any log in
                the corpus) as the same advanced class. Strong: you cannot
                cast what you do not have.
  class_common  never seen from this player, but a large share of players of
                their exact advanced class + discipline in the corpus cast it.
                A likelihood, stated as a percentage, never as a fact.

Nothing is claimed beyond those. The class comes from the log's own
DisciplineChanged broadcast (every group member's, not just the recorder's).

Measured before building (205 files, 2,452 player-class instances, ~16 s to
scan the whole corpus):
- Ownership really is per discipline, not per class: Overcharge Saber is cast
  by 85% of Darkness Assassins and 1% of Hatred ones; Invincible by 77% of
  Immortal Juggernauts and none of the others; Warding Call by 88% of Defense
  Guardians and 7% of Focus.
- Even a defensive every one of a class has is pressed in only 60-90% of
  instances (Deflection: 92% of Darkness, 61% of Deception). So a share is
  read as "common", not "universal" -- and the threshold is deliberately low.
- Six advanced classes (Gunslinger, Operative, Sage, Scoundrel, Sniper,
  Sorcerer; ~24% of instances) cast NONE of the 15 defensives taken from
  BARAS's dcds.toml. Since December 2026 cooldowns.py also has 11 defensives
  for those six, measured on the logs. A class that still casts none of the
  list gets `tracked` False, so callers say that instead of implying it had
  none; too few players to judge gives None.

Casts are also kept with their time of day, so a defensive used in the pull
BEFORE this one -- still on cooldown when this pull starts -- is not reported
as available.
"""
import bisect
import json
import os
import re
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Optional

import storage
from cooldowns import DEFENSIVE_COOLDOWNS
from log_merger import _seconds_of_day
from log_parser import parse_line
from log_watcher import session_logs

# 2: the six-class defensives (old scans only recorded the first 15).
CACHE_VERSION = 2
LABELS = [d.label for d in DEFENSIVE_COOLDOWNS]
COOLDOWN_BY_LABEL = {d.label: d.cooldown_seconds for d in DEFENSIVE_COOLDOWNS}
_PRE = re.compile("|".join(re.escape(l) for l in LABELS))
_LOWER = {l: l.lower() for l in LABELS}

# A class+discipline needs this many observed player-instances before its
# table is believed, and a defensive this share of them before it is called
# "common". Low on purpose: see the module docstring (60-90% even for owners).
CLASS_MIN_INSTANCES = 10
CLASS_MIN_SHARE = 0.30
# A class counts as having tracked defensives only if some discipline's players
# cast one at least this often. One stray record is not a class: a single
# player's two Force Shroud casts logged under "Sorcerer" (a stale class
# broadcast after a respec or alt swap) would otherwise flip every Sorcerer.
TRACKED_MIN_SHARE = 0.05
# A cast older than this cannot still be on cooldown (longest tracked is 180 s).
PRIOR_CAST_HORIZON = max(COOLDOWN_BY_LABEL.values())
_DAY = 86400.0


def _cache_path() -> Path:
    return Path(storage.data_dir()) / "loadouts_index.json"


def _file_key(path: str) -> str:
    st = os.stat(path)
    return f"{int(st.st_size)}:{int(st.st_mtime)}"


def scan_file(path: str) -> dict:
    """One pass over a log file: every player's class changes and tracked
    defensive casts. Text-prefiltered, so it never fully parses the 99% of
    lines that are neither."""
    disc: Dict[str, List[list]] = defaultdict(list)
    casts: Dict[str, List[list]] = defaultdict(list)
    with open(path, encoding="cp1252", errors="replace") as fh:
        for n, line in enumerate(fh, 1):
            if "DisciplineChanged" in line:
                ev = parse_line(line)
                if ev is not None and ev.is_discipline_changed and ev.source and ev.advanced_class:
                    disc[ev.source].append([n, ev.advanced_class, ev.discipline])
                continue
            if "AbilityActivate" in line and _PRE.search(line):
                ev = parse_line(line)
                if ev is None or not ev.is_ability_activate or not ev.source or not ev.source_is_player:
                    continue
                name = (ev.ability or "").lower()
                for label, low in _LOWER.items():
                    if low in name:
                        casts[ev.source].append([n, round(_seconds_of_day(ev.timestamp), 3), label])
                        break
    return {"disc": dict(disc), "casts": dict(casts)}


def _class_at(records: List[list], line: Optional[int]):
    """(advanced_class, discipline) in force at `line`: the latest broadcast at
    or before it, else the first one after it (a broadcast fires on zoning, so
    a class is usually known only a little into the file)."""
    if not records:
        return None
    if line is None:
        return records[-1][1], records[-1][2]
    lines = [r[0] for r in records]
    i = bisect.bisect_right(lines, line) - 1
    r = records[i] if i >= 0 else records[0]
    return r[1], r[2]


class Loadouts:
    """Per-file scans plus the corpus-wide tables built from them."""

    def __init__(self, files: Optional[Dict[str, dict]] = None):
        self.files: Dict[str, dict] = files or {}
        self._agg = None

    # ------------------------------------------------------------- building
    @classmethod
    def build(cls, log_dir: Optional[str] = None, progress=None) -> "Loadouts":
        """Scans every log file, reusing cached scans for unchanged ones."""
        if log_dir is None:
            from analysis import corpus
            log_dir = corpus.default_log_dir()
        cache = {}
        cpath = _cache_path()
        if cpath.exists():
            try:
                raw = json.loads(cpath.read_text(encoding="utf-8"))
                if raw.get("version") == CACHE_VERSION:
                    cache = raw.get("files", {})
            except (json.JSONDecodeError, OSError):
                cache = {}
        files: Dict[str, dict] = {}
        paths = session_logs(log_dir) if log_dir else []
        for n, path in enumerate(paths, 1):
            base = os.path.basename(path)
            if progress:
                progress(n, len(paths), base)
            try:
                key = _file_key(path)
            except OSError:
                continue
            hit = cache.get(base)
            if hit and hit.get("key") == key:
                files[base] = hit
                continue
            try:
                rec = scan_file(path)
            except Exception:           # one bad file must not kill the scan
                continue
            rec["key"] = key
            files[base] = rec
        try:
            cpath.write_text(json.dumps({"version": CACHE_VERSION, "built_at": time.time(),
                                         "files": files}), encoding="utf-8")
        except OSError:
            pass
        return cls(files)

    def ensure_file(self, path: str) -> Optional[dict]:
        """The scan for one file, scanning it now (in memory only) if the corpus
        has not seen it yet -- so a log that was never indexed still gets
        class and cast data."""
        base = os.path.basename(path)
        try:
            key = _file_key(path)
        except OSError:
            return self.files.get(base)
        rec = self.files.get(base)
        if rec is None or rec.get("key") != key:
            rec = scan_file(path)
            rec["key"] = key
            self.files[base] = rec
            self._agg = None
        return rec

    # ---------------------------------------------------------- aggregation
    def _aggregate(self):
        if self._agg is not None:
            return self._agg
        instances: Dict[tuple, Counter] = {}
        history: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))
        for base, rec in self.files.items():
            for player, drecs in rec.get("disc", {}).items():
                for r in drecs:
                    instances.setdefault((base, player, (r[1], r[2])), Counter())
            for player, crecs in rec.get("casts", {}).items():
                drecs = rec.get("disc", {}).get(player, [])
                for line, _tod, label in crecs:
                    cls = _class_at(drecs, line)
                    instances.setdefault((base, player, cls or (None, None)), Counter())[label] += 1
                    if cls:
                        history[player][cls[0]][label] += 1
        by_class: Dict[tuple, List[Counter]] = defaultdict(list)
        for (_b, _p, cls), c in instances.items():
            by_class[cls].append(c)
        table = {}
        for cls, cs in by_class.items():
            if cls[0] is None:
                continue
            share = Counter()
            for c in cs:
                for label in c:
                    share[label] += 1
            table[cls] = {"instances": len(cs),
                          "share": {l: v / len(cs) for l, v in share.items()}}
        self._agg = {"table": table, "history": history}
        return self._agg

    # -------------------------------------------------------------- queries
    def class_table(self) -> dict:
        return self._aggregate()["table"]

    def tracked(self, advanced_class: Optional[str]) -> Optional[bool]:
        """Does this advanced class have ANY tracked defensive? None if the
        class has too few observed players to say."""
        if not advanced_class:
            return None
        rows = [v for (ac, _d), v in self.class_table().items() if ac == advanced_class]
        n = sum(r["instances"] for r in rows)
        if n < CLASS_MIN_INSTANCES:
            return None
        return any(s >= TRACKED_MIN_SHARE for r in rows for s in r["share"].values())

    def owned(self, player: str, advanced_class: Optional[str], discipline: Optional[str]) -> Dict[str, dict]:
        """label -> {"basis", "evidence"} for every tracked defensive this
        player is shown to own. See the module docstring for the two bases."""
        out: Dict[str, dict] = {}
        agg = self._aggregate()
        if advanced_class:
            for label, n in agg["history"].get(player, {}).get(advanced_class, {}).items():
                out[label] = {"basis": "seen_cast",
                              "evidence": f"cast {n}x as {advanced_class} in your log folder"}
            row = agg["table"].get((advanced_class, discipline))
            if row and row["instances"] >= CLASS_MIN_INSTANCES:
                for label, share in sorted(row["share"].items(), key=lambda kv: -kv[1]):
                    if share >= CLASS_MIN_SHARE and label not in out:
                        out[label] = {"basis": "class_common",
                                      "evidence": f"cast by {share:.0%} of {row['instances']} "
                                                  f"{advanced_class}/{discipline} players in your log folder"}
        return out

    def prior_casts(self, path: str, player: str, start_line: Optional[int],
                    start_tod: Optional[float]) -> Dict[str, List[float]]:
        """Tracked defensives this player cast in the PREVIOUS pull(s), as
        seconds relative to this pull's start (negative), for any still within
        a cooldown's reach -- so a re-pull a minute after a wipe knows the
        Deflection was spent."""
        rec = self.ensure_file(path)
        if not rec or start_line is None or start_tod is None:
            return {}
        out: Dict[str, List[float]] = defaultdict(list)
        for line, tod, label in rec.get("casts", {}).get(player, []):
            if line >= start_line:
                continue
            delta = (start_tod - tod) % _DAY
            if 0 < delta <= PRIOR_CAST_HORIZON:
                out[label].append(-round(delta, 3))
        return {k: sorted(v) for k, v in out.items()}

    def profile(self, path: str, player: str, start_line: Optional[int],
                start_tod: Optional[float]) -> dict:
        """Everything survival needs to know about one player's toolkit."""
        rec = self.ensure_file(path)
        cls = _class_at((rec or {}).get("disc", {}).get(player, []), start_line)
        ac, disc = cls if cls else (None, None)
        return {
            "advanced_class": ac, "discipline": disc,
            "tracked": self.tracked(ac),
            "owned": self.owned(player, ac, disc),
            "prior_casts": self.prior_casts(path, player, start_line, start_tod),
        }


_memo: Optional[Loadouts] = None
_memo_lock = threading.Lock()


def get(rebuild: bool = False, progress=None) -> Loadouts:
    """The process-wide Loadouts, built (or loaded from cache) on first use.
    Locked: the web server calls this from several request threads at once, and
    two simultaneous first calls would each scan the whole corpus."""
    global _memo
    with _memo_lock:
        if _memo is None or rebuild:
            _memo = Loadouts.build(progress=progress)
        return _memo
