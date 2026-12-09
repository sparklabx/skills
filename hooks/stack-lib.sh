# Sourced by stack-hint.sh and guard-forbidden.sh. Detects the project toolchain
# by walking up from a dir to the git root (or $HOME), nearest marker wins.

# stack_target_dir <cwd> <cmd>: dir the command will act in.
# shortcut: only a leading `cd X` is followed, not pushd/subshells/later cds or --prefix/-C flags.
stack_target_dir() {
  local cwd=$1 cmd=$2 t re='^[[:space:]]*\(?[[:space:]]*(cd|pushd)[[:space:]]+([^[:space:];&|)]+)'
  if [[ $cmd =~ $re ]]; then
    t=${BASH_REMATCH[2]}; t=${t//\"/}; t=${t//\'/}; t=${t/#\~/$HOME}
    [[ $t == /* ]] || t=$cwd/$t
    if [[ -d $t ]]; then (cd "$t" && pwd); return 0; fi
  fi
  printf '%s\n' "$cwd"
}

# stack_scan <dir>: sets JS_PM JS_LOCK PY_PM PY_LOCK RUNNER LANGS STACK_ROOT
stack_scan() {
  JS_PM='' JS_LOCK='' PY_PM='' PY_LOCK='' RUNNER='' LANGS='' STACK_ROOT=''
  local d=${1%/} pm
  [[ -n $d && -d $d ]] || return 0
  while :; do
    if [[ -z $JS_PM ]]; then
      if   [[ -f $d/pnpm-lock.yaml ]];    then JS_PM=pnpm JS_LOCK=$d/pnpm-lock.yaml
      elif [[ -f $d/bun.lock ]];          then JS_PM=bun  JS_LOCK=$d/bun.lock
      elif [[ -f $d/bun.lockb ]];         then JS_PM=bun  JS_LOCK=$d/bun.lockb
      elif [[ -f $d/yarn.lock ]];         then JS_PM=yarn JS_LOCK=$d/yarn.lock
      elif [[ -f $d/package-lock.json ]]; then JS_PM=npm  JS_LOCK=$d/package-lock.json
      elif [[ -f $d/package.json ]]; then
        pm=$(grep -o '"packageManager"[[:space:]]*:[[:space:]]*"[a-z]*' "$d/package.json" 2>/dev/null | grep -o '[a-z]*$' || true)
        if [[ -n $pm ]]; then JS_PM=$pm JS_LOCK="$d/package.json#packageManager"; fi
      fi
    fi
    if [[ -z $PY_PM ]]; then
      if   [[ -f $d/uv.lock ]];         then PY_PM=uv     PY_LOCK=$d/uv.lock
      elif [[ -f $d/poetry.lock ]];     then PY_PM=poetry PY_LOCK=$d/poetry.lock
      elif [[ -f $d/Pipfile ]];         then PY_PM=pipenv PY_LOCK=$d/Pipfile
      elif [[ -f $d/environment.yml ]]; then PY_PM=conda  PY_LOCK=$d/environment.yml
      fi
    fi
    if [[ -z $RUNNER ]]; then
      if   [[ -f $d/justfile || -f $d/Justfile || -f $d/.justfile ]]; then RUNNER=just
      elif [[ -f $d/Taskfile.yml || -f $d/Taskfile.yaml ]];           then RUNNER=task
      elif [[ -f $d/Makefile ]];                                      then RUNNER=make
      fi
    fi
    if [[ -f $d/go.mod && $LANGS != *go* ]]; then LANGS+=" go"; fi
    if [[ -f $d/Cargo.toml && $LANGS != *cargo* ]]; then LANGS+=" cargo"; fi
    STACK_ROOT=$d
    if [[ -e $d/.git || $d == "$HOME" || $d == / ]]; then break; fi
    d=${d%/*}; d=${d:-/}
  done
  return 0
}

# stack_hint: one-line-per-ecosystem hint from the last stack_scan; empty if nothing found.
stack_hint() {
  local out='' h=${HOME%/}
  case $JS_PM in
    pnpm) out+="- JS: pnpm (${JS_LOCK/#$h/~}) → pnpm install|add|run|exec, pnpm dlx. Never npm/npx/yarn."$'\n' ;;
    bun)  out+="- JS: bun (${JS_LOCK/#$h/~}) → bun install|add|run, bunx. Never npm/npx/yarn/pnpm."$'\n' ;;
    yarn) out+="- JS: yarn (${JS_LOCK/#$h/~}) → yarn add|run, yarn dlx. Never npm/pnpm."$'\n' ;;
    npm)  out+="- JS: npm (${JS_LOCK/#$h/~}) → npm install|run, npx. Never pnpm/yarn/bun."$'\n' ;;
  esac
  case $PY_PM in
    uv)     out+="- Python: uv (${PY_LOCK/#$h/~}) → uv add, uv run <cmd|script.py>. Never pip, bare python, or venv activate."$'\n' ;;
    poetry) out+="- Python: poetry (${PY_LOCK/#$h/~}) → poetry add, poetry run <cmd>. Never pip/uv."$'\n' ;;
    pipenv) out+="- Python: pipenv (${PY_LOCK/#$h/~}) → pipenv install, pipenv run <cmd>. Never pip/uv."$'\n' ;;
    conda)  out+="- Python: conda (${PY_LOCK/#$h/~}) → conda env update, conda run. Never pip/uv."$'\n' ;;
  esac
  if [[ $LANGS == *go* ]]; then out+="- Go: go mod tidy after dep changes."$'\n'; fi
  if [[ $LANGS == *cargo* ]]; then out+="- Rust: cargo add / cargo run|test."$'\n'; fi
  case $RUNNER in
    just) out+="- Tasks: justfile → run \`just --list\` and prefer existing recipes."$'\n' ;;
    task) out+="- Tasks: Taskfile → run \`task --list\` and prefer existing tasks."$'\n' ;;
    make) out+="- Tasks: Makefile → prefer existing make targets."$'\n' ;;
  esac
  [[ -n $out ]] && printf 'Stack hint for %s:\n%s' "${STACK_ROOT/#$h/~}" "$out"
  return 0
}
