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

Returns a normalized totals dict per the parsers/__init__.py interface.
"""

import json
import os

from parsers import TranscriptTotals


def parse_transcript(path: str) -> TranscriptTotals:
    totals = {
        "in": 0, "out": 0, "cache_read": 0, "cache_create": 0, "turns": 0,
        "model_tokens": {},
    }
    if not path or not os.path.exists(path):
        return totals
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
    return totals
