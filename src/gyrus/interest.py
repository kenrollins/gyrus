"""Interestingness for the knowledge tier (Ken, 2026-10-20).

Confidence ranks knowledge badly: every item is born at 0.50 and only demand
moves it, so "top 10 by confidence this week" was arbitrary order. The weekly
digest and the Monday briefs need "most worth Ken's attention", which is a
different question with four honest ingredients:

  relevance   — max cosine to the PROFILE ANCHORS (what Ken cares about).
                ingest already computed this as a gate and threw it away.
  authority   — where it was published. Peer-reviewed / preprint venues and
                .gov above blogs above vendor pages. A domain table, no model.
  novelty     — distance from the nearest knowledge the store already held
                before this item arrived. "New to us" beats a restatement.
  specificity — numbers, named systems, named people in the fact. Tiebreak.

  interest = 0.50*relevance_norm + 0.25*authority + 0.20*novelty + 0.05*specificity

Scored offline by worker._interest_sweeper (new rows first, then the backlog),
never on the recall path. Personal tiers are never scored: interest is about
the world, not about Ken.
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

from . import gateway

logger = logging.getLogger(__name__)

# The definition of "interesting". Ken reviews these; they were written in
# August for the ingest gate and are now load-bearing for ranking too.
PROFILE_ANCHORS = [
    "AI infrastructure, agentic systems, LLM serving and inference deployment, GPU datacenters",
    "hybrid quantum-HPC computing, quantum error correction, quantum software stacks, quantum sensing",
    "federal government technology, DOE national laboratory programs, defense and public-sector AI",
    "Dell enterprise hardware, server platforms, AI factory deployments",
]

# mxbai cosine against a topical anchor: ~0.5 is unrelated, ~0.8 is squarely
# on topic (ingest gate floor 0.60; all arxiv items measured >= 0.593).
REL_LO, REL_HI = 0.50, 0.80

_AUTHORITY_DOMAINS = [
    (("arxiv.org", "link.aps.org", "journals.aps.org", "quantum-journal.org", "eprint.iacr.org",
      "nature.com", "science.org", "dl.acm.org", "ieeexplore.ieee.org", "doi.org", "osti.gov"), 1.0),
    ((".gov", ".mil", "nist.gov", "energy.gov", "nsf.gov", "ornl.gov", "nersc.gov"), 0.9),
    (("github.com", "huggingface.co", "openreview.net"), 0.6),
    (("substack.com", "medium.com", "quantumfrontiers.com", "wordpress.com", "blogspot."), 0.5),
]
_SOURCE_AUTHORITY = {"arxiv": 1.0, "conference": 0.9, "industry": 0.7, "podcast": 0.6,
                     "email": 0.5, "rss": None, "web": None,
                     "github": 0.6, "claude": 0.6, "conversation": 0.6, "notes": 0.6}


def authority(source_type: str | None, source_ref: str | None) -> float:
    """0..1. URL domain first, source_type as the fallback, vendor page 0.4."""
    ref = source_ref or ""
    if ref.startswith("http"):
        host = (urlparse(ref).hostname or "").lower()
        for domains, score in _AUTHORITY_DOMAINS:
            if any(host == d or host.endswith(d) or (d.startswith(".") and host.endswith(d))
                   for d in domains):
                return score
    fixed = _SOURCE_AUTHORITY.get(source_type or "")
    return fixed if fixed is not None else 0.4


_NUM = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:%|x|×|ms|s|gb|tb|mb|qubits?|nm|ghz|mhz|w|kw|mw|b|m|k)?\b", re.I)
_PROPER = re.compile(r"\b[A-Z][a-zA-Z0-9]+(?:[- ][A-Z][a-zA-Z0-9]+)*\b")


def specificity(fact: str) -> float:
    """0..1 from concrete tokens: numbers with units and named things."""
    nums = len(_NUM.findall(fact))
    names = len({m for m in _PROPER.findall(fact) if len(m) > 2}) - 1   # sentence-initial cap
    return max(0.0, min(1.0, 0.25 * nums + 0.15 * max(names, 0)))


def relevance_norm(rel: float | None) -> float:
    if rel is None:
        return 0.0
    return max(0.0, min(1.0, (rel - REL_LO) / (REL_HI - REL_LO)))


def blend(rel: float | None, auth: float, novelty: float, spec: float) -> float:
    return round(0.50 * relevance_norm(rel) + 0.25 * auth + 0.20 * novelty + 0.05 * spec, 4)


_anchor_vecs: list[str] | None = None


async def _anchors() -> list[str] | None:
    global _anchor_vecs
    if _anchor_vecs is None:
        vecs = await gateway.embed(PROFILE_ANCHORS, timeout=60)
        if any(v is None for v in vecs):
            return None
        _anchor_vecs = [gateway.to_pgvector(v) for v in vecs]
    return _anchor_vecs


async def score_pending(conn, *, batch: int = 40) -> int:
    """Score knowledge memories with interest IS NULL, newest first."""
    anchors = await _anchors()
    if anchors is None:
        logger.info("interest: embedder unavailable for anchors; skipping pass")
        return 0
    rows = await conn.fetch(
        "SELECT id, fact, source_type, source_ref, created_at FROM memories"
        " WHERE tier = 'knowledge' AND retired_at IS NULL AND interest IS NULL"
        "   AND embedding IS NOT NULL ORDER BY id DESC LIMIT $1", batch)
    done = 0
    for r in rows:
        rel = await conn.fetchval(
            "SELECT GREATEST(" + ", ".join(f"1 - (embedding <=> ${i + 2}::vector)"
                                           for i in range(len(anchors))) + ")"
            " FROM memories WHERE id = $1", r["id"], *anchors)
        # Novelty: nearest live knowledge from a DIFFERENT source document that
        # existed at least a day before this one. No neighbour = fully novel.
        nearest = await conn.fetchval(
            "SELECT 1 - (m.embedding <=> (SELECT embedding FROM memories WHERE id = $1))"
            " FROM memories m WHERE m.tier = 'knowledge' AND m.retired_at IS NULL"
            "   AND m.embedding IS NOT NULL AND m.id <> $1"
            "   AND m.created_at < $2::timestamptz - interval '1 day'"
            "   AND COALESCE(m.source_ref, '') <> COALESCE($3, '')"
            " ORDER BY m.embedding <=> (SELECT embedding FROM memories WHERE id = $1) LIMIT 1",
            r["id"], r["created_at"], r["source_ref"])
        novelty = 1.0 - float(nearest) if nearest is not None else 1.0
        novelty = max(0.0, min(1.0, (novelty - 0.05) / 0.35))   # cosine 0.95 -> 0, 0.60 -> 1
        auth = authority(r["source_type"], r["source_ref"])
        spec = specificity(r["fact"])
        await conn.execute(
            "UPDATE memories SET relevance = $2, interest = $3 WHERE id = $1",
            r["id"], float(rel) if rel is not None else None,
            blend(float(rel) if rel is not None else None, auth, novelty, spec))
        done += 1
    return done
