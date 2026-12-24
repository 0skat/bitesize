# CLAUDE.md

Agent entrypoint for BiteSIze. Humans start at [README.md](README.md). Direction lives in [ROADMAP.md](ROADMAP.md). Known problems live in [ISSUES.md](ISSUES.md).

## Truth hierarchy

| Rank | Source | Use for |
|------|--------|---------|
| 1 | Code + `tests/` | What actually runs |
| 2 | `data/bitesize.db` | Live settings and RSS sources (gitignored) |
| 3 | This file | How to work here |
| 4 | [ISSUES.md](ISSUES.md) / [ROADMAP.md](ROADMAP.md) | Current problems and direction |
| 5 | [README.md](README.md) | Human setup |
| — | `docs/superpowers/plans/` | Historical plans — **check code before treating a finding as open** |

`.env` and `sources.json` are **seed only**. After the first migrate they are not the runtime source of truth.

## Before you change anything

1. Read [ISSUES.md](ISSUES.md) if the work is a bug or a flake.
2. Read [ROADMAP.md](ROADMAP.md) if the work is a feature.
3. Confirm the setting you care about in the dashboard or `data/bitesize.db`, not in `.env`.

## Commands

```bash
source .venv/bin/activate
pytest tests/ -v
python dashboard.py          # http://127.0.0.1:8765
python main.py --all         # full digest
python main.py --all --no-kindle --no-books
```

Write APIs on the dashboard need `Authorization: Bearer <token>`. Token is `DASHBOARD_TOKEN` or `data/dashboard.token` (auto-created). The UI field stores it in localStorage.

Two LaunchAgents, both installed by scripts and both optional:

- `scripts/install-daily-launchd.sh` → `com.bitesize.digest`, `caffeinate -i main.py --all --pool` at 07:45. Logs `output/logs/digest-stdout.log`.
- `scripts/install-dashboard-launchd.sh` → `com.bitesize.dashboard`, `dashboard.py` with `RunAtLoad` and `KeepAlive`. Logs `output/logs/dashboard-stdout.log`. A tunnel proxies to loopback, so the remote URL is dead whenever this is not listening. Never leave a hand-started dashboard and the agent both wanting port 8765.

On Linux (the Raspberry Pi), `scripts/install-linux-systemd.sh` installs the twins: `bitesize-dashboard.service` and `bitesize-digest.timer` (07:45, `Persistent=true`), same log paths. `scripts/move-to-pi.sh` moves an install from the Mac; `scripts/deploy-to-pi.sh` ships later code changes (tests on the Pi, rollback on failure). iCloud Books is macOS-only; there the dashboard serves EPUBs by name from `output/` (`epub_download.py`).

## Pipeline

`main.py` is the only orchestrator, and it runs in one of three modes:

- `--all` — the whole pipeline unattended (upstream behaviour).
- `--pool` — phase one only: `fetch_and_screen` → `pool.record_pool`. No downloads, no book.
- `--build` — phase two: `stories.saved_articles` (every pool; `--pool-id` for one) → `load_saved_bodies` → `process_articles` → `assemble_and_deliver`. A pooled build deliberately skips `_apply_interest_filter`; the human already curated.

`fetch_and_screen` and `assemble_and_deliver` are shared by all modes. Bodies come from `fetch_bodies` in `--all` and from the reader's store (`articles.py`) in `--build`; both set `body_status`. The daily LaunchAgent runs `--pool`, so nothing publishes until someone picks.

Full pipeline:

RSS (parallel) → dedupe → title screen → full text + paywall mirrors → AI filter/summarize/score → keep-list → section + global covers → EPUB → recorded to `issues` → Kindle SMTP → iCloud Books.

Every run's picks are stored by `issues.py` (`issues` / `issue_articles` in the same SQLite file). The dashboard's Issue tab excludes stories and calls `issues.rebuild_issue`, which rewrites the EPUB from stored rows — no AI, because summaries and scores are already there. Article `content` is stored in full for that reason; stored issues prune on `output_keep_issues`.

Gmail and Calendar inject extra sections when their integration flags are on. The daily LaunchAgent uses `--all`, so it honors those flags from the database and does not prompt.

AI calls go through `ai.py` (`claude` / `antigravity` / `gemini` / `ollama` — note the router falls through to Gemini on any unrecognised value). Prompts live in `gemini.py` plus the Gmail/Calendar processors. If the backend is down, the digest still writes: length-based relevance, no summaries.

