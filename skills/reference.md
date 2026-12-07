# office-reviewer reference

Read only when SKILL.md sends you here. `R`, `<work>` as defined there.

## Claude chat mode

- **Claude chat** (claude.ai / desktop app with code execution; uploads in `/mnt/user-data/uploads`, deliverables in `/mnt/user-data/outputs`, the user cannot open your localhost): same `start / apply / check`, but no `serve`/`wait`:
  - `cp` the upload into a working dir (e.g. `/home/claude/`) and `R start` there.
  - step 3 → `R export <work> /mnt/user-data/outputs/<stem>.review.html` and copy `<work>` to outputs too. Tell the user: download the HTML, open it in a browser, review, press **Gửi cho Claude** (copies JSON), paste it into the chat.
  - step 4 → the pasted JSON is the feedback: save it to a file and `R apply <work> <file>`.
  - after each round re-export the HTML and re-copy `<work>`; the user's unsent drafts survive in their browser.
- Prerequisite 2 in Claude chat: if the officecli download is blocked, ask the user to allow `d.officecli.ai` (and `github.com`) in the code-execution network settings, then retry.

## Review page controls (step 3)

- bôi đen → 💬 Bình luận · nhấp đúp vào đoạn → sửa trực tiếp (Enter xong, Esc huỷ) · xlsx: bấm ô để sửa giá trị/công thức hoặc bình luận
- thay đổi theo dõi: ✓/✗ · bình luận: Trả lời / Đã xử lý / Mở lại · ghi chú chung · **Gửi cho Claude**
- drafts survive reloads; the page reloads itself when the file changes.

## docx: tables, diagrams, other ops

- tables: `officecli get <work> '/body/tbl[N]' --depth 3`; new tables: clone `roles.table.clone_from` (`officecli add <work> /body --from <path> --after …`) then edit cells — never build tables from scratch.
- diagrams (replaces mermaid images): `officecli add <work> /body --type diagram --after <path> --prop 'text=graph LR; A-->B'` (native shapes).
- other ops (`set`/`add`/`remove`, `--prop revision.author=Claude` for tracking): `officecli help docx`.

## pptx / xlsx

pptx: edit text with `edit` items (`loc: {"path":"/slide[N]/shape[@id=M]","para":k}`); new slides: `officecli add <work> / --from <roles clone_from slide>` then edit placeholders. No tracked changes in pptx; comments are slide comments, replies are appended as `↳ author: text`, resolved ones get the prefix `[Đã xử lý] `.
xlsx: `edit` sets a value, or a formula when `new` starts with `=`; follow the column's number format in the profile. Comments are cell notes; same reply/resolve convention as pptx.

## Limits

- Page is the whole document (≈40 MB HTML for a 250-page docx, ~2 s render); KaTeX/3D content is blocked by the page's CSP (nothing loads from the internet).
- An edit replacing words inside differently formatted runs may take the first run's formatting; inline bold inside a rewritten span may be lost.
- Commenting on a phrase uses a temporary highlight marker; an existing highlight on that exact phrase is removed.
- pptx/xlsx comments have no native threads or resolved state (convention above).
