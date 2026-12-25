#!/usr/bin/env python3
"""Would a real browser recover the pages a plain download cannot read?

Measured in December 2026, and the answer was no:
docs/research/2026-12-25-browser-full-text.md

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

The page is read as it stands once it has loaded, or when its time is up. One
stuck advert or tracker must not cost us an article that is already on screen.
Text inside web components (shadow DOM) is included.

Pages that refused us or asked for a subscription are not tried: a browser
would be a way around the publisher's answer, not a better reader. Obscura runs
under BiteSIze's own name. Its stealth mode is on because
that is what blocks trackers and ads. The download is the standard build, without
the part that imitates Chrome's secure connection.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import platform
import re
import select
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
from bs4 import BeautifulSoup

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
LOAD_LIMIT = 25          # seconds a page may load before it is read as it is
SETTLE = 4               # seconds after loading, for text that arrives late
PAGE_LIMIT = 60          # seconds before the browser itself is given up on
FAILED = "browser failed"
# Run inside the page. Returns what is on screen as HTML, with the text of web
# components in place. `--dump-dom` and `outerHTML` both leave that text out.
READ_PAGE = r"""(() => {
  const esc = t => t.replace(/&/g, '&amp;').replace(/</g, '&lt;');
  const kids = n => [...n.childNodes].map(walk).join('');
  const walk = n => {
    if (n.nodeType === 3) return esc(n.data);
    if (n.nodeType !== 1) return '';
    const tag = n.tagName.toLowerCase();
    if (tag === 'style' || tag === 'template') return '';
    if (tag === 'slot') {
      const given = n.assignedNodes();
      return given.length ? given.map(walk).join('') : kids(n);
    }
    const attrs = [...n.attributes].map(
      a => ` ${a.name}="${a.value.replace(/&/g, '&amp;').replace(/"/g, '&quot;')}"`).join('');
    let inside;
    if (tag === 'script') inside = n.type === 'application/ld+json' ? n.textContent : '';
    else inside = kids(n.shadowRoot || n);
    return `<${tag}${attrs}>${inside}</${tag}>`;
  };
  const root = document.documentElement;
  return JSON.stringify({
    title: document.title, address: location.href,
    finished: document.readyState === 'complete', html: root ? walk(root) : '',
  });
})()"""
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
            path, "--user-agent", get_settings().user_agent,
            "--stealth",        # blocks trackers and ads, in this build too
            "fetch", url, "--quiet", "--timeout", "45",
            # A fixed wait. The default returns before text that arrives late.
            "--wait", str(SETTLE), "--eval", READ_PAGE,
        ]
    command = [
        path, "--headless", "--disable-gpu", "--mute-audio", "--no-first-run",
        "--disable-extensions", "--disable-background-networking",
        "--blink-settings=imagesEnabled=false",
        f"--user-data-dir={profile}", "--remote-debugging-pipe", "about:blank",
    ]
    if os.geteuid() == 0:
        command.insert(1, "--no-sandbox")      # Chromium refuses root otherwise
    return command


# Obscura gives up on the whole page when a script never arrives, unless its own
# limits for scripts are shorter than its limit for the page.
OBSCURA_LIMITS = {"OBSCURA_SCRIPT_DEADLINE_MS": "15000", "OBSCURA_FETCH_TIMEOUT_MS": "8000"}


class Pipe:
    """Chromium's debugging protocol over two pipes, so no port is opened."""

    def __init__(self) -> None:
        their_in, self._out = os.pipe()
        self._in, their_out = os.pipe()
        # Chromium expects its ends as 3 and 4. Moved clear of those first, so
        # that putting one in place cannot overwrite the other.
        self._theirs = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
                        for fd in (their_in, their_out)]
        os.close(their_in)
        os.close(their_out)
        self._buffer = b""
        self._count = 0
        self.seen: list[dict] = []

    def in_child(self) -> None:
        os.dup2(self._theirs[0], 3)
        os.dup2(self._theirs[1], 4)

    def close_theirs(self) -> None:
        for fd in self._theirs:
            os.close(fd)

    def close(self) -> None:
        os.close(self._in)
        os.close(self._out)

    def _next(self, until: float) -> dict | None:
        while b"\0" not in self._buffer:
            left = until - time.monotonic()
            if left <= 0 or not select.select([self._in], [], [], left)[0]:
                return None
            chunk = os.read(self._in, 1 << 16)
            if not chunk:
                raise EOFError("the browser stopped")
            self._buffer += chunk
        message, _, self._buffer = self._buffer.partition(b"\0")
        return json.loads(message)

    def listen(self, until: float, stop: str = "") -> None:
        """Collect events until the time given, or until one named `stop`."""
        while message := self._next(until):
            self.seen.append(message)
            if stop and message.get("method") == stop:
                return

    def call(self, method: str, until: float, session: str | None = None, **params) -> dict:
        self._count += 1
        message = {"id": self._count, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        os.write(self._out, json.dumps(message).encode() + b"\0")
        while reply := self._next(until):
            if reply.get("id") == self._count:
                if "error" in reply:
                    raise OSError(f"{method}: {reply['error'].get('message')}")
                return reply["result"]
            self.seen.append(reply)
        raise TimeoutError(f"no answer to {method}")


def read_with_chromium(pipe: Pipe, url: str, until: float) -> dict:
    target = pipe.call("Target.createTarget", until, url="about:blank")["targetId"]
    session = pipe.call("Target.attachToTarget", until, targetId=target, flatten=True)["sessionId"]
    pipe.call("Page.enable", until, session)
    pipe.call("Network.enable", until, session)
    pipe.seen.clear()
    loading = min(until, time.monotonic() + LOAD_LIMIT)
    try:
        error = pipe.call("Page.navigate", loading, session, url=url).get("errorText")
        if error:
            raise OSError(error)
        if not any(e.get("method") == "Page.loadEventFired" for e in pipe.seen):
            pipe.listen(loading, stop="Page.loadEventFired")
    except TimeoutError:
        pass                                      # read whatever there is
    pipe.listen(min(until, time.monotonic() + SETTLE))
    read = pipe.call("Runtime.evaluate", until, session,
                     expression=READ_PAGE, returnByValue=True)
    page = json.loads(read["result"]["value"])
    # The main frame has the target's id. Its last answer is the page we read.
    answers = [e["params"]["response"]["status"] for e in pipe.seen
               if e.get("method") == "Network.responseReceived"
               and e["params"].get("type") == "Document"
               and e["params"].get("frameId") == target]
    return {**page, "http_status": answers[-1] if answers else None}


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
) -> tuple[dict, float, float, str]:
    """(what the page showed, seconds, peak memory in MB, error text)."""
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
        pipe = Pipe() if name == "Chromium" else None
        process = subprocess.Popen(
            command_for(name, path, url, profile),
            stdout=subprocess.PIPE, stderr=errors, start_new_session=True,
            env={**os.environ, **OBSCURA_LIMITS},
            # Python's own files are closed on exec, so this passes only the pipe.
            close_fds=pipe is None, preexec_fn=pipe.in_child if pipe else None)
        if pipe:
            pipe.close_theirs()
        watcher = threading.Thread(target=watch, args=(process.pid,), daemon=True)
        watcher.start()
        page: dict = {}
        problem = ""
        try:
            if pipe:
                page = read_with_chromium(pipe, url, started + limit)
            else:
                page = json.loads(process.communicate(timeout=limit)[0])
        except (subprocess.TimeoutExpired, EOFError, OSError, ValueError, KeyError) as exc:
            problem = f"{type(exc).__name__}: {exc}"[:200]
        finally:
            took = time.monotonic() - started
            try:
                os.killpg(process.pid, signal.SIGKILL)   # and any helpers
            except ProcessLookupError:
                pass
            process.communicate()
            if pipe:
                pipe.close()
            done.set()
            watcher.join()
        errors.seek(0)
        said = errors.read().decode(errors="replace").strip()[-300:]
    # Chromium logs a lot that has nothing to do with the page.
    return page, took, peak, problem if pipe else said or problem


