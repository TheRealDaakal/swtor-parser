"""Runtime state helpers shared by the desktop application entry point.

Keeping these small state holders outside ``main.py`` keeps startup wiring and
background processing separate from mutable application state while preserving
the existing public behavior.
"""

import os
import queue
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import storage
import log_archive
import update_check
from version import __version__


class StatusHolder:
    """Latest status text shown by the desktop/web UI."""

    def __init__(self):
        self.text = "Waiting for combat log..."


class ProblemLog:
    """Where the live reader's errors go, so it can carry on past them.

    Each distinct error is written once per run, with its traceback, to
    errors.log in the app's data folder: the same bad line shape can turn up
    thousands of times in a raid. The status text shows the running total."""

    MAX_BYTES = 1_000_000

    def __init__(self, status: StatusHolder, watching: str):
        self._status = status
        self._watching = watching
        self._seen = set()
        self.count = 0

    def report(self, doing: str, exc: BaseException, line: str = "") -> None:
        self.count += 1
        path = Path(storage.data_dir()) / "errors.log"
        self._status.text = (f"{self._watching} ({self.count} problem{'s' if self.count != 1 else ''} "
                             f"skipped, details in {path})")
        frames = traceback.extract_tb(exc.__traceback__)
        where = (frames[-1].filename, frames[-1].lineno) if frames else None
        key = (doing, type(exc), where)
        if key in self._seen:
            return
        self._seen.add(key)
        try:
            too_big = path.exists() and path.stat().st_size > self.MAX_BYTES
            with open(path, "w" if too_big else "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} v{__version__} while {doing}\n")
                if line:
                    f.write(f"line: {line.strip()[:500]}\n")
                f.write("".join(traceback.format_exception(exc)) + "\n")
        except OSError:
            pass  # nowhere to write it; the status text still says so


class UpdateHolder:
    """Result of the one-shot startup update check."""

    def __init__(self):
        self.result = None


def check_for_update_once(holder: "UpdateHolder") -> None:
    """Run the startup update check and store its result."""
    holder.result = update_check.check_for_update(__version__)


def archive_old_logs_once(log_dir: Optional[str]) -> None:
    """Archive eligible old logs without blocking application startup."""
    if not log_dir:
        return
    settings = storage.load_cleanup_settings()
    retention_days = settings.get("retention_days") or 0
    if retention_days <= 0:
        return

    archived = log_archive.archive_old_logs(log_dir, retention_days)
    if archived:
        settings["last_run"] = datetime.now(timezone.utc).isoformat()
        settings["last_archived_count"] = len(archived)
        storage.save_cleanup_settings(settings)


class CharacterSettingsHolder:
    """Per-character settings used by the live reader.

    Alacrity is entered manually because SWTOR combat logs do not expose the
    character's actual alacrity rating/percentage directly.
    """

    def __init__(self):
        self.alacrity_pct: float = 0.0
        self._character: Optional[str] = None

    def sync_for_character(self, character: Optional[str]) -> None:
        """Load settings only when the active character changes."""
        if character == self._character:
            return
        self._character = character
        if character:
            layout = storage.load_overlay_layout(character)
            try:
                self.alacrity_pct = float(layout.get("alacrity_pct", 0.0) or 0.0)
            except (TypeError, ValueError):
                self.alacrity_pct = 0.0
        else:
            self.alacrity_pct = 0.0

    def set_alacrity_pct(self, pct: float) -> None:
        """Update the live value and persist it for the active character."""
        self.alacrity_pct = pct
        if self._character:
            storage.save_overlay_layout({"alacrity_pct": pct}, character=self._character)

    @property
    def character(self) -> Optional[str]:
        return self._character


class HistoryWriter:
    """Persist completed encounters on a dedicated background thread."""

    def __init__(self, status: StatusHolder):
        self._queue: "queue.Queue" = queue.Queue()
        self._status = status
        threading.Thread(target=self._run, daemon=True, name="history-writer").start()

    def submit(self, encounter) -> None:
        self._queue.put(("append", encounter))

    def retract(self, encounter) -> None:
        """Removes a saved pull that turned out to be the first half of a
        fight that carried on (see StatsTracker.note_boss_reading). Queued
        behind its own append, so it never runs first."""
        self._queue.put(("remove", (encounter.log_path, encounter.start_line, encounter.end_line)))

    def wait_until_saved(self, timeout: float) -> bool:
        """Blocks until everything submitted so far is on disk."""
        done = threading.Event()
        self._queue.put(("notify", done))
        return done.wait(timeout)

    def _run(self) -> None:
        while True:
            action, item = self._queue.get()
            try:
                if action == "notify":
                    item.set()
                    continue
                if action == "remove":
                    storage.remove_history_entry(*item)
                    continue
                encounter = item
                storage.append_history_entry(encounter)
            except Exception as exc:  # or no later pull would be saved either
                self._status.text = f"Failed to save a completed pull: {exc}"


def end_process(code: int) -> None:
    """Ends this process at once. os._exit still lets every loaded DLL clean
    up first, which took the web view's .NET runtime 2 s (measured) with the
    overlays' process still alive."""
    if os.name == "nt":
        import ctypes
        current_process = ctypes.c_void_p(-1)
        ctypes.windll.kernel32.TerminateProcess(current_process, code)
    os._exit(code)


class AppCloser:
    """Ends the whole app: window, overlays and background threads.

    Used by the window's X and by the self-updater, whose relaunch helper
    needs this process gone. Returning from main() isn't enough for either:
    Python then tears down Tk, the web view and every thread first, which
    took ~2 s and would leave the app running for good if any got stuck."""

    SAVE_SECONDS = 10.0  # history writes are atomic, so giving up is safe

    def __init__(self, tracker, history_writer: HistoryWriter, exit_process=end_process):
        self._tracker = tracker
        self._history_writer = history_writer
        self._exit = exit_process
        self._lock = threading.Lock()  # never released: only one caller saves

    def close(self) -> None:
        self._lock.acquire()
        # Daemon, so it can never be what keeps the app alive.
        saving = threading.Thread(target=self._save, daemon=True, name="save-on-close")
        saving.start()
        saving.join(self.SAVE_SECONDS)
        self._exit(0)

    def _save(self) -> None:
        # The pull in progress is only rolled over when the NEXT event
        # arrives, so without this the last fight of every session was lost.
        # Confirmed on a real log: a 144.7s, 10-player pull vanished this way.
        try:
            completed = self._tracker.flush_current()
            if completed is not None:
                self._history_writer.submit(completed)
        except Exception as exc:
            print(f"couldn't save the last pull: {exc}")
        self._history_writer.wait_until_saved(self.SAVE_SECONDS)
