#!/usr/bin/env python3
"""Would a real browser recover the pages a plain download cannot read?

Takes the failures recorded by scripts/brave-fulltext.py, loads each in two
headless browsers, and checks for a full article the way the reader does. Then
prints recoveries, seconds and memory against a pass mark fixed beforehand.

- Chromium, as installed on the Pi: sudo apt install chromium
- Obscura, a much smaller browser: --get-obscura downloads one fixed version
  into output/tools/ and checks it. It needs 64-bit Raspberry Pi OS 12 or newer.
  https://github.com/h4ckf0r0day/obscura

Run it on the Raspberry Pi. It adds nothing to BiteSIze itself, needs no key,
costs nothing and stores nothing in the database.

    .venv/bin/python scripts/browser-fulltext.py --get-obscura   # first time
    .venv/bin/python scripts/browser-fulltext.py                 # every recorded run
    .venv/bin/python scripts/browser-fulltext.py FILE FILE       # only these runs

Pages that refused us or asked for a subscription are not tried: a browser
would be a way around the publisher's answer, not a better reader. Obscura runs
under BiteSIze's own name and follows robots.txt. Its stealth mode is on because
that is what blocks trackers and ads. The download is the standard build, without
the part that imitates Chrome's secure connection.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import median

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import articles  # noqa: E402
import page_check  # noqa: E402
import paywall  # noqa: E402
from config import OUTPUT_DIR, get_settings  # noqa: E402

# The pass mark. A browser needs all three, or it is dropped.
MIN_GAIN = 3.0           # more full articles per 100 stories opened
MAX_SECONDS = 15.0       # typical (median) time for one page
MAX_MEMORY_MB = 600      # most memory the browser held at once

WORTH_TRYING = {page_check.NO_TEXT, page_check.TIMEOUT, page_check.SERVER}
PAGE_LIMIT = 60          # seconds before a page is given up on
FAILED = "browser failed"
CHROMIUM_NAMES = ("chromium", "chromium-browser", "chromium-headless-shell", "google-chrome")


# One fixed version, so a run can be repeated and a changed file is refused.
OBSCURA = "0.2.9"
OBSCURA_SHA256 = {
    "aarch64": "ef709abd0ebe8f1c777c8bf6b143420a9469a4982e3426f3eb626adcf029a527",
    "x86_64": "c96b3997f6a9993b113d3f680d4c0799583dace51bc6329803b34d9ec9c71b25",
}


def obscura_path() -> Path:
    return OUTPUT_DIR / "tools" / f"obscura-{OBSCURA}" / "obscura"


def download(url: str) -> bytes:
    response = requests.get(url, timeout=60)
    response.raise_for_status()
    return response.content


def get_obscura() -> None:
    """Download the fixed version, check it, and unpack the one file we need."""
    machine = platform.machine()
    if machine not in OBSCURA_SHA256:
        raise SystemExit(f"Obscura has no Linux build for this computer ({machine}).")
    print(f"Downloading Obscura {OBSCURA}, about 70 MB…")
    archive = download("https://github.com/h4ckf0r0day/obscura/releases/download/"
                       f"v{OBSCURA}/obscura-{machine}-linux.tar.gz")
    if hashlib.sha256(archive).hexdigest() != OBSCURA_SHA256[machine]:
        raise SystemExit("The download is not the version that was checked. Not installed.")
    target = obscura_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name("obscura.partial")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        partial.write_bytes(tar.extractfile("obscura").read())
    partial.chmod(0o755)
    partial.replace(target)
    print(f"Installed {target}\n")


def find_browsers() -> dict[str, str]:
    """The browsers on this computer that start, by name."""
    found = {
        "Obscura": str(obscura_path()) if obscura_path().exists() else None,
        "Chromium": next(
            (path for name in CHROMIUM_NAMES if (path := shutil.which(name))), None),
    }
    working = {}
    for name, path in found.items():
        if not path:
            continue
        try:
            subprocess.run([path, "--version"], capture_output=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = getattr(exc, "stderr", None) or str(exc).encode()
            print(f"{name} is installed but does not start: "
                  f"{detail.decode(errors='replace').strip()[:300]}", file=sys.stderr)
            continue
        working[name] = path
    return working


def command_for(name: str, path: str, url: str, profile: str) -> list[str]:
    if name == "Obscura":
        return [
            path, "--user-agent", get_settings().user_agent, "--obey-robots",
            "--stealth",        # blocks trackers and ads, in this build too
            "fetch", url, "--dump", "html", "--quiet", "--timeout", "30",
            # A fixed wait. The default returns before text that arrives late.
            "--wait", "4",
        ]
    command = [
        path, "--headless", "--disable-gpu", "--mute-audio", "--no-first-run",
        "--disable-extensions", "--disable-background-networking",
        "--blink-settings=imagesEnabled=false",
        # Runs the page's timers ahead of the clock, so late text is there.
        "--virtual-time-budget=10000",
        f"--user-data-dir={profile}", "--dump-dom", url,
    ]
    if os.geteuid() == 0:
        command.insert(1, "--no-sandbox")      # Chromium refuses root otherwise
    return command


def load_runs(files: list[Path]) -> dict[str, dict]:
    """Every story in the runs, once each. The latest result for a URL counts."""
    stories: dict[str, dict] = {}
    for file in sorted(files, key=lambda f: f.name):
        for row in json.loads(file.read_text(encoding="utf-8")):
            stories[row["url"]] = row
    return stories


def _descendants(root: int) -> list[int]:
    parents = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            # The name sits in brackets and may itself contain spaces.
            parents[int(entry.name)] = int(stat.rsplit(")", 1)[1].split()[1])
    found = [root]
    for pid in found:
        found += [child for child, parent in parents.items() if parent == pid]
    return found


def memory_mb(root: int) -> float:
    """Memory held by a process and its children, shared code counted once."""
    own, shared = 0, 0
    for pid in _descendants(root):
        try:
            status = Path(f"/proc/{pid}/status").read_text()
        except OSError:
            continue
        kb = {k: int(v.split()[0]) for k, _, v in
              (line.partition(":") for line in status.splitlines()) if k.startswith("Rss")}
        own += kb.get("RssAnon", 0) + kb.get("RssShmem", 0)
        shared = max(shared, kb.get("RssFile", 0))
    return (own + shared) / 1024


def render(
    name: str, path: str, url: str, limit: float = PAGE_LIMIT
) -> tuple[bytes, float, float, str]:
    """(page after its scripts ran, seconds, peak memory in MB, error text)."""
    peak = 0.0
    done = threading.Event()

    def watch(pid: int) -> None:
        nonlocal peak
        while not done.is_set():
            peak = max(peak, memory_mb(pid))
            done.wait(0.1)

    with tempfile.TemporaryDirectory(
        ignore_cleanup_errors=True
    ) as profile, tempfile.TemporaryFile() as errors:
        started = time.monotonic()
        process = subprocess.Popen(
            command_for(name, path, url, profile),
            stdout=subprocess.PIPE, stderr=errors,
            start_new_session=True)
        watcher = threading.Thread(target=watch, args=(process.pid,), daemon=True)
        watcher.start()
        try:
            page, _ = process.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            page = b""
        finally:
            took = time.monotonic() - started
            try:
                os.killpg(process.pid, signal.SIGKILL)   # and any helpers
            except ProcessLookupError:
                pass
            process.communicate()
            done.set()
            watcher.join()
        errors.seek(0)
        said = errors.read().decode(errors="replace")
    return page, took, peak, said


def try_story(name: str, path: str, story: dict) -> dict:
    page, seconds, memory, said = render(name, path, story["url"])
    text = paywall._extract_text(page) if page else ""
    full = len(text) >= articles.FULL_MIN_CHARS
    if full:
        after = ""
    elif page:
        after = page_check.reason_for_page(page, text)
    elif "Blocked by robots.txt" in said:
        after = "robots.txt"
    else:
        after = page_check.TIMEOUT if seconds >= PAGE_LIMIT else FAILED
    return {
        "browser": name,
        "host": story["host"], "url": story["url"], "before": story["reason"],
        "full": full, "chars": len(text), "after": after,
        "seconds": round(seconds, 1), "memory_mb": round(memory),
        "error": "" if page else said.strip()[-300:],
    }


def verdict(results: list[dict], opened: int) -> tuple[str, list[str]]:
    """(KEEP or DROP, its row for each part of the pass mark)."""
    recovered = sum(r["full"] for r in results)
    gain = 100 * recovered / opened
    seconds = median(r["seconds"] for r in results)
    memory = max(r["memory_mb"] for r in results)
    checks = [
        ("More full articles per 100 opened", f"at least {MIN_GAIN:g}",
         f"{gain:.1f} ({recovered} of {opened})", gain >= MIN_GAIN),
        ("Typical seconds per page", f"at most {MAX_SECONDS:g}",
         f"{seconds:g}", seconds <= MAX_SECONDS),
        ("Peak memory, MB", f"at most {MAX_MEMORY_MB}",
         f"{memory}", memory <= MAX_MEMORY_MB),
    ]
    rows = [f"| {name} | {need} | {got} | {'yes' if ok else 'no'} |"
            for name, need, got, ok in checks]
    return ("KEEP" if all(ok for *_, ok in checks) else "DROP"), rows


def summary(results: list[dict], opened: int) -> str:
    lines = [f"## Browser full-text test, {datetime.now():%Y-%m-%d %H:%M}", ""]
    for browser in dict.fromkeys(r["browser"] for r in results):
        own = [r for r in results if r["browser"] == browser]
        if all(r["after"] == FAILED for r in own):
            lines += [f"### {browser}: no result", "", "It failed on every page.", ""]
            continue
        word, rows = verdict(own, opened)
        lines += [
            f"### {browser}: {word}",
            "",
            f"Recovered {sum(r['full'] for r in own)} of {len(own)} pages. "
            f"Slowest: {max(r['seconds'] for r in own)} seconds.",
            "",
            "| Pass mark | Needed | Measured | Pass |",
            "|---|---|---|---|",
            *rows,
            "",
        ]
    lines += [
        "| Publisher | Before | Browser | Result | Characters | Seconds | MB |",
        "|---|---|---|---|---:|---:|---:|",
        *(f"| {r['host']} | {r['before']} | {r['browser']} | "
          f"{'full' if r['full'] else r['after']} | "
          f"{r['chars']} | {r['seconds']} | {r['memory_mb']} |" for r in results),
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", type=Path, help="results of brave-fulltext.py")
    ap.add_argument("--get-obscura", action="store_true",
                    help="download the small browser first, if it is not there yet")
    args = ap.parse_args()

    logs = OUTPUT_DIR / "logs"
    files = args.files or list(logs.glob("brave-fulltext-*.json"))
    if not files:
        print("No recorded runs. Run scripts/brave-fulltext.py first.", file=sys.stderr)
        return 1
    if args.get_obscura and not obscura_path().exists():
        get_obscura()
    browsers = find_browsers()
    if not browsers:
        print("No browser to test. Use --get-obscura, or sudo apt install chromium.",
              file=sys.stderr)
        return 1
    for name in ("Obscura", "Chromium"):
        if name not in browsers:
            print(f"Without {name}, which is not available here.")

    stories = load_runs(files)
    failed = [s for s in stories.values() if not s["full"]]
    todo = [s for s in failed if s["reason"] in WORTH_TRYING]
    skipped = Counter(s["reason"] for s in failed if s["reason"] not in WORTH_TRYING)
    print(f"{len(files)} run(s), {len(stories)} stories, {len(failed)} did not open.")
    if skipped:
        print("Not trying: " + ", ".join(f"{n} {why}" for why, n in skipped.most_common()))
    if not todo:
        print("Nothing left for a browser to try.")
        return 0

    print(f"Trying {len(todo)} in {' and '.join(browsers)}, one at a time…")
    # One at a time: that is how a small computer would have to run it.
    results = [try_story(name, path, story)
               for story in todo for name, path in browsers.items()]
    if all(r["after"] == FAILED for r in results):
        print(f"No browser ran, so this is not a result. {results[0]['error']}",
              file=sys.stderr)
        return 1

    out = logs / f"browser-fulltext-{datetime.now():%Y%m%d-%H%M%S}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"\n{summary(results, len(stories))}\n\nDetails: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
