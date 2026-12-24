"""Runtime state helpers shared by the desktop application entry point.

Keeping these small state holders outside ``main.py`` keeps startup wiring and
background processing separate from mutable application state while preserving
the existing public behavior.
"""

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

    def _run(self) -> None:
        while True:
            action, item = self._queue.get()
            try:
                if action == "remove":
                    storage.remove_history_entry(*item)
                    continue
                encounter = item
                storage.append_history_entry(encounter)
            except Exception as exc:  # or no later pull would be saved either
                self._status.text = f"Failed to save a completed pull: {exc}"
