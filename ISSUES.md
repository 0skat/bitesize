# Issues

Open problems seen in the running app. Planned work is tracked in [GitHub issues](https://github.com/0skat/bitesize/issues). Close an item here when it is no longer true.

## Articles arrived as a stub plus a link out of the book — improved

Brave's news endpoint returns a headline, a URL and a few snippets, never a
body: measured against the live key, a median of 471 characters and a maximum
of 1,056. So under `brave_mode=primary` any article whose own page refused our
fetch reached the EPUB as that snippet collage plus a "read full article" link,
which defeats the point of an offline book. The first Brave-primary issue had 5
of 19 articles under 600 characters.

Two causes, both measured:

- The archive-mirror fallback had stopped working — 1 success in 35 attempts
  (archive.is 0/9, 1ft.io 0/9, removepaywall 0/8, archive.org 1/9). Now off by
  default behind `paywall_mirrors_enabled`.
- Several of the failing publishers are free to read but block an unknown
  fetcher at their CDN, so there was no fallback that could reach them.

Fixed by adding Brave's LLM Context endpoint as a body fallback
(`brave_context_enabled`, off by default). Live on the Pi it improved 8 of 12
stored stubs — AP 468 -> 4680, The Hill 335 -> 4616, El País 86 -> 2180 — while
correctly declining to touch bodies we already extract well.

The reader now uses the same fallback, and asks once per story. Measured on the
Pi over 90 stories, 73% open in full and Brave has text for most of the rest,
96% readable in all
([measurement](docs/research/2026-12-24-brave-full-text.md)). AP, Axios and
Reuters refuse every direct request.

Still open: Bloomberg (363 -> 375) and the Washington Post (470 -> 443) gain
essentially nothing, because Brave's index holds only what those publishers
serve publicly. Those stories still carry a link. The text Brave returns is
relevance-scored chunks, so it is a long excerpt rather than a verbatim
article.

## RSS dates were shifted by the UTC offset — fixed

`feed.fetch_feed` read feedparser's UTC time as local time, so every RSS story's age was wrong by the machine's UTC offset. `max_article_age_days` cut at the wrong moment by the same amount. Brave dates were always right. Fixed in `feed._entry_timestamp`, which also uses an entry's updated date when it has no published one.

## The same stories were offered every morning — fixed

**Expected:** a new pool is a new set of candidates.
**Actual:** measured over seven pools (2–6 November 2026), nine URLs appeared in **all seven** — six consecutive Import AI issues and `modernfarmer.com/2026/04/sheep-regeneration/`, an April article still scoring in the seventies in November. Reuse by section: Opinion 3.39×, Agriculture 2.41×, every other section about 1.1–1.3×.

Three compounding causes:

1. `feed.dedupe_articles` kept `seen_urls` as a local, so it deduped **within** a run only. Anything still in a feed was a fresh candidate the next day.
2. `feed.fetch_feed` computed `published_ts` and then stored `published = dt.strftime("%H:%M")`. Every date in the pool was time-of-day, so nothing downstream could judge an article's age.
3. `prefilter_min_per_section = 4` demanded four Agriculture slots a day from two feeds that serve twelve articles, six of them over three months old.

**Fixed** by `feed.filter_by_age` (`max_article_age_days`, unknown dates kept) and `seen.py` (`seen_memory_days`), both applied before the title screen so they also save screening tokens. A measured 3-day window takes Agriculture 12→ 6 and Opinion 48→ 23 and costs every other section at most one article. `seen.py` is a table of its own rather than a query over `pool_articles`, because pools are pruned and reading history from rows that get deleted would resurrect old stories on the next prune.

Both default to 0, which is upstream behaviour. A story suppressed by mistake comes back with `seen.forget(url)`.

**Still open:** small sections are now thinner by design. Agriculture has six fresh articles on a good day, which is below its own floor — see the Brave Search source in [ROADMAP.md](ROADMAP.md).

## Antigravity flakes during the daily run

**Expected:** Filter, summaries, and covers come back from `agy`.  
**Actual:** Recent morning logs show `Antigravity exited 1` and `status 'ERROR'`. Articles are still kept (fallback scores). Some section covers and the global cover fall back to the non-AI layout.

Seen on 29–30 August 2026 in `output/logs/digest-stdout.log`. Hypothesis: timeout or model error on large batches, not a missing CLI (later calls in the same run succeed).

## AP News feed is dead

**Expected:** The World “AP News” source contributes headlines.  
**Actual:** `https://apnews.com/hub/apf-topnews?format=rss` yields zero articles. It previously logged `403 Forbidden`; as of 19 October 2026 it fails earlier, in the parser — `not well-formed (invalid token)` — so the URL is serving something that is not RSS at all.

**Now disabled in the dashboard** rather than left enabled to fail every morning. The other World feeds are unaffected. Re-enabling needs a current AP feed URL; the `apf-topnews` hub no longer appears to be one.

## Paywall mirrors almost never help

**Expected:** When the direct article fetch is thin, archive.is → 1ft.io → archive.org → removepaywall.com recover the text.  
**Actual:** Daily stats show archive.is, 1ft.io, and removepaywall at ~0%. archive.org sometimes recovers a batch (about 14/18 on 30 August). Overall full-text rate is still high because most articles succeed on the first request.

## Boolean settings rendered as text boxes and flipped on save — fixed

**Expected:** every boolean setting is a checkbox, and saving the Settings form preserves it.

**Actual:** `BOOL_KEYS` in the dashboard script was a hand-maintained list that had drifted — `books_delivery_enabled` was missing, and so were `ai_covers_enabled` and `balance_sections` when they were added. Those rendered as text fields, and the saved string went through `_encode_value(value, "bool")`, which did `"1" if value else "0"`. The string `"false"` is non-empty and therefore truthy, so **saving the form turned all three ON**. For `ai_covers_enabled` that silently restored seven AI calls per run.

**Fixed** on both sides: the dashboard now decides from the value's type (`typeof value === "boolean"`), so it cannot drift again, and `_encode_value` parses falsey strings (`""`, `"0"`, `"false"`, `"no"`, `"off"`, `"none"`, `"null"`). `GROUP_LABELS` gained the missing `books` label. Two tests assert no group and no boolean can drift out of the dashboard again.

No settings were actually corrupted — the form had not been saved since those settings were added.

## Dashboard reads have no token — fixed by setting a password

**Expected:** On a shared machine, or behind a tunnel, settings are not readable by anything that can reach the port.

**Actual:** With no password set, `GET /api/settings`, `/api/sources`, `/api/issues` and `/api/pools` are open; only writes need the Bearer token. The SMTP password and the Brave API key are masked on GET, but everything else is plaintext.

**Fixed** for anyone who runs `./run.sh set-password`: with a password set the dashboard fails closed on every `/api/` route, reads included, accepting a session cookie or the bearer token. Static files stay open so the login page loads. The open-read model remains the default because it is still correct for a single-user machine on loopback.

This mattered more than it looked: `tailscale serve` forwards from the tailnet to `127.0.0.1`, so "local means trusted" would have exposed settings to the whole tailnet. See SECURITY.md.

## Work is not on `main`, and there is no remote

**Expected:** The running digest is the published default branch.  
**Actual:** Useful work is on `main` at [github.com/victor-salles/bitesize](https://github.com/victor-salles/bitesize). Local feature worktrees may still exist; they are not the published default.

## Relevance scores pile up in the same edition

**Expected:** Stories in one digest have a useful spread, so “top stories” are actually the most important ones.  
**Actual (30 Aug 2026):** The most common on-page scores were **7.8, 7.0, and 6.2** — the old length-bucket fallback (78 / 70 / 62) when AI omitted scores or batches failed. That was not the model rating everything equal.

**Belief now:** The August pile was fallback clustering, not proof the AI cannot discriminate. Continuous fallback (capped below 70), tie-spread, and batch-comparative prompting already landed. Task 3 added `relevance_source` (`ai` vs `fallback`) so cover/top picks prefer real AI scores, plus one listwise title-rank pass per batch when AI scores are still too clustered (`unique/n < 0.35`).

**Still open:** Next morning digest should confirm the fallback layer no longer walls at 7.8; listwise un-clustering needs the same real-world check.

**Note:** listwise un-clustering is now skipped entirely when `user_interests` is set. Under interest scoring, clustered scores are real signal — a batch of twenty off-topic stories *should* all score low — and re-spreading them across the batch min/max would lift off-topic stories back over `min_keep_score`. The real-world check above therefore only applies to runs with no interests configured.

## README documents a "Jev triage" feature that is not in the code

**Expected:** README's Features list and its "Optional phases → Jev" section describe ad/relevance triage driven by "compiled relevance from your ranked themes", a `jev_triage_enabled` setting, a `jev_min_keep` threshold, a TypeSafe / Vercel AI Gateway key, a Jev dashboard tab, and runs logged under `output/jev/`.

**Actual:** There is no `jev` anywhere in the tree — no module, no settings key, no dashboard tab, no tests. `grep -ri jev --include='*.py'` returns nothing, and `SETTINGS_DEFAULTS` has no such keys.

Introduced by the README rewrite (PR #21). The described keep-threshold overlaps with `min_keep_score`, which does exist. Either the section should be removed or the feature should be built; until then a new operator will look for settings that are not there.

## Dashboard has no `claude` backend picker

**Expected:** Choosing an AI backend in Settings offers the backends `ai.py` actually routes to.

**Actual:** The Settings page renders every setting generically from `/api/settings`, so `ai_backend` is a free-text box. It works — typing `claude` selects the new backend — but nothing tells you which values are valid, and a typo silently falls through to the Gemini backend (`ai.py` uses `else`, not a match on `gemini`).

Same root cause as the books-toggle issue: the dashboard has no per-key widget map beyond `BOOL_KEYS`.

## `_extract_json` prefers arrays over objects

**Expected:** `gemini._extract_json` recovers JSON of either shape from a model response.

**Actual:** When the direct `json.loads` fails, the regex fallback tries `\[[\s\S]*\]` **before** `\{[\s\S]*\}`. For the section- and global-cover prompts, which ask for an object containing a `top_stories` array, that returns the inner array and the caller rejects it with `Expected dict, got list` — every cover silently falls back to the non-AI layout.

Only reachable when the direct parse fails, i.e. when the model wraps its reply in a markdown fence. The Claude backend strips a wrapping fence before returning (`claude_backend._strip_code_fence`) so the direct parse wins; the docstring claims fence tolerance that the function does not actually implement. A backend-agnostic fix would try the object pattern first, or strip fences inside `_extract_json`.

## The daily run stalls when the Mac sleeps

**Expected:** The 07:45 LaunchAgent produces a finished EPUB each morning.

**Actual (20 October 2026):** The job started at ~06:57, the Mac went into Deep Idle sleep mid-run, and the process sat at 0% CPU for roughly 100 minutes with its network calls failing — one `Claude call timed out (180s)` in the log. `pmset -g log` shows `Wake from Deep Idle ... due to ... UserActivity` at 08:40:05, which is when the run resumed. Wall-clock elapsed time is therefore misleading: a run that looks like it has hung for two hours may just be parked.

The AI backend itself was fine throughout — a trivial `claude -p` probe during the stall returned in 2.4s, so this is not throttling or a usage limit.

**Partly fixed:** the LaunchAgent now runs under `caffeinate -i`, which holds off idle sleep once the job has started. That does **not** wake a Mac that is already asleep at 07:45. `launchd` will run a missed `StartCalendarInterval` job when the machine next wakes, so the digest still arrives — just late, and tied to when someone opens the laptop.

**Still open:** waking the machine needs `sudo pmset repeat wakeorpoweron MTWRFSU 07:40:00`, which the install script prints but cannot run for you. On a desktop that never sleeps, none of this applies.

**Way out (6 November 2026):** run it on an always-on Linux box instead. `scripts/move-to-pi.sh` moves the install to a Raspberry Pi, where `bitesize-digest.timer` fires at 07:45 with `Persistent=true` and nothing sleeps mid-run. Stays open for anyone still running on a laptop.

## requirements.txt did not pin the lxml.html.clean shim

**Expected:** `pip install -r requirements.txt` gives a working environment.

**Actual (28 October 2026):** Importing `feed.py` — so `main.py`, `dashboard.py`, and anything touching `preview.py` — died with `ImportError: lxml.html.clean module is now a separate project lxml_html_clean`. `justext`, pulled in by `trafilatura`, still does `from lxml.html.clean import Cleaner`, and lxml removed that module in 5.2. Neither package declares the replacement, and `lxml>=5.0` happily resolves to 6.x.

Reproduced in a clean venv with only `lxml>=5.0` and `trafilatura>=1.6`: the import fails, and `pip install lxml_html_clean>=0.4` fixes it. **Fixed** by pinning it in `requirements.txt`.

The local `.venv` was unaffected — it had the shim installed incidentally, with nothing declaring it — so the gap only showed up when the dashboard was run under a different interpreter. A fresh clone would have hit it on day one.

## Reuters cannot be fetched at all

**Expected:** Reuters can be added as a source like any other outlet.

**Actual (2 November 2026):** Every route fails. All Reuters RSS endpoints return zero entries — the legacy `feeds.reuters.com/reuters/topNews`, the Arc patterns under `reuters.com/arc/outboundfeeds/rss/`, and `reutersagency.com/feed/`. `reuters.com` itself answers **HTTP 401** to the project fetcher, so even a known article URL yields nothing. Google News and Bing proxies do return Reuters headlines, but only as opaque redirects (`news.google.com/rss/articles/CBMi…`, `bing.com/news/apiclick.aspx`) whose pages extract to **0 characters** — they are JavaScript interstitials.

Adding any of them would cost a fetch per story every morning and contribute nothing, since `filter_headline_only` drops bodyless articles by design.

Verified working wire-service substitutes, each returning real article text: Guardian World (6,130 chars), Deutsche Welle (2,817), France 24 (2,061), CNBC World (1,701). Sky News returns entries but extracts to 0. Guardian World and Deutsche Welle are in the World section.

## Brave sometimes returns a section page instead of a story

Seen on 25 December 2026: an NPR result was the Politics section page, so it
opened as a "full article" made of unrelated summaries. Found by chance; how often it
happens has not been measured.

## Closed here on purpose (do not re-open from old plans)

These were open in `docs/superpowers/plans/2026-05-26-open-source-security-readiness.md`. The code has moved on:

- Gmail/Calendar are wired into `main.py` (flags still off — that is a roadmap item, not a bug).
- Dashboard writes send `Authorization: Bearer`.
- `dashboard.py` calls `load_env()` on import and always has a write token.
- Partial AI batch JSON no longer drops missing article ids.
- Google OAuth uses combined scopes; calendar “today” uses local time.
- `--dangerously-skip-permissions` is not in the current Antigravity backend.

Also closed:

- **The title screen starving a section.** `prefilter_min_per_section` reserves slots for every section's best headlines, so `min_section_stories` has something to rescue. México, absent from the 21 October balanced issue, now appears; all ten sections do. Regression pinned by `test_screen_starves_a_weak_section_without_the_floor`.
