"""Consume thalamus source-items into the knowledge tier (ADR-0007/0008).

gyrus PULLS from thalamus (dependency points this way; thalamus knows nothing of
gyrus). Sources split into two classes, which is truer to ADR-0008 than one gate
for all:

- TRUSTED (authored/curated — Ken's own github journals, and later his notes and
  the email he writes): pre-vetted by virtue of being his, so NO front gate and
  NO extract cap. A journal about a brand-new project has nothing similar in
  memory yet and would score LOW on a similarity gate — exactly the novel signal
  we most want to keep. Gating authored content is backwards.
- FIREHOSE (arXiv, podcasts, web): cheap to scan, expensive to extract, so the
  earned-value FRONT GATE applies — only items whose abstract is near what Ken
  ALREADY tracks get the expensive extraction; the rest are skipped by advancing
  the cursor past them (re-scan later if his interests shift).
"""
from __future__ import annotations

import logging
import os
from datetime import datetime

import httpx

from . import db, extraction, gateway
from .config import settings

logger = logging.getLogger(__name__)

THALAMUS_URL = os.environ.get("THALAMUS_URL", "http://10.0.13.14:8000").rstrip("/")

# Authored/curated source types: pre-vetted, bypass the front gate, extract all.
# "email" qualifies because the edge collector (Pip VM pusher) only forwards
# senders on the curated source-profile allowlist — the sender-authority gate
# runs at the edge, not here. Raw unfiltered mail must never get this label.
# "claude" (2026-08-16, Ken's call): Claude session memory files and CLAUDE.md
# across the lab's repos — agent-authored, already-distilled insights about
# Ken's own projects. Same trust class as his github repos; the edge pusher
# decides which roots ship, thalamus normalizes, we extract.
TRUSTED_SOURCES = {"github", "notes", "conference", "email", "claude"}

# The firehose gate's fixed reference points — Ken's interest profile as
# embeddings (source: the ken-interest-profile assessment, 2026-08-14).
# Deliberately NOT derived from the store: fixed anchors can't saturate as
# the store grows, which is exactly how the previous gate died. Update these
# when Ken's focus shifts; each change deserves a re-validation sample.
from .interest import PROFILE_ANCHORS  # one definition of 'what Ken cares about'


def _source_key(it: dict) -> str:
    """Canonical origin identity for the independence check in persist():
    a near-dup within the same key is one source repeating itself (a
    newsletter's issues, versions of one repo doc), never corroboration."""
    src, ref = it["source_type"], it["source_ref"]
    if src == "email":
        return f"email:{(it.get('author') or 'unknown').lower()}"   # the newsletter
    if src == "github":
        return f"github:{ref.split(':', 1)[0]}"                     # the repo
    if src == "claude":
        # ref convention: <host>:<project>:<file> — independence lives at the
        # project (one project's memory restating itself is not corroboration;
        # two PROJECTS' Claudes recording the same lesson is).
        parts = ref.split(":")
        return f"claude:{parts[1] if len(parts) > 1 else ref}"
    return f"{src}:{ref}"                                           # the document


async def _extract_item(conn, it: dict) -> int:
    """Extract one source item into the knowledge tier, labelled by its real
    source (never hardcoded — a github journal is not an arXiv paper)."""
    src = it["source_type"]
    ref = it["source_ref"]
    author = f" — {it['author']}" if it.get("author") else ""
    label = f"[Source: {src} {ref}{author}]"
    msg = [{"role": "user", "content": f"{label}\n{it['title']}\n\n{it['body']}"}]
    facts = await extraction.extract(msg)
    # ADR-0011: the source item's published_at (message Date:, arXiv
    # submission, commit date) is the fact's EVENT time. Verified faithful
    # upstream 2026-08-16 (email 311/311, arxiv 469/469, github now shipping
    # commit dates). Without it, backfilled news scores as current.
    event_at = None
    if it.get("published_at"):
        try:
            event_at = datetime.fromisoformat(str(it["published_at"]).replace("Z", "+00:00"))
        except ValueError:
            logger.warning("unparseable published_at %r on %s item %s",
                           it["published_at"], src, ref)
    for f in facts:
        f.tier = "knowledge"                 # source-ingested is knowledge by definition
        f.source_type = src
        f.event_at = event_at
        # The claude lane is ALWAYS secondhand: a session memory recording
        # "Ken approved X" is a witness report, not Ken speaking — ken_said
        # carries an authority bonus that secondhand must not inherit
        # (ADR-0002's never-dress-up-weaker-signal guardrail; measured on the
        # first drain: 83% of claude facts arrived ken_said). Weaker
        # provenances (observed/assistant_suggested) stay as-is.
        if src == "claude" and f.provenance == "ken_said":
            f.provenance = "relayed"
        if not f.topic:
            f.topic = it.get("topic") or []
    async with conn.transaction():
        return await extraction.persist(
            conn, facts, turn_id=None, session_id=None, source_ref=ref,
            source_key=_source_key(it))


