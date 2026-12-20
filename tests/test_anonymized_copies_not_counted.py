"""
"Anonymize a log" saves the copy beside the original, i.e. in CombatLogs. Deep
Dive indexed that as another session: every pull in it counted twice, with
"Player1", "Player2"... showing up as extra raiders.
"""
import json
import os

import pytest

from analysis import corpus, loadouts, patterns
from anonymize import anonymize_file, anonymized_path
from test_corpus import _pull_lines, _write_log

NAME = "combat_2026-03-05_14_00_00_1234567.txt"


@pytest.fixture
def folder(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(corpus, "MIN_FILE_BYTES", 0)
    logs = tmp_path / "logs"
    logs.mkdir()
    path = _write_log(logs, NAME, _pull_lines("14:00:00"))
    copy = anonymized_path(logs / NAME)
    anonymize_file(path, str(copy))
    assert copy.exists()
    return logs


def test_the_index_counts_each_pull_once(folder):
    index = corpus.build_index(str(folder))
    assert [s["file"] for s in index["sessions"]] == [NAME]
    names = {p["name"] for s in index["sessions"] for e in s["encounters"] for p in e["players"]}
    assert names == {"Dps"}


def test_class_and_cast_data_skips_copies(folder):
    assert list(loadouts.Loadouts.build(str(folder)).files) == [NAME]


def test_an_index_built_by_an_older_version_is_cleaned_when_loaded(folder):
    index = corpus.build_index(str(folder))
    copy = {**index["sessions"][0], "file": os.path.basename(anonymized_path(folder / NAME))}
    index["sessions"].append(copy)
    corpus._cache_path().write_text(json.dumps(index), encoding="utf-8")
    assert [s["file"] for s in corpus.load_index()["sessions"]] == [NAME]

    files = {s["file"]: {"key": "", "pulls": [s["file"]]} for s in index["sessions"]}
    patterns._cache_path().write_text(
        json.dumps({"version": patterns.DIGEST_VERSION, "files": files}), encoding="utf-8")
    assert patterns.load_digests() == [NAME]
