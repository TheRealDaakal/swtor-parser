"""
The live reader must never hand out old lines as if they were happening now.

Anonymizing the log you were playing on saved "<log>_anonymized.txt" into
CombatLogs. That made it the newest file, so watch_folder switched to it and
read the whole session from byte 0; the next real line switched it back and
the original was read from byte 0 as well. Every pull of the night was added
to History again, twice, with every boss alert firing.
"""
import os
import time

import log_watcher
from anonymize import anonymize_file, anonymized_path
from test_log_watcher import _next, _start_puller


def _append(path, text):
    with open(path, "a", encoding="cp1252", newline="") as f:
        f.write(text)


def _make_newest(path):
    later = time.time() + 5
    os.utime(path, (later, later))


def _watch(tmp_path):
    q = _start_puller(log_watcher.watch_folder(str(tmp_path), poll_interval=0.02))
    time.sleep(0.3)
    return q


def test_anonymizing_the_live_log_replays_nothing(tmp_path):
    live = tmp_path / "combat_2026-01-01_20_00_00_000000.txt"
    _append(live, "old 1\nold 2\nold 3\n")
    q = _watch(tmp_path)

    copy = anonymized_path(live)
    anonymize_file(str(live), str(copy))
    _make_newest(copy)
    time.sleep(0.3)
    _append(live, "new line\n")

    assert _next(q) == (str(live), 4, "new line\n")
    time.sleep(0.3)
    assert q.empty()


def test_an_anonymized_copy_is_never_the_latest_log(tmp_path):
    live = tmp_path / "combat_2026-01-01_20_00_00_000000.txt"
    _append(live, "a\n")
    copy = anonymized_path(live)
    _append(copy, "a\n")
    _make_newest(copy)
    assert log_watcher.find_latest_log(str(tmp_path)) == str(live)


def test_coming_back_to_a_log_resumes_instead_of_replaying(tmp_path):
    """Any other file can briefly become the newest, not just our own copies."""
    live = tmp_path / "combat_2026-01-01_20_00_00_000000.txt"
    other = tmp_path / "combat_2025-06-01_20_00_00_000000.txt"
    # CRLF is what SWTOR writes; a resume offset has to be right for it.
    _append(other, "ancient 1\r\nancient 2\r\n")
    _append(live, "old 1\r\nold 2\r\n")
    _make_newest(live)
    q = _watch(tmp_path)
    _append(live, "pull 1\r\n")
    _make_newest(live)
    assert _next(q) == (str(live), 3, "pull 1\n")

    future = time.time() + 60
    os.utime(other, (future, future))
    time.sleep(0.3)
    assert q.empty(), "a log from before the app started must not be played back"

    _append(live, "pull 2\r\n")
    os.utime(live, (future + 60, future + 60))
    assert _next(q) == (str(live), 4, "pull 2\n")
    time.sleep(0.3)
    assert q.empty()


def test_a_half_written_line_survives_switching_away_and_back(tmp_path):
    live = tmp_path / "combat_2026-01-01_20_00_00_000000.txt"
    _append(live, "old\n")
    q = _watch(tmp_path)
    _append(live, "first ha")
    time.sleep(0.2)
    other = tmp_path / "combat_2026-01-01_21_00_00_000000.txt"
    _append(other, "other\n")
    _make_newest(other)
    assert _next(q) == (str(other), 1, "other\n")

    _append(live, "lf\n")
    future = time.time() + 60
    os.utime(live, (future, future))
    assert _next(q) == (str(live), 2, "first half\n")
