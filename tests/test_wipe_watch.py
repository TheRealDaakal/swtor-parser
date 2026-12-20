"""
wipe_watch.WipeWatcher: when a live wipe gets a banner, and when it doesn't.
Tracker and analysis are hand-made doubles, so each case is about the watching
logic alone; the real analysis is covered by test_survival/test_review.
"""
import threading
import time

import pytest

import wipe_watch
from wipe_watch import WipeWatcher, make_analyser


class Enc:
    def __init__(self, start, end, path="log.txt"):
        self.log_path, self.start_line, self.end_line = path, start, end


class Tracker:
    """The two things the watcher reads: .history and fight_started_after()."""
    def __init__(self, history=()):
        self.history = list(history)
        self.next_fight_line = None

    def fight_started_after(self, line, log_path=None):
        return self.next_fight_line is not None and self.next_fight_line > line


def result(boss="Brontes", headline="Ana died first at 100.0 s to Slam."):
    return {"boss": boss, "review": {"headline": headline, "tag": "real"},
            "review_anon": {"headline": headline.replace("Ana", "Player 1"), "tag": "anon"}}


class Analyser:
    def __init__(self, out=None, raises=False):
        self.calls, self.out, self.raises = [], out, raises

    def __call__(self, enc):
        self.calls.append(enc)
        if self.raises:
            raise RuntimeError("log vanished")
        return self.out(enc) if callable(self.out) else self.out


def watcher(tracker, analyse):
    return WipeWatcher(tracker, analyse, run_async=False)


class TestWhenItBanners:
    def test_a_wipe_that_appears_after_start_up_gets_a_banner(self):
        t, a = Tracker(), Analyser(result())
        w = watcher(t, a)
        assert w.poll() is None
        t.history.append(Enc(10, 200))
        p = w.poll()
        assert p == {"pull": 1, "boss": "Brontes", "headline": "Ana died first at 100.0 s to Slam.",
                     "headline_anon": "Player 1 died first at 100.0 s to Slam.", "key": ["log.txt", 10, 200]}

    def test_pulls_already_in_history_at_start_up_are_not_bannered(self):
        t, a = Tracker([Enc(1, 50), Enc(60, 150)]), Analyser(result())
        w = watcher(t, a)
        assert w.poll() is None and a.calls == []

    def test_analysis_runs_once_per_pull_not_once_per_poll(self):
        t, a = Tracker(), Analyser(result())
        w = watcher(t, a)
        t.history.append(Enc(10, 200))
        for _ in range(20):
            w.poll()
        assert len(a.calls) == 1

    def test_a_kill_or_non_boss_pull_gets_no_banner(self):
        t, a = Tracker(), Analyser(None)                  # the real analyser returns None for those
        w = watcher(t, a)
        t.history.append(Enc(10, 200))
        assert w.poll() is None and len(a.calls) == 1

    def test_a_failing_analysis_is_no_banner_and_is_not_retried_every_poll(self):
        t, a = Tracker(), Analyser(raises=True)
        w = watcher(t, a)
        t.history.append(Enc(10, 200))
        assert w.poll() is None and w.poll() is None
        assert len(a.calls) == 1

    def test_a_pull_with_no_line_range_is_ignored(self):
        t, a = Tracker(), Analyser(result())
        w = watcher(t, a)
        t.history.append(Enc(None, None))
        assert w.poll() is None and a.calls == []

    def test_an_import_adding_several_pulls_at_once_is_not_a_live_wipe(self):
        t, a = Tracker(), Analyser(result())
        w = watcher(t, a)
        t.history.extend([Enc(1, 50), Enc(60, 150), Enc(160, 300)])
        assert w.poll() is None and a.calls == []
        t.history.append(Enc(400, 500))                    # but the next live pull is one new entry again
        assert w.poll() is not None and len(a.calls) == 1

    def test_the_next_wipe_replaces_the_banner(self):
        t, a = Tracker(), Analyser(lambda e: result(headline=f"wipe at {e.start_line}"))
        w = watcher(t, a)
        t.history.append(Enc(10, 200))
        assert w.poll()["headline"] == "wipe at 10"
        t.history.append(Enc(300, 500))
        p = w.poll()
        assert p["headline"] == "wipe at 300" and p["pull"] == 2


