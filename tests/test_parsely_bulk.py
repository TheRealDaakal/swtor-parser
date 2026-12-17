"""Bulk Parsely upload: one file at a time, a pause between files, and backing
off when Parsely struggles. Every upload here is a fake -- nothing is sent."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import parsely_upload
from parsely_upload import ParselyUploadResult, upload_many


def _files(tmp_path, n, content="[00:00:01.000] x\n"):
    paths = []
    for i in range(n):
        p = tmp_path / f"combat_{i}.txt"
        p.write_text(content, encoding="utf-8")
        paths.append(str(p))
    return paths


def ok(link="abc"):
    return ParselyUploadResult(success=True, link=link)


def busy():
    return ParselyUploadResult(success=False, error="busy", retryable=True)


def refused():
    return ParselyUploadResult(success=False, error="NOT OK")


class Clock:
    """Records every sleep instead of waiting."""
    def __init__(self):
        self.sleeps = []

    def __call__(self, seconds):
        self.sleeps.append(round(seconds, 3))

    def total(self):
        return round(sum(self.sleeps), 3)


class TestUploadMany:
    def test_uploads_each_file_in_order_with_a_pause_between_but_not_after_the_last(self, tmp_path):
        paths, clock, seen = _files(tmp_path, 3), Clock(), []

        def upload(p):
            seen.append(p)
            return ok(link=f"L{len(seen)}")

        items = upload_many(paths, upload, delay_seconds=3.0, sleep=clock)
        assert seen == paths
        assert [i["status"] for i in items] == ["done"] * 3
        assert [i["link"] for i in items] == ["L1", "L2", "L3"]
        assert clock.total() == 6.0          # two gaps of 3s, none after the last file

    def test_a_busy_server_is_retried_with_growing_waits_then_succeeds(self, tmp_path):
        paths, clock = _files(tmp_path, 1), Clock()
        replies = iter([busy(), busy(), ok()])
        items = upload_many(paths, lambda p: next(replies), backoff_seconds=5.0, sleep=clock)
        assert items[0]["status"] == "done" and items[0]["attempts"] == 3
        assert clock.total() == 5.0 + 15.0   # 5s, then 15s

    def test_gives_up_after_the_retry_limit_and_carries_on_with_the_next_file(self, tmp_path):
        paths, clock = _files(tmp_path, 2), Clock()
        calls = []

        def upload(p):
            calls.append(p)
            return busy() if p == paths[0] else ok()

        items = upload_many(paths, upload, max_retries=2, delay_seconds=0, backoff_seconds=1.0, sleep=clock)
        assert items[0]["status"] == "failed" and items[0]["attempts"] == 3     # 1 try + 2 retries
        assert items[0]["error"] == "busy"
        assert items[1]["status"] == "done"
        assert calls.count(paths[0]) == 3

    def test_a_refused_file_is_not_retried(self, tmp_path):
        paths, clock = _files(tmp_path, 1), Clock()
        calls = []
        items = upload_many(paths, lambda p: (calls.append(p), refused())[1], sleep=clock)
        assert items[0]["status"] == "failed" and len(calls) == 1 and clock.total() == 0

    def test_missing_and_empty_files_are_skipped_without_an_upload(self, tmp_path):
        good = _files(tmp_path, 1)[0]
        empty = tmp_path / "empty.txt"
        empty.write_text("")
        calls = []
        items = upload_many([str(empty), str(tmp_path / "gone.txt"), good],
                            lambda p: (calls.append(p), ok())[1], delay_seconds=0, sleep=Clock())
        assert [i["status"] for i in items] == ["skipped", "skipped", "done"]
        assert calls == [good]

    def test_cancelling_between_files_stops_and_marks_the_rest(self, tmp_path):
        paths, clock = _files(tmp_path, 4), Clock()
        flag = {"cancel": False}

        def upload(p):
            if p == paths[1]:
                flag["cancel"] = True          # the user hits Cancel during the second upload
            return ok()

        items = upload_many(paths, upload, delay_seconds=3.0, sleep=clock, should_cancel=lambda: flag["cancel"])
        assert [i["status"] for i in items] == ["done", "done", "cancelled", "cancelled"]

    def test_cancelling_during_a_backoff_wait_is_prompt(self, tmp_path):
        paths = _files(tmp_path, 2)
        clock = Clock()
        n = {"naps": 0}

        def cancel():
            n["naps"] = len(clock.sleeps)
            return len(clock.sleeps) >= 2     # cancel after one second of a 5s wait

        items = upload_many(paths, lambda p: busy(), backoff_seconds=5.0, sleep=clock, should_cancel=cancel)
        assert [i["status"] for i in items] == ["cancelled", "cancelled"]
        assert clock.total() <= 1.5            # didn't sit out the whole wait

    def test_progress_is_published_as_it_goes(self, tmp_path):
        paths, snapshots = _files(tmp_path, 2), []
        upload_many(paths, lambda p: ok(), delay_seconds=0, sleep=Clock(),
                    on_update=lambda items: snapshots.append([i["status"] for i in items]))
        assert snapshots[0] == ["pending", "pending"]
        assert ["uploading", "pending"] in snapshots
        assert snapshots[-1] == ["done", "done"]


class TestSendClassifiesFailures:
    class _Resp:
        def __init__(self, status, text=""):
            self.status_code, self.text = status, text

    def _send(self, monkeypatch, response=None, exc=None):
        import requests

        def post(*a, **k):
            if exc:
                raise exc
            return response
        monkeypatch.setattr(parsely_upload.requests, "post", post)
        return parsely_upload._send(b"x", "f.txt", {})

    def test_rate_limit_and_server_errors_are_retryable(self, monkeypatch):
        for status in (429, 500, 503):
            r = self._send(monkeypatch, self._Resp(status))
            assert not r.success and r.retryable and str(status) in r.error

    def test_network_failure_is_retryable(self, monkeypatch):
        import requests
        r = self._send(monkeypatch, exc=requests.ConnectionError("down"))
        assert not r.success and r.retryable

    def test_a_refusal_from_parsely_is_not(self, monkeypatch):
        r = self._send(monkeypatch, self._Resp(200, "<root><status>error</status><error>bad file</error></root>"))
        assert not r.success and not r.retryable and "bad file" in r.error

    def test_success_still_parses(self, monkeypatch):
        r = self._send(monkeypatch, self._Resp(200, "<root><file>https://parsely.io/parser/view/1</file></root>"))
        assert r.success and r.link.endswith("/1")


class TestBulkUploadState:
    def _wait(self, state, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if not state.snapshot()["running"]:
                return
            time.sleep(0.01)
        raise AssertionError("bulk upload did not finish")

    def test_runs_in_the_background_and_reports_progress(self, tmp_path, monkeypatch):
        monkeypatch.setattr(parsely_upload, "BULK_DELAY_SECONDS", 0)
        state = parsely_upload.BulkUploadState()
        assert state.start(_files(tmp_path, 2), lambda p: ok()) is True
        self._wait(state)
        snap = state.snapshot()
        assert (snap["total"], snap["done"], snap["failed"], snap["running"]) == (2, 2, 0, False)

    def test_only_one_runs_at_a_time(self, tmp_path, monkeypatch):
        monkeypatch.setattr(parsely_upload, "BULK_DELAY_SECONDS", 0)
        gate = threading.Event()
        state = parsely_upload.BulkUploadState()
        assert state.start(_files(tmp_path, 1), lambda p: (gate.wait(5), ok())[1]) is True
        assert state.start(_files(tmp_path, 1), lambda p: ok()) is False
        gate.set()
        self._wait(state)
        assert state.start(_files(tmp_path, 1), lambda p: ok()) is True      # free again
        self._wait(state)


# ------------------------------------------------------------------ routes

from tests.test_web_server_routes import _get, _post, env  # noqa: E402,F401  (reuse the real-server fixture)


class TestBulkRoutes:
    def _wait(self, base, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            snap = _get(base, "/api/parsely/bulk")[1]
            if not snap["running"]:
                return snap
            time.sleep(0.02)
        raise AssertionError("bulk upload did not finish")

    def test_uploads_the_chosen_logs_and_reports_links(self, env, tmp_path, monkeypatch):
        base, *_ = env
        monkeypatch.setattr(parsely_upload, "BULK_DELAY_SECONDS", 0)
        sent = []
        monkeypatch.setattr(parsely_upload, "upload_file",
                            lambda path, **kw: (sent.append((path, kw["visibility"])), ok(link="L"))[1])
        paths = _files(tmp_path, 2)
        status, body = _post(base, "/api/parsely/bulk", {"paths": paths})
        assert status == 200 and body == {"started": True, "total": 2}
        snap = self._wait(base)
        assert [i["status"] for i in snap["items"]] == ["done", "done"]
        assert [p for p, _v in sent] == paths

    def test_rejects_empty_non_txt_and_oversized_requests(self, env, tmp_path):
        base, *_ = env
        assert _post(base, "/api/parsely/bulk", {"paths": []})[0] == 400
        assert _post(base, "/api/parsely/bulk", {})[0] == 400
        secret = tmp_path / "id_rsa"
        secret.write_text("key")
        status, body = _post(base, "/api/parsely/bulk", {"paths": [str(secret)]})
        assert status == 400 and "not a .txt" in body["error"]
        too_many = [str(tmp_path / f"{i}.txt") for i in range(parsely_upload.BULK_MAX_FILES + 1)]
        assert _post(base, "/api/parsely/bulk", {"paths": too_many})[0] == 400

    def test_a_second_request_while_one_runs_gets_409_and_cancel_stops_it(self, env, tmp_path, monkeypatch):
        base, *_ = env
        monkeypatch.setattr(parsely_upload, "BULK_DELAY_SECONDS", 0)
        gate = threading.Event()
        monkeypatch.setattr(parsely_upload, "upload_file",
                            lambda path, **kw: (gate.wait(5), ok())[1])
        paths = _files(tmp_path, 3)
        assert _post(base, "/api/parsely/bulk", {"paths": paths})[0] == 200
        assert _post(base, "/api/parsely/bulk", {"paths": paths})[0] == 409
        assert _post(base, "/api/parsely/bulk/cancel")[1] == {"ok": True}
        gate.set()
        snap = self._wait(base)
        assert [i["status"] for i in snap["items"]][1:] == ["cancelled", "cancelled"]
