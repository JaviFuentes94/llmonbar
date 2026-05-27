"""
Parser for Claude Code's session transcript format (JSONL).

Each line is a JSON envelope, typically with a `message` field whose
`role`, `model`, and `usage` describe one turn. We sum tokens across
assistant turns, skipping:
  - messages with role != "assistant"
  - messages with model == "<synthetic>" (Claude Code's locally-injected
    error / capacity-failure markers; they have all-zero usage because
    no inference happened)
  - malformed JSONL lines

Sub-agents launched via the Agent tool run in their own JSONL transcripts
stored in a sibling directory at `<parent_dir>/<session_id>/subagents/
agent-*.jsonl`. Each has the same envelope shape as the parent. We pull
them into the same totals because they belong to the same session
conceptually — they share the session_id surfaced to the Stop hook.
Counting only the parent misses 20–500%+ of token usage in agentic
sessions (the bulk lives in Explore / general-purpose sub-agents).

Returns a normalized totals dict per the parsers/__init__.py interface.
"""

import json
import os
from pathlib import Path

from parsers import TranscriptTotals


def parse_transcript(path: str) -> TranscriptTotals:
    totals: TranscriptTotals = {
        "in": 0, "out": 0, "cache_read": 0, "cache_create": 0, "turns": 0,
        "model_tokens": {},
    }
    if not path or not os.path.exists(path):
        return totals
    _accumulate(path, totals)
    # Also fold in any sub-agent transcripts living in the sibling dir.
    parent = Path(path)
    sub_dir = parent.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        for sa_path in sorted(sub_dir.glob("*.jsonl")):
            _accumulate(str(sa_path), totals)
    return totals


def _accumulate(path: str, totals: TranscriptTotals) -> None:
    """Sum assistant-turn usage from `path` into the running totals."""
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = ev.get("message") or ev
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "assistant":
                continue
            model = msg.get("model") or ev.get("model") or "unknown"
            # Skip locally-injected error / capacity-failure messages;
            # they have all-zero usage because no inference happened.
            if model == "<synthetic>":
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue
            i  = int(usage.get("input_tokens") or 0)
            o  = int(usage.get("output_tokens") or 0)
            cr = int(usage.get("cache_read_input_tokens") or 0)
            cc = int(usage.get("cache_creation_input_tokens") or 0)
            totals["in"] += i
            totals["out"] += o
            totals["cache_read"] += cr
            totals["cache_create"] += cc
            totals["turns"] += 1
            mt = totals["model_tokens"].setdefault(model, [0, 0, 0])
            mt[0] += i; mt[1] += o; mt[2] += cr
