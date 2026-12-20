"""The release build must install everything the app needs at runtime.

release.yml used to carry its own dependency list, which left out pywin32.
The app falls back to a beep without it, so nothing failed -- the published
zips simply had no spoken alerts.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_release_workflow_installs_from_requirements():
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    installs = [l for l in workflow.splitlines() if l.strip().startswith("run: pip install")]
    assert installs and all("-r requirements.txt" in l for l in installs)


def test_the_installer_is_built_and_published_by_the_workflow():
    """The README tells people every download can be traced to the build log."""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    publish = workflow[workflow.index("gh release create"):]
    for name in ("win64.zip", "win64.zip.sha256", "setup.exe", "setup.exe.sha256"):
        assert f'swtor-parser-v$version-{name}"' in publish


def test_requirements_include_the_voice_library():
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert any(l.startswith("pywin32;") or l.strip() == "pywin32" for l in lines)
