"""
Covers everything in updater.py that doesn't require a real frozen build:
checksum verification, zip extraction shape-handling, prepare_update()'s
orchestration/error paths, what stage_relaunch() launches, and (TestRealSwap)
the PowerShell helper itself, swapping and restarting a stand-in app.
"""
import hashlib
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

import updater


class _FakeStreamResponse:
    """Mimics requests.get(..., stream=True) used as a context manager."""

    def __init__(self, content: bytes, status_code: int = 200):
        self._content = content
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"status {self.status_code}")

    def iter_content(self, chunk_size):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeResponse:
    def __init__(self, text: str = "", status_code: int = 200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"status {self.status_code}")


def _make_zip(tmp_path, top_folder="DPS-Dynamic-Parse-System", files=("app.exe", "readme.txt")):
    zip_path = tmp_path / "release.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name in files:
            zf.writestr(f"{top_folder}/{name}", "content")
    return zip_path


class TestIsFrozen:
    def test_not_frozen_when_running_from_source(self):
        assert updater.is_frozen() is False  # pytest itself is never a frozen build


class TestVerifyChecksum:
    def test_no_sha256_url_is_a_silent_noop(self, tmp_path):
        f = tmp_path / "x.zip"
        f.write_bytes(b"anything")
        updater._verify_checksum(f, None)  # must not raise

    def test_matching_checksum_passes(self, tmp_path, monkeypatch):
        f = tmp_path / "x.zip"
        f.write_bytes(b"hello world")
        digest = hashlib.sha256(b"hello world").hexdigest()
        monkeypatch.setattr(updater.requests, "get", lambda *a, **k: _FakeResponse(digest))
        updater._verify_checksum(f, "https://x/checksum")  # must not raise

    def test_mismatched_checksum_raises(self, tmp_path, monkeypatch):
        f = tmp_path / "x.zip"
        f.write_bytes(b"hello world")
        monkeypatch.setattr(updater.requests, "get",
                             lambda *a, **k: _FakeResponse("0" * 64))
        with pytest.raises(updater.UpdateError, match="doesn't match"):
            updater._verify_checksum(f, "https://x/checksum")

    def test_checksum_fetch_failure_does_not_block_the_update(self, tmp_path, monkeypatch):
        f = tmp_path / "x.zip"
        f.write_bytes(b"hello world")

        def _raise(*a, **k):
            import requests
            raise requests.ConnectionError("offline")
        monkeypatch.setattr(updater.requests, "get", _raise)
        updater._verify_checksum(f, "https://x/checksum")  # must not raise


class TestExtract:
    def test_extracts_the_single_top_level_folder(self, tmp_path):
        zip_path = _make_zip(tmp_path)
        result = updater._extract(zip_path, tmp_path / "out")
        assert result.name == "DPS-Dynamic-Parse-System"
        assert (result / "app.exe").exists()
        assert (result / "readme.txt").exists()

    def test_bad_zip_raises_update_error(self, tmp_path):
        bad = tmp_path / "bad.zip"
        bad.write_bytes(b"not a zip file")
        with pytest.raises(updater.UpdateError, match="isn't a valid zip"):
            updater._extract(bad, tmp_path / "out")

    def test_reextracting_clears_the_previous_extraction(self, tmp_path):
        dest = tmp_path / "out"
        dest.mkdir()
        stale = dest / "stale_leftover.txt"
        stale.write_text("old")
        zip_path = _make_zip(tmp_path)
        updater._extract(zip_path, dest)
        assert not stale.exists()


class TestPrepareUpdate:
    def test_raises_when_not_frozen(self):
        assert updater.is_frozen() is False
        with pytest.raises(updater.UpdateError, match="packaged app"):
            updater.prepare_update("https://x/zip")

    def test_raises_when_zip_url_missing(self, monkeypatch):
        monkeypatch.setattr(updater, "is_frozen", lambda: True)
        with pytest.raises(updater.UpdateError, match="doesn't have a downloadable zip"):
            updater.prepare_update(None)

    def test_full_happy_path_downloads_verifies_and_extracts(self, tmp_path, monkeypatch):
        monkeypatch.setattr(updater, "is_frozen", lambda: True)
        monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        zip_path = _make_zip(src_dir)
        zip_bytes = zip_path.read_bytes()
        digest = hashlib.sha256(zip_bytes).hexdigest()

        def fake_get(url, timeout=None, stream=None):
            if stream:
                return _FakeStreamResponse(zip_bytes)
            return _FakeResponse(digest)
        monkeypatch.setattr(updater.requests, "get", fake_get)

        result = updater.prepare_update("https://x/zip", "https://x/zip.sha256")
        assert result.name == "DPS-Dynamic-Parse-System"
        assert (result / "app.exe").exists()


