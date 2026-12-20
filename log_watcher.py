"""
log_watcher.py

Locates the SWTOR CombatLogs folder and tails the most recently modified
log file, yielding new lines as they're written -- like the real BARAS.

Also tracks each line's absolute 1-based line number within its file (not
just "lines seen since we started watching"), since Parsely uploads need
real line ranges to extract just one encounter from a file (see
parsely_upload.py). To get real absolute numbers even though we start
tailing from the end of the file, we do a fast newline count over the
already-written portion when a file is first opened.
"""

import os
import time
import glob
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from anonymize import is_anonymized_copy

DEFAULT_LOG_DIRS = [
    # Windows default install path
    os.path.expanduser(r"~\Documents\Star Wars - The Old Republic\CombatLogs"),
    os.path.expanduser(r"~\Documents\Star Wars The Old Republic\CombatLogs"),
]


def find_log_dir() -> Optional[str]:
    for d in DEFAULT_LOG_DIRS:
        if os.path.isdir(d):
            return d
    return None


def session_logs(log_dir: str) -> List[str]:
    """Every log in the folder that is a session of its own. An anonymized copy
    isn't: it is brand new on disk but holds an old session, so it must not be
    read as live, nor counted as more pulls by more players."""
    return sorted(p for p in glob.glob(os.path.join(log_dir, "*.txt")) if not is_anonymized_copy(p))


def find_latest_log(log_dir: str) -> Optional[str]:
    candidates = session_logs(log_dir)
    if not candidates:
        return None
    return max(candidates, key=_modified)


