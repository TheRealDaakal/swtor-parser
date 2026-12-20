"""
wipe_watch.py

Notices when a live pull ends in a wipe and has its post-wipe review ready
before you look for it.

The web UI polls /api/live twice a second; each poll asks the watcher whether
there is a wipe worth showing. The watcher itself only compares the newest
History entry with the one it saw last -- cheap. The slow part (reading the pull
back from the log and running the survival analysis, a few seconds) happens once
per pull on a background thread, so clicking the banner opens the review at once.

What it deliberately does not do:
- Banner a wipe from before this session: it records the newest entry as already
  seen when it is created.
- Banner an import. A log merge adds many pulls in one go; exactly one new entry
  between two polls is what a live pull looks like.
- Banner kills, resets or fights with no recognised boss; only a wipe on a boss.
- Keep showing a wipe once the next pull is under way.
"""
import threading
from typing import Callable, Optional


def _key(enc) -> Optional[tuple]:
    if not getattr(enc, "log_path", None) or enc.start_line is None or enc.end_line is None:
        return None
    return (enc.log_path, enc.start_line, enc.end_line)


def make_analyser(definitions: Callable[[], Optional[dict]], digests: Callable[[], Optional[list]]):
    """The real analysis: None unless the pull was a wipe on a recognised boss,
    else the review twice (real names, and anonymised for sharing)."""
    def analyse(enc) -> Optional[dict]:
        from analysis import fight_summary, review, survival
        fs = fight_summary.build_fight_summary(enc.log_path, enc.start_line, enc.end_line, definitions())
        if fs.get("outcome") != "wipe" or not fs.get("boss_name"):
            return None
        report = survival.analyze_survival(enc.log_path, enc.start_line, enc.end_line, "wipe")
        boss, dg = fs["boss_name"], digests()
        return {"boss": boss,
                "review": review.build_review(report, boss, dg),
                "review_anon": review.build_review(report, boss, dg, review.Aliaser())}
    return analyse


class WipeWatcher:
    def __init__(self, tracker, analyse: Callable, run_async: bool = True):
        self._tracker = tracker
        self._analyse = analyse
        self._async = run_async
        self._lock = threading.Lock()
        hist = list(tracker.history)
        self._last = hist[-1] if hist else None          # the newest entry already accounted for
        self._record: Optional[dict] = None
        self._generation = 0                              # bumps per new pull so a late result can't land on the wrong one

    # ------------------------------------------------------------ polling
    def poll(self) -> Optional[dict]:
        """The wipe banner payload, or None. Cheap: safe to call every poll."""
        hist = list(self._tracker.history)
        last = hist[-1] if hist else None
        launch = None
        with self._lock:
            if last is not self._last:
                previous, self._last = self._last, last
                self._generation += 1
                self._record = None
                one_new = last is not None and (
                    (len(hist) == 1 and previous is None) or (len(hist) >= 2 and hist[-2] is previous))
                if one_new and _key(last) is not None:
                    launch = (last, self._generation)
            record = self._record
        if launch:
            self._start(*launch)                              # outside the lock: the worker takes it
            with self._lock:
                record = self._record                         # a synchronous analyser has finished by now
        if record is None:
            return None
        if self._tracker.fight_started_after(record["end_line"], record["key"][0]):
            with self._lock:
                if self._record is record:
                    self._record = None
            return None
        for i in range(len(hist) - 1, -1, -1):
            if _key(hist[i]) == record["key"]:
                return {"pull": i + 1, "boss": record["boss"], "headline": record["review"]["headline"],
                        "headline_anon": record["review_anon"]["headline"], "key": list(record["key"])}
        return None                                       # trimmed out of History

    def cached_review(self, path: str, start_line: int, end_line: int, anonymize: bool) -> Optional[dict]:
        """The review already computed for this pull, if it is the banner's."""
        with self._lock:
            r = self._record
            if r and r["key"] == (path, start_line, end_line):
                return r["review_anon" if anonymize else "review"]
        return None

    # ------------------------------------------------------------ analysis
    def _start(self, enc, generation: int) -> None:
        key, end_line = _key(enc), enc.end_line
        if self._async:
            threading.Thread(target=self._work, args=(enc, key, end_line, generation), daemon=True,
                             name="wipe-review").start()
        else:
            self._work(enc, key, end_line, generation)

    def _work(self, enc, key, end_line, generation) -> None:
        try:
            result = self._analyse(enc)
        except Exception:                                  # a failed analysis is a missing banner, never an error
            result = None
        if not result:
            return
        with self._lock:
            if self._generation == generation:
                self._record = {"key": key, "end_line": end_line, **result}
