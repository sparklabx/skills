#!/usr/bin/env bash
# Tell the agent which CLIs a project uses.
#   stack-hint.sh session  (SessionStart)     → hint for cwd on stdout, resets per-session cache
#   stack-hint.sh pretool  (PreToolUse:Bash)  → hint as additionalContext, once per new stack/root
set -euo pipefail
command -v jq &>/dev/null || exit 0
source "$(dirname "$0")/stack-lib.sh"

MODE=${1:-session}
INPUT=$(cat)
CWD=$(jq -r '.cwd // ""' <<<"$INPUT")
SID=$(jq -r '.session_id // "nosession"' <<<"$INPUT")
CACHE="${TMPDIR:-/tmp}/stack-hint-$SID"

DIR=$CWD
if [[ $MODE == pretool ]]; then
  DIR=$(stack_target_dir "$CWD" "$(jq -r '.tool_input.command // ""' <<<"$INPUT")")
fi
stack_scan "$DIR"
HINT=$(stack_hint)
[[ -n $HINT ]] || exit 0
KEY="$STACK_ROOT|$JS_PM|$PY_PM|$RUNNER|$LANGS"

if [[ $MODE == session ]]; then
  printf '%s\n' "$KEY" >"$CACHE"  # context may have been compacted: re-announce and reset
  printf '%s\n' "$HINT"
  exit 0
fi

if [[ -f $CACHE ]] && grep -qxF "$KEY" "$CACHE"; then exit 0; fi
printf '%s\n' "$KEY" >>"$CACHE"
jq -n --arg c "$HINT" '{hookSpecificOutput:{hookEventName:"PreToolUse",additionalContext:$c}}'
