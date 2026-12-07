---
name: office-reviewer
description: Edit and review .docx, .pptx and .xlsx in place with officecli — native tracked changes, Word comments (reply/resolve), style-safe insertions from a profile of the original file, and a browser review page (select to comment, double-click to edit, accept/reject changes, send to Claude). Use when the user wants to edit, rewrite, review, comment on or resolve comments in a Word document (or a chapter/section of one), a PowerPoint deck or an Excel workbook. Invoked by the user only (/office-reviewer).
disable-model-invocation: true
---

# office-reviewer

Args: `<file.docx|pptx|xlsx> [chapter/section, e.g. "3" or "3.2"]`

The flow below is for **Claude Code** (local shell, live page on localhost). Read `reference.md` (in this skill's base dir) when: running in Claude chat (claude.ai / desktop app, no localhost), the file is pptx/xlsx, you need tables/diagrams/other docx ops, or the user asks how the page works or about limits.

## Prerequisites (check once per session, before step 1)

1. **Runner `R`** — the script is stdlib-only Python ≥ 3.9:
   - `command -v uv` succeeds → `R` = `uv run --no-project <this skill's base dir>/scripts/office_review.py`
   - else → `R` = `python3 <base dir>/scripts/office_review.py` (`python` / `py -3` on Windows). No Python at all → tell the user to install uv (`curl -LsSf https://astral.sh/uv/install.sh | sh`) and stop.
2. **officecli binary ≥ 1.0.160** — check `officecli --version || ~/.local/bin/officecli --version`. Missing or older → install it (tell the user first, in one line):
   - macOS/Linux: `curl -fsSL https://d.officecli.ai/install.sh | bash` · Windows: `irm https://d.officecli.ai/install.ps1 | iex`
   - then re-check the version; if still not found, use `~/.local/bin/officecli` by full path.

For officecli syntax use `officecli help <docx|pptx|xlsx> [element]`; don't load the officecli skill.

## Rules

- **Never touch the source file.** `R start` makes `<stem>.review.<ext>` next to it plus a state dir `<stem>.review/`; all edits go to the review copy. The user decides when to replace the original.
- **Write in the source's style.** `R start` prints the style profile (`<stem>.review/profile.json`): which style plays which role (`h1..h9` by numbering depth, `body`, `bullet`/`number` with numId, `caption`, `table` template), `undefined_styles` (pandoc leftovers like `FirstParagraph` — keep using them where the neighbours do, don't "fix" them), fonts/layouts for pptx, number formats for xlsx. New content uses only these roles: no direct font/size/color, no new list numIds, no free textboxes in pptx.
- docx edits are **tracked changes** authored `Claude`; the reviewer accepts/rejects them on the page or in Word.
- After any direct `officecli` write, run `officecli close <work>` before `R` or the page reads the file.
- `R check <work>` before telling the user you are done; fix every drift it reports.

## Flow

1. `R start <file>` → note `work` and the profile. (`--force` restarts from the source and **discards** review edits; ask first.)
2. Do the requested writing (see *Editing* below), then `R check <work>`.
3. Run `R serve <work> --port 8765` (it returns the URL), give the user `http://127.0.0.1:8765/`: the document as officecli renders it plus a review side panel (select to comment, double-click to edit, accept/reject changes, **Gửi cho Claude**).
4. Run `R wait <work>` **in the background** (exits 3 on timeout → just rerun). It prints the feedback file path and a one-line summary (`author`, `counts` per kind); don't read the file.
5. `R apply <work> <feedback file>` — applies edits/comments/replies/resolves/revision decisions as the reviewer (author from the page). Output `{applied, failed, todo}`:
   - `failed`: usually text changed since render or an unmatched anchor — do it by hand with officecli or ask.
   - `todo`: new reviewer comments (`cid`, `quote`, `text`) and free notes; this is what to address. **Batch the whole round:** read what all items need first, then send every edit/add plus every reply and resolve in **one** call (each item rolls back on its own if it fails):
     `echo '[{"kind":"edit","loc":{"path":"/body/p[@paraId=…]"},"new":"…"},{"kind":"reply","cid":"7","text":"Đã sửa: …"},{"kind":"resolve","cid":"7"}, …]' | R apply <work> - --author Claude`
     Comments that are questions or disagreements: reply, leave open.
6. `R check <work>`, then back to step 4 until the user says done. `R stop <work>` at the end.

## Editing (as Claude)

Prefer `R apply … --author Claude` with item JSON (see `R --help` for all kinds) — it plans minimal tracked edits, verifies the result and rolls back per item on failure:

- rewrite a paragraph: `{"kind":"edit","loc":{"path":"/body/p[@paraId=1A2B3C4D]"},"new":"…"}` (only the changed words become ins/del)
- insert: `{"kind":"add","after":"/body/p[@paraId=…]","role":"body|h3|bullet|number|caption","text":"…","level":0}` — style/numbering come from the profile
- comment on a phrase: `{"kind":"comment","loc":{"path":…},"quote":"…","text":"…"}`

Finding things (docx): never read the whole document text at once.
- outline with paragraph indexes: `officecli view <work> outline`; read a range: `officecli view <work> text --start N --end M`
- a chapter = from its heading to the next heading of the same or higher level.
- stable ids: each `view text` line already starts with `[/body/p[@paraId=…]]` — use that path. Use `officecli get` only when properties are needed; avoid `--json` and deep `--depth` (very verbose).