class TestStageRelaunch:
    def test_launches_the_helper_with_every_path(self, tmp_path, monkeypatch):
        monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(updater, "install_dir", lambda: tmp_path / "install")
        monkeypatch.setattr(updater.sys, "executable", str(tmp_path / "install" / "MyApp.exe"))

        launched = {}
        monkeypatch.setattr(updater.subprocess, "Popen",
                             lambda cmd, **kw: launched.update(cmd=cmd, kw=kw))

        staged = tmp_path / "staged_app"
        staged.mkdir()
        updater.stage_relaunch(staged)

        env = launched["kw"]["env"]
        assert env["DPS_UPDATE_PID"] == str(os.getpid())
        assert env["DPS_UPDATE_INSTALL_DIR"] == str(tmp_path / "install")
        assert env["DPS_UPDATE_STAGED_DIR"] == str(staged)
        assert env["DPS_UPDATE_EXE_NAME"] == "MyApp.exe"
        assert env["DPS_UPDATE_LOG_PATH"] == str(updater.update_log_path())
        for name in (n for n in env if n.startswith("DPS_UPDATE_")):
            assert f"$env:{name}" in updater._RELAUNCH_SCRIPT
        assert "PATH" in {n.upper() for n in env}, "the rest of the environment is kept"

        # Must actually launch the helper, detached (not waited on inline).
        script_path = tmp_path / "dps-update-relaunch.ps1"
        assert launched["cmd"][0] == "powershell.exe"
        assert str(script_path) in launched["cmd"]
        assert script_path.read_bytes().isascii()


@pytest.mark.skipif(os.name != "nt", reason="the helper is Windows PowerShell")
class TestRealSwap:
    """Runs the real helper on a stand-in app. Folder names with an accent used
    to leave the user with a closed app, no update and no log."""

    def _update(self, root, hold=False, temp=None):
        temp, app = temp or root / "temp", root / "App"
        staged = temp / "staged" / "App"
        for folder, version in ((app, "old"), (staged, "new")):
            folder.mkdir(parents=True)
            (folder / "version.txt").write_text(version)
            (folder / "App.cmd").write_text(f'@echo {version}> "%~dp0..\\ran.txt"\n')
        code = ("import sys, tempfile, updater; from pathlib import Path;"
                "tempfile.tempdir = sys.argv[1]; sys.executable = sys.argv[2];"
                "updater.stage_relaunch(Path(sys.argv[3]))")
        blocker = (subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=app)
                   if hold else None)
        try:
            subprocess.run([sys.executable, "-c", code, str(temp), str(app / "App.cmd"), str(staged)],
                           check=True, cwd=Path(updater.__file__).parent)
            ran, log = root / "ran.txt", temp / "dps-update.log"
            deadline = time.time() + 45
            while time.time() < deadline:
                if ran.exists() and log.exists() and log.read_text("utf-8-sig").rstrip().endswith(
                        ("update complete", "previous version restarted")):
                    break
                time.sleep(0.2)
            return ((app / "version.txt").read_text(), ran.exists() and ran.read_text().strip(),
                    log.exists() and log.read_text("utf-8-sig"))
        finally:
            if blocker:
                blocker.kill()
                blocker.wait()

    @pytest.mark.parametrize("name", [
        "plain", "José", "Дима", "O'Brien", "cash$money `t", "br[ack]et", "curly \u2019 \u201cq\u201d"])
    def test_the_app_is_replaced_and_restarted(self, tmp_path, name):
        installed, ran, log = self._update(tmp_path / name)
        assert (installed, ran) == ("new", "new")
        assert name in log, "the log names the folder correctly"
        assert not (tmp_path / name / "App.old").exists()

    def test_an_app_on_another_drive_than_the_temp_folder(self, tmp_path):
        """PowerShell 5.1 won't move a folder from one drive to another."""
        free = next(c for c in "ZYXWVUTSRQPONM" if not os.path.exists(f"{c}:\\"))
        (tmp_path / "drive").mkdir()
        subprocess.run(["subst", f"{free}:", str(tmp_path / "drive")], check=True)
        try:
            installed, ran, log = self._update(Path(f"{free}:\\"), temp=tmp_path / "temp")
        finally:
            subprocess.run(["subst", f"{free}:", "/D"], check=True)
        assert (installed, ran) == ("new", "new"), log

    def test_a_folder_that_cannot_be_moved_still_gets_its_app_back(self, tmp_path):
        installed, ran, log = self._update(tmp_path / "held", hold=True)
        assert (installed, ran) == ("old", "old")
        assert "NOT UPDATED" in log


