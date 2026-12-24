# skills

Claude Code subagents, hooks, and skills.

## Layout

- `skills/<name>/SKILL.md` - one folder per skill, with its own `reference.md` and `scripts/`
  - `office-reviewer` - edit and review .docx/.pptx/.xlsx with tracked changes, comments and a browser review page
- `agents/` - subagent definitions
  - `scout.md` - read-only context gatherer on Haiku: answers a question about files, folders or web pages
- `hooks/` - hook scripts
  - `guard-scout.sh` - PreToolUse: sends large reads to a scout, saves big Bash output to a file
  - `stack-hint.sh` + `stack-lib.sh` - SessionStart/PreToolUse: tells the agent which package manager and task runner a project uses

## Install

Symlink into `~/.claude/` so edits here apply directly:

```sh
ln -s "$PWD/skills/office-reviewer" ~/.claude/skills/office-reviewer
ln -s "$PWD/agents/scout.md" ~/.claude/agents/scout.md
for f in guard-scout.sh stack-hint.sh stack-lib.sh; do ln -s "$PWD/hooks/$f" ~/.claude/hooks/$f; done
```

Then register the hooks in `~/.claude/settings.json`: `guard-scout.sh` on `PreToolUse` (matcher `Read|Glob|Grep|WebFetch|WebSearch|Bash`), `stack-hint.sh pretool` on `PreToolUse` (`Bash`), `stack-hint.sh session` on `SessionStart`.
