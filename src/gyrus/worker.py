"""Background extraction. Nothing on the agent's turn path waits for a model.

`sync_turn` must not block Pip, and consolidation must never run mid-turn
(non-negotiables #3/#4). So ingest writes the raw turn and drops the id on an
in-process queue; this worker does the slow part — an LLM call per window,
embeddings, dedupe — out of band.

Deliberately in-process rather than a broker: one service, one consumer, and
a queue that survives nothing. Durability comes from the DATABASE instead —
`episodic_turns.extracted_at IS NULL` is the real work list, so a restart
resumes by scanning, not by replaying a lost queue.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from . import db, extraction
from .config import settings

logger = logging.getLogger(__name__)

_queue: asyncio.Queue[int] | None = None
_tasks: list[asyncio.Task] = []


def enqueue(turn_id: int) -> None:
    if _queue is None:
        return
    try:
        _queue.put_nowait(turn_id)
    except asyncio.QueueFull:
        # Not a loss: the sweeper picks it up from extracted_at IS NULL.
        logger.warning("extraction queue full; turn %s deferred to sweep", turn_id)


async def _extract_turn(turn_id: int) -> None:
    # Review C1 (2026-10-20): the first DB round-trip used to sit OUTSIDE the
    # try, and the except branch itself wrote to the DB — two connection
    # resets would have ended both consumers silently (pending climbing,
    # nothing logged). Everything that can raise is inside now, and the
    # error-marking write is best-effort.
    pool = await db.get_pool()
    row = None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, session_id, user_text, assistant_text, messages, platform"
                " FROM episodic_turns WHERE id = $1 AND extracted_at IS NULL", turn_id)
            if row is None:
                return
            # Cron/scheduled output is never a memory: the golden-set probe showed
            # a scheduled job's own prompt extracted as "Ken prefers...". The live
            # path filters here; the backfill filters at the source query.
            if (row["platform"] or "").lower() == "cron":
                await conn.execute("UPDATE episodic_turns SET extracted_at = now(),"
                                   " extract_error = 'skipped: cron source' WHERE id = $1", turn_id)
                return
        messages = [{"role": "user", "content": row["user_text"] or ""},
                    {"role": "assistant", "content": row["assistant_text"] or ""}]
        facts = await extraction.extract_union(messages)
        async with pool.acquire() as conn:
            async with conn.transaction():
                written = await extraction.persist(
                    conn, facts, turn_id=row["id"], session_id=row["session_id"])
                await conn.execute(
                    "UPDATE episodic_turns SET extracted_at = now(), extract_error = NULL"
                    " WHERE id = $1", turn_id)
        logger.info("turn %s: %d facts extracted, %d new", turn_id, len(facts), written)
    except Exception as e:                                  # noqa: BLE001
        logger.exception("extraction failed for turn %s", turn_id)
        try:
            async with pool.acquire() as conn:
                # extracted_at stays NULL so the sweeper retries it.
                await conn.execute("UPDATE episodic_turns SET extract_error = $2 WHERE id = $1",
                                   turn_id, str(e)[:500])
        except Exception:                                   # noqa: BLE001
            logger.exception("could not record extraction error for turn %s", turn_id)


async def _consumer(name: str) -> None:
    assert _queue is not None
    while True:
        turn_id = await _queue.get()
        try:
            await _extract_turn(turn_id)
        except Exception:                                   # noqa: BLE001
            # Belt and braces: a consumer that dies takes half the extraction
            # capacity with it and nothing reports the loss.
            logger.exception("consumer %s: unhandled error on turn %s", name, turn_id)
        finally:
            _queue.task_done()


async def _sweeper(interval_s: int = 300) -> None:
    """Catch turns the queue never got: restarts, overflow, transient errors."""
    while True:
        await asyncio.sleep(interval_s)
        try:
            pool = await db.get_pool()
            # Backfill turns are covered by the WINDOW path (bigger context,
            # ~6x fewer calls), so skipping them stops the sweeper racing a
            # live backfill and doing the same work per-turn on an already
            # saturated box. But the skip used to be UNCONDITIONAL, and a
            # backfill that dies mid-run leaves its turns matching it forever:
            # 465 turns sat unextracted for three days with no error and no
            # retry, because the one component that would have caught them was
            # told to ignore them (2026-08-15).
            #
            # So the exclusion is now a GRACE PERIOD, not an exemption. A
            # backfill in flight is protected; one that died is eventually
            # swept per-turn — worse context than a window, but the backlog
            # drains and cannot silently rebuild.
            #
            # The grace alone is not enough, though: turns stranded long enough
            # to need tools/backfill_pending.py are BY DEFINITION past it, so
            # the sweeper would race the very tool sent to repair them — two
            # writers on the same memories, per-turn work duplicating window
            # work on a saturated box. Hence the LEASE: that tool heartbeats a
            # row in ingest_state, and while the lease is fresh the sweeper
            # leaves backfill turns alone regardless of age. Lease expires on
            # its own, so a crashed repair run cannot re-strand them forever.
            lease_held = await pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM ingest_state"
                " WHERE source = 'backfill_lease'"
                "   AND updated_at > now() - interval '10 minutes')")
            if lease_held:
                logger.debug("sweeper: backfill lease held, skipping backfill turns")
            rows = await pool.fetch(
                "SELECT id FROM episodic_turns WHERE extracted_at IS NULL"
                " AND (COALESCE(meta->>'backfill', 'false') <> 'true'"
                "      OR (NOT $2::bool"
                "          AND created_at < now() - ($1 || ' hours')::interval))"
                " ORDER BY created_at LIMIT 50",
                str(settings.backfill_grace_hours), bool(lease_held))
            for r in rows:
                enqueue(r["id"])
            if rows:
                logger.info("sweeper re-queued %d unextracted turns", len(rows))
        except Exception:                                   # noqa: BLE001
            logger.exception("sweeper pass failed")


async def _embed_sweeper(interval_s: int = 120, batch: int = 16) -> None:
    """Give vectors to memories that were written while the embedder was busy.

    Embedding is a REPAIRABLE property, not a write-time requirement: hybrid
    retrieval still has keyword and graph legs without it (non-negotiable #2
    cutting in our favour). Under backfill load kaiju queues the small embedder
    behind the 70B/120B extractors and inline calls time out; this catches up
    afterwards instead of losing the vector forever.
    """
    from . import gateway

    while True:
        await asyncio.sleep(interval_s)
        try:
            pool = await db.get_pool()
            rows = await pool.fetch(
                "SELECT id, fact FROM memories WHERE embedding IS NULL"
                " AND retired_at IS NULL ORDER BY id LIMIT $1", batch)
            if not rows:
                continue
            vectors = await gateway.embed([r["fact"] for r in rows])
            done = 0
            async with pool.acquire() as conn:
                for row, vec in zip(rows, vectors):
                    pgvec = gateway.to_pgvector(vec)
                    if pgvec is None:
                        continue
                    await conn.execute(
                        "UPDATE memories SET embedding = $2::vector, updated_at = now()"
                        " WHERE id = $1", row["id"], pgvec)
                    done += 1
            if done:
                logger.info("embed sweeper: vectorized %d memories", done)
        except Exception:                                   # noqa: BLE001
            logger.exception("embed sweeper pass failed")


async def _outcome_sweeper(interval_s: int = 180) -> None:
    """M3: score procedural outcomes for turns with tool activity, offline.

    The reuse->run->pass/fail signal writes itself as live turns land, so the
    dream pass has ground truth to consolidate on without anyone triggering it.
    """
    from . import outcomes
    while True:
        await asyncio.sleep(interval_s)
        try:
            res = await outcomes.score_pending()
            if res.get("outcomes_written"):
                logger.info("outcome sweeper: %s", res)
        except Exception:                                   # noqa: BLE001
            logger.exception("outcome sweeper pass failed")
        try:
            # ADR-0014: the control comparison's denominator — every turn's
            # tool outcome, procedural recall or not.
            res = await outcomes.record_turn_outcomes()
            if res.get("written"):
                logger.info("turn outcomes: %s", res)
        except Exception:                                   # noqa: BLE001
            logger.exception("turn outcome pass failed")


async def _dream_sweeper(check_interval_s: int = 3600) -> None:
    """The offline consolidation trigger (M2's open box, closed 2026-08-16).

    Until this existed, every dream pass was a human remembering to run one —
    credit assignment, expiry retirement, and event-time decay all silently
    paused whenever nobody did. The audit's lens applies: an unscheduled
    offline job is a zero that records itself as 'nothing needed doing'.

    Restart-proof by design: instead of trusting process uptime (a container
    rebuild would reset an interval timer forever), each check reads the
    store's own max(consolidated_at) and runs when it is older than the
    configured cadence. Consolidation is idempotent (consolidated_at,
    superseded_by), so a race with a manual run costs nothing.
    """
    from . import consolidate
    while True:
        await asyncio.sleep(check_interval_s)
        if not settings.consolidate_interval_hours:
            continue
        try:
            pool = await db.get_pool()
            last = await pool.fetchval("SELECT max(consolidated_at) FROM memories")
            due = last is None or (
                datetime.now(timezone.utc) - last
                > timedelta(hours=settings.consolidate_interval_hours))
            if not due:
                continue
            rep = await consolidate.consolidate(commit=True,
                                                report_dir="/data/dream-reports")
            logger.info("dream sweeper: scored=%d raise=%d lower=%d evict=%d"
                        " merge=%d expired=%d outcome_scored=%d",
                        rep.scored, rep.confidence_raised, rep.confidence_lowered,
                        len(rep.evict_candidates), len(rep.merges), rep.expired,
                        rep.outcome_scored)
            # ADR-0013: project the store into the reflective graph and pull
            # the co-occurrence enrichment back. Failure = stale projection,
            # logged loudly, recall untouched.
            from . import graph
            gs = await graph.sync()
            ge = await graph.enrich()
            logger.info("graph projection: synced=%d mentions=%d supersedes=%d"
                        " related=%d%s%s",
                        gs.memories_synced, gs.mentions_synced, gs.supersedes_synced,
                        ge.entities_related,
                        f" SYNC-ERROR: {gs.error}" if gs.error else "",
                        f" ENRICH-ERROR: {ge.error}" if ge.error else "")
        except Exception:                                   # noqa: BLE001
            logger.exception("dream sweeper pass failed")


async def _thalamus_sweeper(interval_s: int = 21600) -> None:
    """Pull new source-items from thalamus into the knowledge tier, front-gated."""
    from . import ingest
    while True:
        await asyncio.sleep(interval_s)
        try:
            res = await ingest.pull_and_ingest()
            if res.get("extracted"):
                logger.info("thalamus ingest: %s", res)
        except Exception:                                   # noqa: BLE001
            logger.exception("thalamus sweeper failed")


async def _prune_sweeper(interval_s: int = 86400) -> None:
    """Review C11: null the raw message list of old, fully processed turns."""
    while True:
        await asyncio.sleep(interval_s)
        try:
            days = settings.turn_messages_retention_days
            if days <= 0:
                continue
            pool = await db.get_pool()
            n = await pool.fetchval(
                "WITH p AS (UPDATE episodic_turns SET messages = NULL"
                " WHERE messages IS NOT NULL AND extracted_at IS NOT NULL"
                "   AND (meta->'outcome') IS NOT NULL"
                "   AND created_at < now() - ($1 || ' days')::interval"
                "   AND NOT EXISTS (SELECT 1 FROM memory_retrievals r"
                "                   WHERE r.turn_id = episodic_turns.id"
                "                     AND r.followed_computed_at IS NULL)"
                " RETURNING 1) SELECT count(*) FROM p", str(days))
            if n:
                logger.info("prune sweeper: cleared messages on %d turns older than %dd", n, days)
        except Exception:                                   # noqa: BLE001
            logger.exception("prune sweeper pass failed")


async def _interest_sweeper(interval_s: int = 120, batch: int = 40) -> None:
    """Score knowledge interestingness (interest.py); backfills the backlog
    at ~1,200 rows/hour, newest first, so this week's digest is right first."""
    from . import interest
    while True:
        await asyncio.sleep(interval_s)
        try:
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                n = await interest.score_pending(conn, batch=batch)
            if n:
                logger.info("interest sweeper: scored %d knowledge memories", n)
        except Exception:                                   # noqa: BLE001
            logger.exception("interest sweeper pass failed")


async def start(concurrency: int) -> None:
    global _queue
    _queue = asyncio.Queue(maxsize=1000)
    for i in range(max(1, concurrency)):
        _tasks.append(asyncio.create_task(_consumer(f"extract-{i}")))
    _tasks.append(asyncio.create_task(_sweeper()))
    _tasks.append(asyncio.create_task(_embed_sweeper()))
    _tasks.append(asyncio.create_task(_outcome_sweeper()))
    _tasks.append(asyncio.create_task(_thalamus_sweeper()))
    _tasks.append(asyncio.create_task(_dream_sweeper()))
    _tasks.append(asyncio.create_task(_prune_sweeper()))
    _tasks.append(asyncio.create_task(_interest_sweeper()))
    logger.info("extraction worker started (%d consumers)", concurrency)


async def stop() -> None:
    for t in _tasks:
        t.cancel()
    _tasks.clear()
