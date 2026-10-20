#!/usr/bin/env python3
"""Monday-brief context from gyrus — Pip cron `--script` (default mode: stdout
is injected into the brief's prompt before the agent runs).

Ken 2026-10-20: the knowledge tier's first real consumer. The AI and quantum
Monday briefs used to research the week from scratch; now they start from
what thalamus already distilled and search only for what is missing. Reading
these IS demand (ADR-0008): the items shown get the browse bump server-side.

Installed on shadesmar as gyrus_brief_context_ai.py and
gyrus_brief_context_quantum.py — the lane is read from the filename.
"""
import json
import os
import pathlib
import re
import sys
import urllib.parse
import urllib.request

LANES = {
    "ai": re.compile(r"\b(ai|llm|llms|agent|agents|agentic|model|models|gpu|gpus|nvidia|anthropic|openai|"
                     r"claude|gpt|gemini|inference|training|rag|mcp|copilot|cursor|coding|"
                     r"governance|sovereign|datacenter|data center|hpc)\b", re.I),
    "quantum": re.compile(r"\b(quantum|qubit|qubits|qpu|qec|error[- ]correct\w*|post-quantum|pqc|"
                          r"lattice|kyber|dilithium|aimer|entangle\w*|superconduct\w*|trapped[- ]ion|"
                          r"photonic|annealing|ibm quantum|ionq|rigetti|quantinuum|nersc|ornl|oak ridge)\b", re.I),
}
lane = next((k for k in LANES if k in pathlib.Path(sys.argv[0]).stem), "ai")

BASE = os.environ.get("GYRUS_BASE_URL", "http://10.0.13.11:8000")
TOKEN = os.environ.get("GYRUS_API_TOKEN", "")
env = pathlib.Path.home() / ".hermes" / ".env"
if not TOKEN and env.exists():
    for line in env.read_text().splitlines():
        if line.startswith("GYRUS_API_TOKEN="):
            TOKEN = line.split("=", 1)[1].strip().strip('"')

q = urllib.parse.urlencode({"days": 8, "limit": 150, "order": "confidence"})
try:
    with urllib.request.urlopen(urllib.request.Request(
            f"{BASE}/v1/insights?{q}", headers={"Authorization": f"Bearer {TOKEN}"}),
            timeout=20) as r:
        items = json.load(r).get("insights") or []
except Exception as e:  # noqa: BLE001
    print(f"(gyrus unreachable: {e} — research from scratch this week)")
    raise SystemExit(0)

# Ken 2026-10-20: the briefs can go external. Only knowledge distilled from
# PUBLISHED sources may enter them — never conversation, claude-session,
# github-journal, email or conference items, which are internal even when
# filed as knowledge (the first quantum sample carried the qpu-coherence
# project's own status). Personal tiers never reach /v1/insights at all.
PUBLIC_SOURCES = {"arxiv", "rss", "web", "industry", "podcast"}
items = [it for it in items if (it.get("source_type") or "") in PUBLIC_SOURCES]

pat = LANES[lane]
picked, per_ref = [], {}
for it in items:
    text = f"{it['fact']} {' '.join(it.get('topic') or [])}"
    if not pat.search(text):
        continue
    # The two briefs are disjoint: "GPU-accelerated stabilizer simulator" is
    # quantum news even though it says GPU (first run put four quantum papers
    # in the AI lane). Quantum-tagged items belong to the quantum brief only.
    if lane == "ai" and LANES["quantum"].search(text):
        continue
    ref = it.get("source_ref") or it["fact"]
    if per_ref.get(ref, 0) >= 2:
        continue
    per_ref[ref] = per_ref.get(ref, 0) + 1
    picked.append(it)
    if len(picked) == 25:
        break

if not picked:
    print(f"(gyrus has no {lane} knowledge from the past week — research from scratch)")
    raise SystemExit(0)

print(f"## What gyrus already knows about {lane} from the past week ({len(picked)} items)")
print("Start from these. Verify and expand only what the brief needs; search the web for "
      "what is MISSING, not for what is here. Cite a gyrus item as [gyrus:<id>] next to the "
      "claim and keep its source link inline. These are distilled from PUBLISHED sources "
      "only; treat none of them as something Ken said. Anything here that is wrong or "
      "stale, say so in the internal note.")
for it in picked:
    ref = it.get("source_ref") or ""
    link = ref if ref.startswith("http") else ""
    print(f"- [gyrus:{it['id']}] ({it.get('source_type')}) {it['fact'][:260]}"
          + (f" — {link}" if link else (f" — {ref[:70]}" if ref else "")))
