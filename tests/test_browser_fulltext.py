"""The browser experiment, driven by a stand-in for both browsers."""

import hashlib
import importlib.util
import io
import json
import sys
import tarfile
import time
from pathlib import Path

import pytest

TEXT = "The committee met on Tuesday and agreed a plan for the harbour wall. " * 15

# Behaves like either browser, picking its behaviour from the URL. As Chromium it
# answers the debugging protocol on files 3 and 4; as Obscura it prints.
FAKE = f'''#!{sys.executable}
import json, os, subprocess, sys, time
if "--version" in sys.argv:
    sys.exit(0)
hold = b"x" * 40_000_000

def look(url):
    if "crash" in url:
        sys.exit(3)
    if "hang" in url:
        helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        open(sys.argv[0] + ".helper", "w").write(str(helper.pid))
        time.sleep(30)
    time.sleep(0.5)
    good = "good" in url and not ("chromium-only" in url and "fetch" in sys.argv)
    text = {TEXT!r} if good else "Watch"
    return json.dumps(dict(title="T", address=url, finished="stuck" not in url,
                           html="<html><body><article><p>" + text + "</p></article></body></html>"))

if "--remote-debugging-pipe" not in sys.argv:
    print(look(next(a for a in sys.argv if a.startswith("https:"))))
    sys.exit(0)
url, buffer = "", b""
def say(**message):
    os.write(4, json.dumps(message).encode() + bytes(1))
while chunk := os.read(3, 65536):
    buffer += chunk
    while bytes(1) in buffer:
        line, _, buffer = buffer.partition(bytes(1))
        ask = json.loads(line)
        result = dict(targetId="main", sessionId="s")
        if ask["method"] == "Runtime.evaluate":
            result = dict(result=dict(value=look(url)))
        say(id=ask["id"], result=result)
        if ask["method"] == "Page.navigate":
            url = ask["params"]["url"]
            for frame, status in (("main", 503 if "down" in url else 200), ("advert", 404)):
                say(method="Network.responseReceived", params=dict(
                    type="Document", frameId=frame, response=dict(status=status)))
            if "stuck" not in url:
                say(method="Page.loadEventFired")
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
    monkeypatch.setattr(module, "find_browsers", lambda: {"Chromium": str(fake)})
    monkeypatch.setattr(module, "OUTPUT_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    module.LOAD_LIMIT, module.SETTLE = 1, 0.1
    module.fake = str(fake)
    module.both = {"Obscura": str(fake), "Chromium": str(fake)}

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
    assert "Recovered 1 of 2 pages" in out
    assert "20.0 (1 of 5)" in out
    assert "### Chromium: KEEP" in out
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
    return {"browser": "Chromium", "host": "n", "before": "no_text", "after": "", "full": True, "chars": 900,
            "seconds": 5, "memory_mb": 300, **kw}


@pytest.mark.parametrize("change,opened,verdict", [
    ({}, 33, "KEEP"),
    ({}, 34, "DROP"),
    ({"seconds": 15.1}, 33, "DROP"),
    ({"memory_mb": 601}, 33, "DROP"),
])
def test_every_part_of_the_pass_mark_is_needed(script, change, opened, verdict):
    assert f"### Chromium: {verdict}" in script.summary([_result(**change)], opened)


def test_time_is_measured(script):
    page, seconds, *_ = script.render("Chromium", script.fake, "https://n.test/good")
    assert "harbour" in page["html"]
    assert seconds >= 0.5


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="memory is read from Linux's /proc")
def test_memory_is_measured(script):
    _, _, memory, _ = script.render("Chromium", script.fake, "https://n.test/good")
    assert memory > 40


def test_a_hung_browser_is_stopped_with_its_helpers(script):
    started = time.monotonic()
    page, *_ = script.render("Chromium", script.fake, "https://n.test/hang", limit=1)
    assert page == {}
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


def test_a_page_that_never_finishes_loading_is_still_read(script):
    story = {"url": "https://n.test/good-stuck", "host": "n.test", "reason": "timeout"}
    got = script.try_story("Chromium", script.fake, story)
    assert (got["full"], got["finished"]) == (True, False)


def test_what_each_page_showed_is_kept(script, tmp_path, capsys):
    _record(tmp_path, "1", ("down", "server"))
    assert script.run() == 0
    out = capsys.readouterr().out
    # The site's own status, not that of a frame inside the page.
    assert "status 503, finished loading, 5 characters on the page" in out
    assert "| Chromium | server |" in out
    kept = list((tmp_path / "logs").glob("browser-pages-*/n.test-chromium.html"))
    assert "Watch" in kept[0].read_text()


def test_a_browser_that_never_starts_is_not_a_result(script, tmp_path, capsys):
    _record(tmp_path, "1", ("crash", "no_text"))
    assert script.run() == 1
    assert "not a result" in capsys.readouterr().err
    assert not list((tmp_path / "logs").glob("browser-*.json"))


def test_both_browsers_get_the_same_pages_and_their_own_verdict(
        script, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(script, "find_browsers", lambda: script.both)
    _record(tmp_path, "1", ("good-chromium-only", "no_text"), ("bad", "no_text"))
    assert script.run() == 0
    out = capsys.readouterr().out
    assert "### Obscura: DROP" in out and "### Chromium: KEEP" in out
    assert "| Obscura | no_text |" in out and "| Chromium | full |" in out


def test_a_browser_that_fails_everywhere_gets_no_verdict(script):
    broken = _result(browser="Obscura", full=False, after=script.FAILED)
    out = script.summary([broken, _result()], 10)
    assert "### Obscura: no result" in out and "### Chromium: KEEP" in out


def test_obscura_uses_our_name_and_blocks_trackers(script):
    command = script.command_for("Obscura", "obscura", "https://n.test/a", "p")
    assert command[command.index("--user-agent") + 1].startswith("BiteSIze")
    assert "--stealth" in command


def _archive():
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        info = tarfile.TarInfo("obscura")
        info.size = 5
        tar.addfile(info, io.BytesIO(b"hello"))
    return data.getvalue()


def test_only_the_checked_download_is_installed(script, monkeypatch):
    archive = _archive()
    monkeypatch.setattr(script.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(script, "download", lambda url: archive)
    with pytest.raises(SystemExit, match="Not installed"):
        script.get_obscura()
    assert not script.obscura_path().exists()

    good = {"aarch64": hashlib.sha256(archive).hexdigest()}
    monkeypatch.setattr(script, "OBSCURA_SHA256", good)
    script.get_obscura()
    assert script.obscura_path().read_bytes() == b"hello"
    assert script.obscura_path().stat().st_mode & 0o100


def test_a_browser_that_does_not_start_is_left_out(script, tmp_path, monkeypatch, capsys):
    real = importlib.util.spec_from_file_location("fresh", script.__file__)
    module = importlib.util.module_from_spec(real)
    real.loader.exec_module(module)
    monkeypatch.setattr(module, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(module.shutil, "which", lambda name: script.fake)
    broken = module.obscura_path()
    broken.parent.mkdir(parents=True)
    broken.write_text("#!/bin/sh\necho needs a newer system >&2\nexit 1\n")
    broken.chmod(0o755)
    assert module.find_browsers() == {"Chromium": script.fake}
    assert "needs a newer system" in capsys.readouterr().err