class TestRelaunchScriptRobustness:
    """Both live reports of the self-updater ("the viewer closed, but it
    didn't restart", then "the auto updater doesnt update and restart the
    parser") had the same shape: something went wrong and there was
    NOTHING to look at. Every failure path exited silently with output
    routed to DEVNULL. These lock in the structure that fixed that."""

    def test_log_lives_outside_the_install_dir(self, tmp_path, monkeypatch):
        """It has to survive the install directory being renamed out from
        under it mid-update."""
        monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(updater, "install_dir", lambda: tmp_path / "install")
        assert updater.install_dir() not in updater.update_log_path().parents

    def test_the_swap_retries_instead_of_giving_up_on_first_failure(self):
        """Windows keeps handles open briefly AFTER a process exits (AV
        scanning the closed .exe, search indexer). A single attempt that
        lost that race used to fall into the catch and exit silently."""
        script = updater._RELAUNCH_SCRIPT
        assert "for ($i = 1; $i -le 10; $i++)" in script
        assert "rename attempt $i failed" in script

    def test_backup_cleanup_cannot_abort_the_relaunch(self):
        """THE bug: `Remove-Item $backup` used to sit inside the same try as
        the swap. When it threw (locked leftover) AFTER the new version was
        already in place, the catch saw $installDir present, skipped the
        restore, and exit 1'd -- never reaching Start-Process. The update
        applied and the app simply never came back. The cleanup must now be
        its own best-effort block, positioned before the relaunch."""
        script = updater._RELAUNCH_SCRIPT
        cleanup_at = script.index("removed .old backup")
        relaunch_at = script.index("[System.Diagnostics.Process]::Start($start)")
        assert cleanup_at < relaunch_at, "cleanup runs before the relaunch"

        # Scoped to the cleanup block ITSELF -- ending where the separate
        # (and legitimate) "the exe isn't there" guard begins, which does
        # exit on purpose.
        cleanup_block = script[cleanup_at:script.index("$exePath = Join-Path")]
        assert "exit 1" not in cleanup_block, (
            "a failed backup cleanup must only log, never abort the update"
        )

    def test_every_abort_path_logs_a_reason(self):
        script = updater._RELAUNCH_SCRIPT
        for marker in ("ABORT: pid", "NOT UPDATED: could not move the old install aside",
                       "RELAUNCH SKIPPED", "RELAUNCH FAILED"):
            assert marker in script, f"missing diagnostic for {marker!r}"

    def test_relaunch_sets_the_working_directory(self):
        """The app resolves its own bundled data relative to where it starts."""
        assert "$start.WorkingDirectory = $installDir" in updater._RELAUNCH_SCRIPT


class TestHelperDoesNotLockTheInstallDir:
    """The third and final cause of "it closed and never came back".

    A child process inherits its parent's working directory, and this app's
    working directory IS its install directory (the Start Menu shortcut sets
    no WorkingDir, so Windows defaults it to the exe's folder). The relaunch
    helper was therefore launched standing inside the very directory it had
    to rename. Windows refuses to rename a directory that is any process's
    cwd, so this failed 100% of the time -- the field log showed the same
    "because it is in use" error on all 10 retry attempts. Retrying could
    never have helped; only moving out of the directory can.
    """

    def test_helper_is_launched_from_a_neutral_working_directory(self, tmp_path, monkeypatch):
        install = tmp_path / "install"
        monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setattr(updater, "install_dir", lambda: install)
        monkeypatch.setattr(updater.sys, "executable", str(install / "MyApp.exe"))

        captured = {}
        monkeypatch.setattr(updater.subprocess, "Popen",
                             lambda cmd, **kw: captured.update(kw))

        staged = tmp_path / "staged_app"
        staged.mkdir()
        updater.stage_relaunch(staged)

        cwd = captured.get("cwd")
        assert cwd is not None, "must pass an explicit cwd, not inherit the app's"
        assert Path(cwd).resolve() != install.resolve(), (
            "the helper must not run from inside the directory it renames"
        )

    def test_script_also_moves_itself_out_of_the_install_dir(self):
        assert "Set-Location" in updater._RELAUNCH_SCRIPT

    def test_script_waits_for_child_processes_too(self):
        """Killing the launching pid isn't enough -- its children inherit the
        same working directory and hold the same lock."""
        script = updater._RELAUNCH_SCRIPT
        assert "still waiting on" in script
        assert "StartsWith($installDir" in script
