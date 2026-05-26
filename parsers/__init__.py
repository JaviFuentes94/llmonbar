"""
Transcript parsers for LLMonBar.

A parser reads a session transcript from whatever source format the host
tool produces and returns a normalized `TranscriptTotals` dict that the
rest of LLMonBar's math operates on. Adding support for a new LLM
frontend (Cursor, Continue.dev, programmatic SDK logs, etc.) means
writing a new parser module here — the math layer never needs to know.

Parser interface (any module exposing this is plug-compatible):

    def parse_transcript(path: str) -> TranscriptTotals: ...

Empty / missing / malformed files MUST return zero totals (no raise).

The default parser is Claude Code's transcript format (see claude_code.py).
Future: a small registry / format-sniffing dispatcher so the host script
can auto-detect the format. For now, callers import the parser they want
explicitly:

    from parsers.claude_code import parse_transcript
"""

from typing import Dict, List, TypedDict

# TypedDict is the shape of the dict returned by any parse_transcript
# implementation. Stdlib only (no runtime dependency). At runtime it
# behaves like a normal dict; the value is in giving the interface a
# concrete name future maintainers can grep for and editors can complete.
#
# Functional syntax is used because "in" is a Python reserved word and
# can't be a field name via the class syntax.
TranscriptTotals = TypedDict("TranscriptTotals", {
    "in":           int,             # total input tokens (sum across turns)
    "out":          int,             # total output tokens (sum across turns)
    "cache_read":   int,             # cache-read input tokens (discounted)
    "cache_create": int,             # cache-creation input tokens
    "turns":        int,             # count of real (non-synthetic) turns
    "model_tokens": Dict[str, List[int]],  # model_id → [in, out, cache_read]
})

from parsers.claude_code import parse_transcript  # noqa: E402  (default parser)

__all__ = ["parse_transcript", "TranscriptTotals"]
