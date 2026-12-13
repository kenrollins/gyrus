---
id: journal-037-the-cursor-that-waited-for-something-it-was-told-to-skip
type: journal
title: "The cursor that waited for something it was told to skip"
date: 2026-12-13
visibility: public
tags: [ingest, thalamus, knowledge-tier, monitoring, review]
related:
  - adr/0007-thalamus-ingestion-boundary
  - design/ARCHITECTURE
one_line: "Knowledge ingest stood still from 2026-10-22 to 2026-12-13 because a batch made only of paused-lane items returned before the one line that advances the cursor, so every sweep re-pulled the same hundred items while the producer's dashboards stayed green."
principle: "A filter that can empty a batch must still account for the batch. Watch the consumer's progress, not the producer's health."
---

The year-end lab review (dmz `docs/reviews/YEAR-END-2026.md`) found that the
knowledge tier had taken in nothing from thalamus for seven weeks. thalamus
was fetching normally the whole time and every lane alert was quiet.

## A batch of nothing still has an end

`_ingest_batch` in `src/gyrus/ingest.py` pulls up to 100 items past the
cursor, drops items from paused lanes (`github`, `web`), and then extracts
what is left. The paused-lane design (`config.py`) is that those items are
skipped for good, and a mixed batch already behaved that way: its cursor
moved past everything, paused items included.

The all-paused case did not. After filtering, `if not items:` returned early,
above the only `UPDATE` of `ingest_state`. On 2026-10-22 the hundred items
after cursor 94430 were all `web`. Each six-hourly sweep pulled those same
hundred, discarded them, and reported a clean, empty run.

## The fix is two small moves

- An empty-after-filter batch now writes the cursor thalamus returned and
  reports `skipped_paused`. A pull that returns nothing at all still leaves
  the cursor and its timestamp alone.
- The `drain=True` loop stopped at any batch with `pulled == 0`, which would
  have halted a drain at the first all-paused batch. It now stops only when
  thalamus has nothing more.

Three tests in `tests/test_m1.py` cover it. Against the old code two of them
fail (measured 2026-12-13, `uv run --extra dev pytest -q tests`: 2 failed,
40 passed); with the fix, 42 pass.

## What moved, measured

Deployed 2026-12-13 about 21:35Z; the previous image is kept as
`gyrus:pre-ingest-fix-20261213`. Four manual single batches through
`POST /v1/ingest-thalamus`: three were all-paused and moved the cursor
94430 → 94735; the fourth pulled 41 items, selected 12, extracted 54 facts in
304 s, and left the cursor at 94977. Knowledge-tier rows went 21,731 → 21,785,
all 54 from `rss`.

## The scheduled pace cannot repay the debt

At deploy the cursor was about 20,500 items behind, 8,874 of them not paused.
The sweeper takes one batch of 100 every six hours, 400 ids a day; thalamus
takes in about 390 a day. Left alone, gyrus would stay roughly seven weeks
behind. A one-off drain was started the same evening, one batch at a time
(`~/gyrus-drain.sh` on xr7620, expected about 12 h of `lab/extract`). The
existing limits still apply to the backlog: at most 12 firehose items per
batch and a 0.60 relevance floor, so what does not make the cut is skipped
for good.

That mismatch is open. If intake grows, the sweep cadence or batch size has
to grow with it.

## Something now watches the consumer

`/metrics` exports `gyrus_ingest_cursor{source}` and
`gyrus_ingest_cursor_updated_timestamp_seconds{source}`. The lab's Prometheus
has `GyrusIngestStalled`: thalamus has an item more than 48 h newer than the
last cursor move. With the pre-fix timestamp the expression evaluates to
about 4.5 million seconds, so it would have fired in October.

Boundary: the rule sees a cursor that stops. It does not see a cursor that
moves but trails far behind; that needs a max-id metric thalamus does not
export yet.