def _modified(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:  # archived or deleted since it was listed
        return -1.0


def _existing_sizes(log_dir: str) -> Dict[str, int]:
    sizes = {}
    for path in glob.glob(os.path.join(log_dir, "*.txt")):
        try:
            sizes[path] = os.path.getsize(path)
        except OSError:
            pass
    return sizes


def _count_lines(path: str, size: int) -> int:
    """Complete lines within the first `size` bytes."""
    count = 0
    with open(path, "rb") as f:
        while size > 0:
            chunk = f.read(min(size, 1024 * 1024))
            if not chunk:
                break
            count += chunk.count(b"\n")
            size -= len(chunk)
    return count


def _offset_after_lines(path: str, lines: int) -> Optional[int]:
    """Byte offset just past the first `lines` lines, or None if the file has
    fewer than that -- i.e. it isn't the file those lines were read from."""
    if lines == 0:
        return 0
    offset = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            here = chunk.count(b"\n")
            if here < lines:
                lines -= here
                offset += len(chunk)
                continue
            at = -1
            for _ in range(lines):
                at = chunk.index(b"\n", at + 1)
            return offset + at + 1
    return None


def find_last_area_entered_line(path: str) -> Optional[int]:
    """Scans a file's already-written content for the last AreaEntered
    line, so a pull that starts right as the app launches (before we've
    live-observed our own AreaEntered event) still has zone context for
    Parsely uploads. Simple substring check -- good enough since we only
    need the line number, not a full parse."""
    last_match: Optional[int] = None
    line_number = 0
    with open(path, "r", encoding="cp1252", errors="replace") as f:
        for line in f:
            line_number += 1
            if "AreaEntered" in line:
                last_match = line_number
    return last_match


def find_local_player_name(path: str) -> Optional[str]:
    """Scans a file's already-written content for the last AreaEntered line
    and returns its source name. Verified against a real 34k-line raid log:
    AreaEntered appears only for the local player (7 hits, all the same
    name), unlike DisciplineChanged, which turned out to also be broadcast
    for any group member's loadout swap -- a teammate who respecced mid-log
    showed up under that event just as often. AreaEntered is a far more
    reliable local-player signal than "first player entity seen"
    (BossEncounterState._note_local_player), which can lock onto a teammate
    if the app is (re)started out-of-combat right as their action happens
    to be the first one tailed."""
    from log_parser import parse_line

    last_match: Optional[str] = None
    line_number = 0
    with open(path, "r", encoding="cp1252", errors="replace") as f:
        for line in f:
            line_number += 1
            if "AreaEntered" not in line:
                continue
            event = parse_line(line, line_number=line_number)
            if event is not None and event.source:
                last_match = event.source
    return last_match


# Failed reads in a row (5 s at the default poll) before it's worth mentioning.
FAILURES_BEFORE_REPORT = 20


def watch_folder(log_dir: str, poll_interval: float = 0.25,
                 on_error: Optional[Callable[[OSError], None]] = None) -> Iterator[Tuple[str, int, str]]:
    """Continuously watches log_dir, always tailing whichever file is
    currently the newest (SWTOR starts a new log file each session --
    including after a game crash + relog, which is exactly when picking
    this up matters most). Yields (file_path, absolute_line_number, line).

    The newer-file check happens on every idle poll tick, not just after a
    new line arrives on the current file. That distinction matters: a
    crash doesn't truncate or shrink the old file, it just stops writing
    to it forever, so a version of this that only re-checked "did the
    current file rotate" from inside the read loop would block on that
    dead file indefinitely and never notice a new one had appeared --
    which is exactly the bug this replaced (reported live: "when I crash
    it stops the parser... need it to activate after a relog and crash").

    No line is ever handed out twice, and nothing written before the app
    started is handed out at all: each file is resumed just past the last
    line already read from it, and whatever was in the folder at startup
    counts as read. That covers the normal "don't replay history"
    startup, and also coming BACK to a file -- if anything else in the
    folder briefly becomes the newest (an old log re-saved in an editor,
    say), returning to the live log used to replay the whole night as if
    it were happening now, duplicating every pull and firing every alert.

    A file that appears after startup, or one truncated and replaced in
    place, is read from byte 0, because none of its content has been
    seen yet. Seeking to the end there would silently
    drop whatever was already written in the (usually brief, but
    sometimes not -- see the crash+relog case) gap between the file
    appearing and this loop noticing it, which for a fresh post-relog
    session can include the AreaEntered line main.py relies on to
    identify the local player.

    A file that can't be opened or read right now (locked, moved, deleted) is
    retried until it can, from the same line. on_error is told once if that
    goes on for more than a moment."""
    startup_sizes = _existing_sizes(log_dir)
    lines_read: Dict[str, int] = {}
    current_path = find_latest_log(log_dir)
    while current_path is None:
        time.sleep(1.0)
        current_path = find_latest_log(log_dir)

    failures = 0
    while True:
        line_number = None
        try:
            line_number = lines_read.get(current_path)
            if line_number is None:
                line_number = _count_lines(current_path, startup_sizes.get(current_path, 0))
            offset = _offset_after_lines(current_path, line_number)
            if offset is None:  # shorter than what was read: replaced since
                line_number = offset = 0
            # SWTOR writes combat logs as Windows-1252, not UTF-8 -- reading
            # them as UTF-8 doesn't just render accented player names wrong,
            # it silently drops the offending bytes entirely (e.g.
            # "Daust\xe9n" -> "Daustn"), which also breaks exact-name matching
            # for boss/timer rules whose target name has an accent.
            with open(current_path, "r", encoding="cp1252", errors="replace") as f:
                f.seek(offset)
                failures = 0
                # Holds a line the game hasn't finished writing yet. readline()
                # on a file being appended to returns whatever bytes exist,
                # newline or not, so a line caught mid-write comes back as a
                # fragment and the REST of it arrives on a later poll. Counting
                # each fragment as its own line inflates line_number, and the
                # error is permanent for the rest of the session: every
                # subsequent pull's recorded (start_line, end_line) is shifted
                # further past where it really is.
                #
                # Measured on a real history: the last pulls of each session
                # referenced lines beyond the end of the file they name -- 1,082
                # lines over on one night, 892 on another, 407 on a third,
                # always growing through the session and always fine at its
                # start. That silently breaks Deep Dive for exactly the pulls
                # people care most about, the kills at the end of a raid night,
                # because re-reading that range finds nothing there.
                partial = ""
                while True:
                    line = f.readline()
                    if line:
                        partial += line
                        if not partial.endswith("\n"):
                            # Still mid-write. Don't number it, don't emit it --
                            # wait for the rest rather than parse half a line.
                            continue
                        line_number += 1
                        yield current_path, line_number, partial
                        partial = ""
                        continue
                    latest = find_latest_log(log_dir)
                    if latest and latest != current_path:
                        lines_read[current_path] = line_number
                        current_path = latest
                        break
                    try:
                        if os.path.getsize(current_path) < f.tell():
                            lines_read[current_path] = 0  # truncated/replaced in place
                            break
                    except OSError:
                        lines_read[current_path] = line_number
                        break  # file disappeared entirely -- current_path unchanged
                    time.sleep(poll_interval)
        except OSError as exc:
            if line_number is not None:
                lines_read[current_path] = line_number
            failures += 1
            if failures == FAILURES_BEFORE_REPORT and on_error is not None:
                on_error(exc)
            time.sleep(poll_interval)
            current_path = find_latest_log(log_dir) or current_path
        # Falls through to the outer while True, which reopens current_path
        # (either the newly-discovered file, or the same path: from scratch
        # after truncation, from where it left off after a disappearance).
