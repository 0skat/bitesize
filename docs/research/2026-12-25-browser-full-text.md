# Would a real browser open the stories that still fail?

**Dates:** 24 and 25 December 2026, both days counted together
**Where:** the Raspberry Pi, on its own connection
**Tool:** `scripts/browser-fulltext.py`, on the failures recorded by `scripts/brave-fulltext.py`
**Decision:** DROP, for both browsers

## Result

The pass mark was fixed before the first run. A browser needed all three.

| | Needed | Obscura 0.2.9 | Chromium |
|---|---|---:|---:|
| More full articles per 100 opened | at least 3 | 2.0 (3 of 152) | 2.0 (3 of 152) |
| Typical seconds per page | at most 15 | 20.75 | 5.75 |
| Peak memory, MB | at most 600 | 301 | 1079 |

A plain download opened 112 of the 152 stories (74%). Of the 40 it did not, 32 were refusals and 2 were paywalls. Those were not tried, because a browser would be a way around the publisher's answer. That left 6 pages:

| Publisher | Plain download | Obscura | Chromium |
|---|---|---|---|
| espn.com | no text | full | full |
| msn.com | no text | full | full |
| npr.org | timeout | full, see below | full, see below |
| nature.com | site error | the site's own 503 page | the site's own 503 page |
| nasdaq.com | timeout | timed out | connection error |
| washingtonpost.com | timeout | timed out | connection error |

The NPR address is its Politics section page, not a story, so the honest count is 2 articles in 152, or 1.3 per 100.

## Why this settles it

Most failures are publishers saying no, which is not a browser's to fix. Pages that need scripts to show their text were 2 in 152. Each browser also failed a second part of the pass mark: Obscura on time, Chromium on memory.

## Earlier runs

- **First run, 24 December: void.** The script threw a page away when one advert never loaded, and could not see text inside web components.
- **Second run, the same day:** 2 of 5 pages each, too close to settle.
- The pages it saved showed two faults in BiteSIze itself, fixed since: complete short stories were marked as previews, and live blogs could lose their entries.

## Notes

- Obscura ran with `--stealth`, which blocks trackers and ads, and without `--obey-robots`. Chromium ran with neither a blocker nor a robots.txt check.
- Memory shared between a browser's processes may be counted more than once, so Chromium's figure is an upper estimate.

## What happens instead

Pages that will not open keep the fallback already in the app: Brave's excerpt when `brave_context_enabled` is on, otherwise the preview, with the reason shown.

Worth another look only if `scripts/brave-fulltext.py` shows many more pages with `no_text`. Both scripts stay for that.
