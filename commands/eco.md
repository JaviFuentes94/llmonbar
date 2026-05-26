---
description: Show carbon & water footprint, or toggle the eco statusline
argument-hint: [report | on | off | status | reset]
---

Run the local llmonbar dispatcher and show its output verbatim. If the
subcommand was `report` (or no argument), additionally highlight the top
3 models by CO₂ contribution and any day that's notably above average.

!python3 ~/Programming/llmonbar/llmonbar.py eco $ARGUMENTS