Freshness is enforced twice before the screen, and both are off by default (0): `feed.filter_by_age` on `max_article_age_days` (a `published_ts` of 0 means unknown and is **kept** — several feeds publish no dates), and `seen.filter_seen` on `seen_memory_days`. `seen.py` owns its own table on purpose: pools are pruned, so deriving history from `pool_articles` would resurrect old stories on the next prune. Only pooled articles are recorded, in `run_pool` — a screened-out headline was never offered and may return.

`brave_news.py` is an optional second source, off unless `brave_enabled` and a key (`BRAVE_API_KEY` beats the `brave_api_key` setting). `brave_mode=primary` skips the RSS fetch entirely; `supplement` merges. It returns `fetch_feed`-shaped dicts so everything downstream is unchanged, and it never raises — every failure path returns `[]` and logs, because a paid API must not abort a run. `scripts/brave-probe.py` is the read-only way to see results.

Brave's **LLM Context** endpoint (`brave_news.context_text`, `CONTEXT_ENDPOINT`)
is a separate product from news search and is used only as a *body* fallback:
in `articles._brave_text` for the reader and `--build`, and in
`main._brave_context_backfill` for `--all`. It is queried by
headline and only a result whose URL is the same article is used, because
another publisher's text must never become this article's body. A result
replaces our own extraction only when it beats it by `brave_context_min_gain`,
which is what makes it safe on every host without an allowlist: measured, it
wins heavily where our fetch fails (AP 468 -> 4680, The Hill 335 -> 4616, El
País 86 -> 2180) and loses where it works (NPR 18031 -> 3464). The text is
relevance-scored chunks, so it is a long excerpt, not a verbatim article.
`./scripts/brave-probe.py --context` compares the two per article and writes
nothing. Off unless `brave_context_enabled`.

The archive mirrors in `paywall.py` are **off by default**
(`paywall_mirrors_enabled`): measured over a full run they rescued 1 article in
35 attempts while costing four extra requests per failed article. The code and
its stats stay so the number can be re-measured.

Relevance has two modes, and this matters before touching scoring. With `user_interests` empty it is upstream's batch-relative newsworthiness score, with a forced spread and a listwise re-rank for clustered batches. With `user_interests` set it is an absolute per-story fit score, and both the forced spread and the listwise re-rank are deliberately disabled (`gemini._relevance_rule`, `gemini._maybe_remap_clustered_batch`) — re-enabling either would break `min_keep_score`. The keep-list and the `output/` prune live in `main.py` (`_apply_interest_filter`, `_prune_old_issues`).

## Conventions

- **Single-user local tool.** Dashboard binds `127.0.0.1`. Do not expose the port; put a tunnel in front of it instead.
- **Two auth models, in `auth.py` and `dashboard.check_auth`.** No password: loopback is the boundary, reads open, writes need the bearer token. Password set: every `/api/` route needs a session cookie or the token, reads included, because `tailscale serve` proxies to loopback and makes remote requests look local. Static files stay open so the login page loads. Never widen `_OPEN_PATHS` without reading SECURITY.md.
- **Secrets stay off git:** `.env`, `data/` (holds the settings DB, the bearer token, the password hash and the cookie key), `token.json`, `credentials.json`, `output/`.
- **Tests first** for behavior changes. `pytest tests/ -v` is the gate.
- **Delivery is best-effort.** Kindle/Books failures must not abort EPUB write.
- **Stock Kindle has no JavaScript.** Internal links, covers, and reflowable HTML only. See `docs/research/2026-08-14-kindle-interactive-epub.md` before promising interactivity.
- **Safari Reader** — planned, not built. See [ROADMAP.md](ROADMAP.md) item 1 and `docs/research/2026-08-30-safari-reader-paywall.md`.
- **The topic vocabulary stays pt-BR.** `tags.TEMAS` is the canonical set and its keys are pt-BR; do not invent new topic labels. Rendering those keys for a reader is separate: `EPUB_LABELS[<lang>]["tema_*"]` holds display strings per language, and `en` / `es` now translate them. Add a display label, never a vocabulary entry.
- **`wordflow/`** is a separate experimental Next.js app. Do not treat it as part of the digest unless the task names it.
- **Published default is `main`.** `upstream` is `https://github.com/victor-salles/bitesize`; this fork's own work goes to `origin`. Keep fork changes additive and confined to small files so they rebase on upstream. Do not commit `.env`, `data/`, or `output/`.

## Put down

When a run, review, or fix changes what is true, update [ISSUES.md](ISSUES.md) or [ROADMAP.md](ROADMAP.md) in the same change. Do not grow this file with status.
