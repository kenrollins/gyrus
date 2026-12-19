---
id: journal-038-the-page-key-that-came-back-rounded
type: journal
title: "The page key that came back rounded"
date: 2026-12-19
visibility: public
tags: [graph, projection, paging, memory, review]
related:
  - adr/0013-reflective-tier-as-projection
  - design/ARCHITECTURE
one_line: "The nightly graph sync paged on a timestamp it sent back to Postgres as a float; one night the float fell just below the stored value, the loop never ended, and the process took 175 GB before the kernel killed it."
principle: "A paging key must return to the database exactly as it left. A loop that pages must prove it advanced, or stop."
---

On 2026-12-18 at 05:20 UTC the kernel on the lab host killed the gyrus
process. It held 175 GB. Available memory on the host had fallen from 166 GiB
to 2 GiB in 39 minutes. The container restarted itself and nothing was lost,
because the graph is a projection (ADR-0013) and Postgres holds the record.

## What the loop did

The dream pass stamps every live memory with one `updated_at`. `graph.sync()`
runs straight after it and reads the changed memories in pages of 20,000,
keyed on `(extract(epoch from updated_at), id)`. That key was added in the
review of 2026-10-20 (C6) so that a stamp shared by more than one page would
still advance by id.

The key did not survive the round trip. `extract(epoch ...)` comes out of
Postgres as an exact decimal. The loop turned it into a Python float and sent
it back. A float cannot hold most microsecond timestamps exactly, so it lands
a hair to one side:

| The float lands | The next page | Result |
|---|---|---|
| just above the stored value | empty: every row of the stamp compares as "before" | the rows past the first page are left out of the graph, with no error |
| just below the stored value | full again, from the lowest id: every row compares as "after" | the loop never ends and keeps every page |

The log for 12-14 to 12-17 shows `synced=20000` each night, which is the first
row of the table. 12-18 was the second.

It needed more than 20,000 memories on one stamp. The first night on record
above that is 2026-12-14 (20,076), the night after the ingest backlog was
drained (journal-037).

## Confirming it without running it

Replaying the paging query four times against the live store, read-only,
returned 20,000 rows each time with the same last key. That was enough; the
loop was not run again to watch it grow.

## The fix

- The key is now `(updated_at, id)`, with the timestamp passed back as the
  value Postgres returned. `changed_rows()` holds the loop so it can be tested.
- A full page whose last key is not greater than the previous one raises. The
  loop cannot make a second lap on the same key, whatever the cause.
- The container has a memory ceiling of 8 GB (`docker-compose.yml`). Normal
  use is about 100 MB.
- Two tests: one stamp spanning several pages returns every row once and
  stops; a store that never advances raises.

Checked against the live store before the rebuild: 22,747 rows expected,
22,747 returned, all distinct, 0.1 s. After the rebuild a full sync wrote
22,747 memories and 51,782 mentions in 3.6 s.

## What stays open

The four short nights left about 2,000 memories out of the graph each time.
The sync after the fix read everything past the stored cursor, so they are in
now. No alert watches the projection: a sync that fails or stops short is a
log line. The host-wide effect was possible because most containers on that
host have no memory ceiling; that belongs to the platform, not to this repo.