class TestWhenItClears:
    def test_it_clears_once_the_next_fight_is_under_way(self):
        t = Tracker()
        w = watcher(t, Analyser(result()))
        t.history.append(Enc(10, 200))
        assert w.poll() is not None
        t.next_fight_line = 150                            # a stray event before the wipe's end: not a new pull
        assert w.poll() is not None
        t.next_fight_line = 260
        assert w.poll() is None and w.poll() is None

    def test_a_trimmed_out_pull_has_no_banner_and_a_shifted_one_keeps_its_number(self):
        t = Tracker([Enc(1, 5)])
        w = watcher(t, Analyser(result()))
        t.history.append(Enc(10, 200))
        assert w.poll()["pull"] == 2
        t.history.insert(0, Enc(0, 0))                     # history shifts: number follows the entry
        assert w.poll()["pull"] == 3
        t.history[:] = [Enc(500, 600)]                     # the wipe fell out of History
        assert w.poll() is None


class TestCachedReview:
    def test_the_banner_pulls_review_is_served_from_cache_in_both_name_modes(self):
        t = Tracker()
        w = watcher(t, Analyser(result()))
        t.history.append(Enc(10, 200))
        w.poll()
        assert w.cached_review("log.txt", 10, 200, False)["tag"] == "real"
        assert w.cached_review("log.txt", 10, 200, True)["tag"] == "anon"

    def test_any_other_pull_is_not_cached(self):
        t = Tracker()
        w = watcher(t, Analyser(result()))
        t.history.append(Enc(10, 200))
        w.poll()
        assert w.cached_review("log.txt", 10, 201, False) is None
        assert w.cached_review("other.txt", 10, 200, False) is None


class TestAsync:
    def test_the_slow_analysis_does_not_block_poll_and_lands_later(self):
        gate = threading.Event()

        def slow(enc):
            gate.wait(5)
            return result()
        t = Tracker()
        w = WipeWatcher(t, slow)                           # real background thread
        t.history.append(Enc(10, 200))
        started = time.time()
        assert w.poll() is None and time.time() - started < 1
        gate.set()
        for _ in range(100):
            p = w.poll()
            if p:
                break
            time.sleep(0.02)
        assert p and p["boss"] == "Brontes"

    def test_a_result_that_arrives_after_the_next_pull_is_dropped(self):
        gate = threading.Event()
        t = Tracker()

        def slow_first(enc):
            if enc.start_line == 10:
                gate.wait(5)
            return result(headline=f"wipe at {enc.start_line}")
        w = WipeWatcher(t, slow_first)
        t.history.append(Enc(10, 200))
        w.poll()
        t.history.append(Enc(300, 500))
        for _ in range(100):
            p = w.poll()
            if p:
                break
            time.sleep(0.02)
        gate.set()
        time.sleep(0.2)
        assert w.poll()["headline"] == "wipe at 300"       # the slow first result never overwrote it


class TestMakeAnalyser:
    """The real analyser, with the log-reading pieces replaced."""
    @pytest.fixture
    def fakes(self, monkeypatch):
        from analysis import fight_summary, survival
        from test_review import wipe_report
        state = {"fs": {"outcome": "wipe", "boss_name": "Thrasher"}, "calls": []}
        monkeypatch.setattr(fight_summary, "build_fight_summary", lambda *a, **k: state["fs"])
        monkeypatch.setattr(survival, "analyze_survival",
                            lambda path, s, e, outcome=None, **k: state["calls"].append(outcome) or wipe_report())
        return state

    def test_a_wipe_on_a_boss_returns_both_reviews(self, fakes):
        out = make_analyser(lambda: None, lambda: None)(Enc(1, 2))
        assert out["boss"] == "Thrasher"
        assert out["review"]["headline"].startswith("Ana died first")
        assert out["review_anon"]["headline"].startswith("Player 1 died first")
        assert fakes["calls"] == ["wipe"]

    @pytest.mark.parametrize("fs", [{"outcome": "kill", "boss_name": "Thrasher"},
                                    {"outcome": "reset", "boss_name": "Thrasher"},
                                    {"outcome": "wipe", "boss_name": None},
                                    {"outcome": "unknown", "boss_name": None}])
    def test_only_a_wipe_on_a_recognised_boss_is_analysed(self, fakes, fs):
        fakes["fs"] = fs
        assert make_analyser(lambda: None, lambda: None)(Enc(1, 2)) is None
        assert fakes["calls"] == []                        # no survival analysis spent on it