async def _ingest_batch(*, max_extract: int, relevance_floor: float, batch: int) -> dict:
    pool = await db.get_pool()
    async with pool.acquire() as conn:
        cursor = await conn.fetchval(
            "INSERT INTO ingest_state (source) VALUES ('thalamus')"
            " ON CONFLICT (source) DO UPDATE SET source=EXCLUDED.source"
            " RETURNING cursor")

    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(f"{THALAMUS_URL}/v1/items",
                            params={"since": cursor, "limit": batch})
            r.raise_for_status()
            payload = r.json()
    except httpx.HTTPError as e:
        logger.warning("thalamus pull failed: %s", e)
        return {"pulled": 0, "error": str(e)}

    items = payload["items"]
    paused = {x.strip() for x in settings.ingest_paused_sources.split(",") if x.strip()}
    skipped = 0
    if paused:
        skipped = sum(1 for it in items if it["source_type"] in paused)
        if skipped:
            logger.info("thalamus ingest: %d items skipped from paused lanes %s",
                        skipped, sorted(paused))
        items = [it for it in items if it["source_type"] not in paused]
    if not items:
        if skipped:
            # A batch made up ENTIRELY of paused-lane items must still move
            # the cursor, exactly as a mixed batch does below. Returning here
            # without the update re-pulled the same 100 `web` items on every
            # run from 2026-10-22 to 2026-12-13 and starved every lane queued
            # behind them, silently (INFO log, normal return). Paused items
            # stay in thalamus; skipping is the designed behaviour (config.py).
            new_cursor = payload["cursor"]
            pool = await db.get_pool()
            async with pool.acquire() as conn:
                await conn.execute("UPDATE ingest_state SET cursor=$1, updated_at=now()"
                                   " WHERE source='thalamus'", new_cursor)
            logger.info("thalamus ingest: batch was all paused lanes, cursor->%d", new_cursor)
            return {"pulled": 0, "extracted": 0, "skipped_paused": skipped,
                    "cursor": new_cursor}
        return {"pulled": 0, "extracted": 0, "cursor": cursor}

    trusted = [it for it in items if it["source_type"] in TRUSTED_SOURCES]
    firehose = [it for it in items if it["source_type"] not in TRUSTED_SOURCES]

    extracted = 0
    selected_firehose: list[dict] = []
    pool = await db.get_pool()

    # Firehose front gate: score each abstract against PROFILE ANCHORS, not
    # the store. The original max-cosine-vs-store gate died of the store's
    # success (measured 2026-08-17: all 469 arxiv items scored >= 0.593 —
    # a 10k-memory store resembles everything, so the 0.55 floor rejected
    # 0%). Fixed anchors don't saturate: on the graded sample the anchor
    # score split relevant from irrelevant cleanly (min-relevant 0.653 vs
    # max-irrelevant 0.606; n=16, journal-032). The top-N cap remains the
    # volume control; the floor is back to being a relevance control.
    if firehose:
        import math

        def _cos(a: list[float], b: list[float]) -> float:
            dot = sum(x * y for x, y in zip(a, b))
            na = math.sqrt(sum(x * x for x in a))
            nb = math.sqrt(sum(x * x for x in b))
            return dot / (na * nb) if na and nb else 0.0

        anchor_vecs = [v for v in await gateway.embed(PROFILE_ANCHORS) if v]
        vecs = await gateway.embed(
            [f"{it['title']}. {it['body']}"[:6000] for it in firehose])
        # Review C7 (2026-10-20): an embedder outage here used to read as
        # "nothing relevant" — every firehose item skipped and the cursor
        # advanced past them for good. Hold the cursor instead, like the
        # gateway-outage path below.
        if not anchor_vecs or any(v is None for v in vecs):
            logger.warning("thalamus ingest: embedder unavailable for the relevance gate;"
                           " cursor held at %d", cursor)
            return {"pulled": len(items), "trusted": len(trusted), "firehose_selected": 0,
                    "extracted": 0, "cursor": cursor,
                    "error": "embedder unavailable for relevance gate"}
        scored = []
        for it, v in zip(firehose, vecs):
            rel = max((_cos(v, av) for av in anchor_vecs), default=0.0) if v else 0.0
            scored.append((rel, it))
        scored.sort(key=lambda x: -x[0])
        selected_firehose = [it for rel, it in scored if rel >= relevance_floor][:max_extract]

    # Trusted: no gate, no cap — extract everything Ken wrote.
    #
    # A gateway outage mid-batch must not advance the cursor, or the items it
    # skipped are never seen again. But it must not throw either: the drain
    # loop reads `error` to stop cleanly, and an exception would 500 the route
    # and discard the stats for everything already persisted. So bail out the
    # same way the thalamus pull failure does — cursor untouched, work already
    # done reported. Re-running re-extracts the items done so far, which
    # dedupe absorbs (hash/cosine), and that is the cheap side of the trade.
    try:
        async with pool.acquire() as conn:
            for it in trusted:
                extracted += await _extract_item(conn, it)
            for it in selected_firehose:
                extracted += await _extract_item(conn, it)
    except gateway.GatewayError as e:
        logger.warning("thalamus ingest: inference unavailable mid-batch, "
                       "cursor held at %d (%d facts already persisted): %s",
                       cursor, extracted, e)
        return {"pulled": len(items), "trusted": len(trusted),
                "firehose_selected": len(selected_firehose),
                "extracted": extracted, "cursor": cursor, "error": str(e)}

    new_cursor = payload["cursor"]
    async with pool.acquire() as conn:
        await conn.execute("UPDATE ingest_state SET cursor=$1, updated_at=now()"
                           " WHERE source='thalamus'", new_cursor)
    logger.info("thalamus ingest: pulled %d (trusted %d, firehose %d->%d), extracted %d facts, cursor->%d",
                len(items), len(trusted), len(firehose), len(selected_firehose),
                extracted, new_cursor)
    return {"pulled": len(items), "trusted": len(trusted),
            "firehose_selected": len(selected_firehose), "extracted": extracted,
            "cursor": new_cursor}


async def pull_and_ingest(*, max_extract: int = 12, relevance_floor: float = 0.60,
                          batch: int = 100, drain: bool = False) -> dict:
    """One batch by default; drain=True loops until the cursor catches up (used
    to chew through a large first backlog like the initial github pull)."""
    total = {"pulled": 0, "trusted": 0, "firehose_selected": 0, "extracted": 0, "batches": 0}
    while True:
        res = await _ingest_batch(max_extract=max_extract,
                                  relevance_floor=relevance_floor, batch=batch)
        # Fold the batch in BEFORE checking for an error: a gateway outage can
        # now abort part-way with real work already persisted, and
        # `res.update(total)` would have reported that work as zero (total does
        # not include the current batch yet).
        for k in ("pulled", "trusted", "firehose_selected", "extracted"):
            total[k] += res.get(k, 0)
        total["batches"] += 1
        if res.get("cursor") is not None:
            total["cursor"] = res["cursor"]
        if res.get("error"):
            total["error"] = res["error"]
            return total
        # An all-paused batch pulls nothing but did advance the cursor: keep
        # draining through it, stop only when thalamus has nothing more.
        if not drain or (res.get("pulled", 0) == 0 and not res.get("skipped_paused")):
            break
    return total
