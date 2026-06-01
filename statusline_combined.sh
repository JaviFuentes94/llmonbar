#!/bin/bash
# Combined statusline wrapper — runs llmonbar alongside another statusline command.
#
# Set LLMONBAR_OTHER_STATUSLINE to the command you want to combine with llmonbar.
# Example (ccstatusline):
#   export LLMONBAR_OTHER_STATUSLINE="npx -y ccstatusline@latest"
#
# If unset, llmonbar runs alone (equivalent to calling llmonbar.py statusline directly).

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

input=$(cat)

other=""
if [[ -n "$LLMONBAR_OTHER_STATUSLINE" ]]; then
    other=$(echo "$input" | $LLMONBAR_OTHER_STATUSLINE 2>/dev/null)
fi
eco=$(echo "$input" | python3 "$SCRIPT_DIR/llmonbar.py" statusline 2>/dev/null)

parts=()
[[ -n "$other" ]] && parts+=("$other")
[[ -n "$eco" ]] && parts+=("$eco")

IFS=' · '
echo "${parts[*]}"
