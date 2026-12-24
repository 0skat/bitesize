# How often do Brave results open as full articles?

**Date:** 24 December 2026
**Where:** the Raspberry Pi, on its own connection, with the live Brave key
**Tool:** `scripts/brave-fulltext.py --context` (5 sections, 90 stories, each opened once)

## Result

| | Stories | Share |
|---|---:|---:|
| Full article from the publisher's page | 66/90 | 73% |
| Readable once Brave's text fills the gaps | 86/90 | 96% |

The second row counts excerpts of at least 600 characters. Brave held one for 20 of the 24 stories that did not open. It is worked out from the same run: the script asked Brave about each failure with the same call the reader now makes. An excerpt is the passages Brave chose, so it is never counted, stored or shown as a full article.

Opening a page took a median of 0.7 seconds, and 23.5 at worst. Two of the 66 full articles are marked as paid by their publisher and may be cut short.

## Why the other 24 did not open

| Reason | Stories | Where |
|---|---:|---|
| Refused, 403 | 16 | AP 7, Axios 3, six others with 1 each |
| Refused, 401 | 3 | Reuters 3 |
| No article text on the page | 3 | Chron, ESPN, MSN |
| Site error, 503 | 1 | Nature |
| Timed out | 1 | Visual Capitalist |

19 of 24 are publishers refusing automated requests. AP, Axios and Reuters never opened, 13 stories between them.

## Decisions

- **Use Brave's text in the reader, not only in books.** When a page does not give a full article and `brave_context_enabled` is on, opening the story asks Brave once and keeps the answer. It costs half a cent per such story. At this rate that is about 27 in every 100 opened, or 13 cents.
- **Do not pretend to be a browser.** The refusals are a choice by the publisher. Changing the User-Agent to get past them would be a disguise.
- **Do not exclude publishers.** AP and Reuters fail every time on their own pages, but the run does not justify dropping them while Brave can supply most of the text.
- **Leave the slow and failing pages alone.** One of each is not a pattern.

## For the browser test ([issue 9](https://github.com/0skat/bitesize/issues/9))

A headless browser can only be expected to help where a page arrives without its article: 3 of 90 here. The refusals are out of scope for it, for the reason above.
