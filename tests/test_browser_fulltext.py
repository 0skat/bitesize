"""The browser experiment, driven by a stand-in for Chromium."""

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

TEXT = "The committee met on Tuesday and agreed a plan for the harbour wall. " * 15

# Behaves like `chromium --dump-dom URL`, picking its behaviour from the URL.
FAKE = f'''#!{sys.executable}
import subprocess, sys, time
url = sys.argv[-1]
if "crash" in url:
    sys.exit(3)
if "hang" in url:
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    open(sys.argv[0] + ".helper", "w").write(str(helper.pid))
    time.sleep(30)
hold = b"x" * 40_000_000
time.sleep(0.5)
print("<html><body><article><p>" + ({TEXT!r} if "good" in url else "Watch") + "</p></article></body></html>")
'''


@pytest.fixture
def script(tmp_path, monkeypatch):
    path = Path(__file__).parent.parent / "scripts" / "browser-fulltext.py"
    spec = importlib.util.spec_from_file_location("browser_fulltext", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fake = tmp_path / "chromium"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    monkeypatch.setattr(module, "find_browser", lambda: str(fake))
    monkeypatch.setattr(module, "OUTPUT_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    module.fake = str(fake)

    def run(*args):
        monkeypatch.setattr("sys.argv", ["browser-fulltext.py", *args])
        return module.main()

    module.run = run
    return module


def _record(tmp_path, name, *rows):
    (tmp_path / "logs" / f"brave-fulltext-{name}.json").write_text(json.dumps([
        {"url": f"https://n.test/{u}", "host": "n.test", "reason": r, "full": not r}
        for u, r in rows]))


def test_only_pages_a_browser_may_help_are_tried(script, tmp_path, capsys):
    _record(tmp_path, "1", ("good", "no_text"), ("bad", "no_text"), ("ok", ""),
            ("no", "refused"), ("pay", "paywalled"))
    assert script.run() == 0
    out = capsys.readouterr().out
    assert "Not trying: 1 refused, 1 paywalled" in out
    assert "Pages tried: 2, recovered: 1" in out
    assert "20.0 (1 of 5)" in out
    assert "**KEEP**" in out
    saved = json.loads(next((tmp_path / "logs").glob("browser-*.json")).read_text())
    assert [r["url"][-4:] for r in saved if r["full"]] == ["good"]


def test_the_latest_run_of_a_story_counts_once(script, tmp_path, capsys):
    _record(tmp_path, "20260101", ("good", "timeout"), ("a", ""))
    _record(tmp_path, "20260102", ("good", ""), ("b", ""))
    assert script.run() == 0
    out = capsys.readouterr().out
    assert "3 stories, 0 did not open" in out
    assert "Nothing left" in out


def _result(**kw):
    return {"host": "n", "before": "no_text", "after": "", "full": True, "chars": 900,
            "seconds": 5, "memory_mb": 300, **kw}


@pytest.mark.parametrize("change,opened,verdict", [
    ({}, 33, "KEEP"),
    ({}, 34, "DROP"),
    ({"seconds": 15.1}, 33, "DROP"),
    ({"memory_mb": 601}, 33, "DROP"),
])
def test_every_part_of_the_pass_mark_is_needed(script, change, opened, verdict):
    assert f"**{verdict}**" in script.summary([_result(**change)], opened)


def test_memory_and_time_are_measured(script):
    page, seconds, memory = script.render(script.fake, "https://n.test/good")
    assert b"harbour" in page
    assert seconds >= 0.5
    assert memory > 40


def test_a_hung_browser_is_stopped_with_its_helpers(script):
    started = time.monotonic()
    page, _, _ = script.render(script.fake, "https://n.test/hang", limit=1)
    assert page == b""
    assert time.monotonic() - started < 5
    helper = Path(f"/proc/{Path(script.fake + '.helper').read_text()}/stat")
    for _ in range(20):                      # the kill is not instant
        if not _running(helper):
            break
        time.sleep(0.1)
    assert not _running(helper)


def _running(stat):
    try:
        return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_a_browser_that_never_starts_is_not_a_result(script, tmp_path, capsys):
    _record(tmp_path, "1", ("crash", "no_text"))
    assert script.run() == 1
    assert "not a result" in capsys.readouterr().err
    assert not list((tmp_path / "logs").glob("browser-*.json"))
