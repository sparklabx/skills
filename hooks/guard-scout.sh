#!/usr/bin/env bash
# Main agent only: block scans of large content and redirect to scout (Haiku) subagents.
# Exit 2 + stderr → Claude Code shows reason to model. Subagents (agent_id set) pass through.
set -euo pipefail

command -v jq &>/dev/null || exit 0

MAX_LINES=200   # file over this = large
MAX_FILES=200   # dir tree over this = large
MAX_BYTES=7000   # ~2k tokens: one file or one content-search dir over this = large
BASH_MAX_BYTES=16000   # ~4k tokens: Bash output over this is saved to a file, not shown
OUT_DIR=${GUARD_OUT_DIR:-/tmp/claude-bash-out}   # GUARD_OUT_DIR is for the test only

SKIP_DIRS=(.git node_modules .venv vendor dist)                                       # never counted or read
BINARY_EXTS=(png jpg jpeg gif webp pdf zip gz ico 'woff*' ttf ipynb)                  # never counted as text

# the two lists above as find expressions: `find DIR "${PRUNE[@]}" -type f "${NOT_BINARY[@]}"`
PRUNE=(); for d in "${SKIP_DIRS[@]}"; do PRUNE+=(-o -name "$d"); done
PRUNE=(\( "${PRUNE[@]:1}" \) -prune -o)
NOT_BINARY=(); for e in "${BINARY_EXTS[@]}"; do NOT_BINARY+=(-o -name "*.$e"); done
NOT_BINARY=(! \( "${NOT_BINARY[@]:1}" \))

INPUT=$(cat)
printf '%s' "$INPUT" | jq -e . >/dev/null 2>&1 || exit 0  # malformed input → fail open
[[ -n "$(printf '%s' "$INPUT" | jq -r '.agent_id // ""')" ]] && exit 0

TOOL=$(printf '%s' "$INPUT" | jq -r '.tool_name // ""')
CWD=$(printf '%s' "$INPUT" | jq -r '.cwd // ""')

delegate() {
  cat >&2 <<EOF
SCOUT REQUIRED: $1
Do not scan this in the main context. Spawn Agent(subagent_type="scout").
Large file → one scout (split by line range only for several thousand lines); large dir → split by subfolder; web → one scout per question.
Launch independent scouts in ONE message so they run in parallel. Prompt each with:
  "QUESTION: <what you need>. FOR: <what the answer is for>. SCOPE: <path / line range / url / query>. LENGTH: <e.g. under 200 words>."
Targeted follow-up is allowed afterwards: Read with offset+limit (limit <= $MAX_LINES), Grep with head_limit (1..$MAX_LINES).
EOF
  exit 2
}

# ---------- small helpers ----------