def try_story(name: str, path: str, story: dict, keep: Path | None = None) -> dict:
    page, seconds, memory, said = render(name, path, story["url"])
    raw = page.get("html", "").encode()
    status = page.get("http_status")
    text = paywall._extract_text(raw) if raw else ""
    full = len(text) >= articles.FULL_MIN_CHARS or page_check.is_whole(raw, text)
    if full:
        after = ""
    elif status and status >= 400:
        after = page_check.reason_for_status(status)
    elif raw:
        after = page_check.reason_for_page(raw, text)
    else:
        after = page_check.TIMEOUT if seconds >= PAGE_LIMIT else FAILED
    soup = BeautifulSoup(raw, "lxml")
    for script in soup("script"):
        script.decompose()
    shown = " ".join(soup.get_text(" ").split())
    if raw and keep:
        keep.mkdir(parents=True, exist_ok=True)
        file = re.sub(r"[^a-z0-9.]+", "-", f"{story['host']}-{name}".lower())
        (keep / f"{file}.html").write_bytes(raw)
    return {
        "browser": name,
        "host": story["host"], "url": story["url"], "before": story["reason"],
        "full": full, "chars": len(text), "after": after,
        "seconds": round(seconds, 1), "memory_mb": round(memory),
        "http_status": status, "finished": page.get("finished"),
        "title": page.get("title", ""), "shown_chars": len(shown),
        "starts": (text if full else shown)[:200],
        "error": "" if raw else said,
    }


def what_was_shown(results: list[dict]) -> str:
    """One entry per page, enough to tell why it did or did not count."""
    lines = ["### What each page showed", ""]
    for r in results:
        lines.append(f"- **{r['host']}, {r['browser']}:** " + (
            f"error: {r['error'] or 'none given'}" if r["error"] or not r["shown_chars"]
            else f"status {r['http_status'] or 'not given'}, "
                 f"{'finished loading' if r['finished'] else 'still loading'}, "
                 f"{r['shown_chars']} characters on the page, {r['chars']} read as article. "
                 f"Title: {r['title'][:80]!r}. Starts: {r['starts'][:160]!r}"))
    return "\n".join(lines)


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
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    pages = logs / f"browser-pages-{stamp}"
    results = [try_story(name, path, story, pages)
               for story in todo for name, path in browsers.items()]
    if all(r["after"] == FAILED for r in results):
        print(f"No browser ran, so this is not a result. {results[0]['error']}",
              file=sys.stderr)
        return 1

    out = logs / f"browser-fulltext-{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"\n{summary(results, len(stories))}\n\n{what_was_shown(results)}")
    print(f"\nDetails: {out}\nPages: {pages}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