# expands ~, empty → $CWD, relative → under $CWD (a trailing newline is added; $(…) strips it)
resolve_path() {
  case "$1" in
    "~/"*) printf '%s\n' "$HOME/${1#"~/"}" ;;
    /*)    printf '%s\n' "$1" ;;
    "")    printf '%s\n' "$CWD" ;;
    *)     printf '%s\n' "$CWD/$1" ;;
  esac
}

is_binary() {
  local ext
  for ext in "${BINARY_EXTS[@]}"; do [[ "$1" == *.$ext ]] && return 0; done
  return 1
}

# ---------- size checks ----------

count_files() {
  # shortcut: stops counting at MAX_FILES+1 to stay fast; skips vendored/VCS dirs
  find "$1" "${PRUNE[@]}" -type f -print 2>/dev/null | head -n $((MAX_FILES + 1)) | wc -l | tr -d ' ' || true  # head closes pipe early → SIGPIPE under pipefail
}

dir_bytes() {
  # shortcut: reads at most MAX_BYTES+1 bytes then stops; skips common binaries by extension only
  find "$1" "${PRUNE[@]}" -type f "${NOT_BINARY[@]}" -exec cat {} + 2>/dev/null | head -c $((MAX_BYTES + 1)) | wc -c | tr -d ' ' || true
}

check_file() {
  [[ -f "$1" ]] || return 0
  is_binary "$1" && return 0
  local n b; n=$(wc -l < "$1" | tr -d ' '); b=$(wc -c < "$1" | tr -d ' ')
  (( n > MAX_LINES )) && delegate "$1 has $n lines (> $MAX_LINES)."
  (( b > MAX_BYTES )) && delegate "$1 is $b bytes (> $MAX_BYTES)."
  return 0
}

# $2 = "content": the caller prints file contents, so total size matters, not just file count
check_dir() {
  [[ -d "$1" ]] || return 0
  (( $(count_files "$1") > MAX_FILES )) && delegate "$1 holds > $MAX_FILES files."
  [[ "${2:-}" == content ]] && (( $(dir_bytes "$1") > MAX_BYTES )) && delegate "$1 holds > $MAX_BYTES bytes of text."
  return 0
}

# ---------- tools ----------

case "$TOOL" in
  Read)
    L=$(printf '%s' "$INPUT" | jq -r '.tool_input.limit // ""')
    [[ -n "$L" ]] && (( L <= MAX_LINES )) && exit 0
    check_file "$(resolve_path "$(printf '%s' "$INPUT" | jq -r '.tool_input.file_path // ""')")"
    ;;
  Glob|Grep)
    HL=$(printf '%s' "$INPUT" | jq -r '.tool_input.head_limit // ""')
    [[ "$TOOL" == Grep && -n "$HL" ]] && (( HL > 0 && HL <= MAX_LINES )) && exit 0
    P=$(resolve_path "$(printf '%s' "$INPUT" | jq -r '.tool_input.path // ""')")
    # Glob and Grep's default files_with_matches/count modes print only names, so only file count matters
    MODE=; [[ "$TOOL" == Grep && "$(printf '%s' "$INPUT" | jq -r '.tool_input.output_mode // ""')" == content ]] && MODE=content
    [[ -n "$MODE" ]] && check_file "$P"
    check_dir "$P" "$MODE"
    ;;
  Bash)
    # Cap the real output instead of guessing from the command text: rewrite the command (PreToolUse updatedInput) so its
    # output goes to a file, printed only when small. No permissionDecision is set, so the user's permission prompts are untouched.
    # Background commands are left alone: Claude Code already writes their output to a file, and reading it is capped by Read/Bash.
    # shortcut: in auto mode a reviewed command (curl, git push…) is rejected once because the hook changed it; the model resends it
    # shortcut: permission allow rules like Bash(git status:*) won't match the wrapped text; the user has none, add a bypass if they do
    # The EXIT trap prints the output when the command itself leaves the shell (`exit`, `set -e`). The redirect is still active
    # inside the trap, so the real stdout is kept on fd 9.
    # shortcut: `exec prog` or the command's own EXIT trap skips ours, so the output stays in the file and nothing is printed
    # shortcut: if /tmp fills up mid-command, output is cut off silently; ignore unless it happens
    # shortcut: the output dir is cleaned only for small outputs (big ones stay); the user clears it
    CMD=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // ""')
    [[ -n "$CMD" ]] || exit 0
    [[ "$(printf '%s' "$INPUT" | jq -r '.tool_input.run_in_background // false')" == true ]] && exit 0
    # Xs must be last: BSD mktemp (macOS) leaves "XXXXXX.out" literal, so the 2nd call fails with "File exists"
    if ! { mkdir -p "$OUT_DIR" && F=$(mktemp "$OUT_DIR/out.XXXXXX"); } 2>/dev/null; then
      echo "guard-scout: cannot create a temp file in $OUT_DIR, ask the user to fix it." >&2
      exit 2
    fi
    F=$(printf '%q' "$F")  # shell-quoted: the path is pasted into the wrapper text
    WRAPPED=$(printf '_gs_out() { _gn=$(wc -c < %s); if [ "$_gn" -le %s ]; then cat %s; rm -f %s; else echo "[output is $_gn bytes, saved at %s, use a scout, or Read it with limit <= %s]"; fi; }\nexec 9>&1; trap "_gs_out >&9" EXIT\n{\n%s\n} > %s 2>&1\n_gs=$?; trap - EXIT; exec 9>&-; _gs_out; (exit $_gs)' \
      "$F" "$BASH_MAX_BYTES" "$F" "$F" "$F" "$MAX_LINES" "$CMD" "$F")
    # updatedInput replaces the whole tool_input, so every other field is copied through
    printf '%s' "$INPUT" | jq -c --arg c "$WRAPPED" '{hookSpecificOutput: {hookEventName: "PreToolUse", updatedInput: (.tool_input | .command = $c)}}'
    ;;
  WebSearch|WebFetch)
    delegate "web content size is unknown before fetching."
    ;;
esac
exit 0
