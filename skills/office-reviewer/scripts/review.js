// Review panel injected into officecli's HTML view. Collects edits/comments/replies/resolves/revision decisions
// into a queue (kept in localStorage) and POSTs it to /api/feedback for the agent to apply.
(async () => {
  const STATIC = !!window.OR_STATE; // exported page (Claude chat): no server, Send hands JSON to the user
  const S = window.OR_STATE || await (await fetch("/api/state")).json();
  const KEY = "office-review:" + S.file;
  let queue = JSON.parse(localStorage.getItem(KEY) || "[]");
  let author = localStorage.getItem("office-review:author") || S.author;
  const save = () => { localStorage.setItem(KEY, JSON.stringify(queue)); renderQueue(); };

  // --- tiny DOM helper (textContent only: comment text is untrusted) ---
  const h = (tag, props = {}, ...kids) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) k.startsWith("on") ? e.addEventListener(k.slice(2), v) : k === "class" ? (e.className = v) : e.setAttribute(k, v);
    for (const c of kids.flat()) if (c != null && c !== false) e.append(c.nodeType ? c : String(c));
    return e;
  };
  const norm = (s) => s.replace(/[ \s]+/g, " ").replace(/​/g, "").trim();
  const textOf = (node) => {
    const c = node.cloneNode(true);
    c.querySelectorAll(".track-del, .w-comment-ref, .or-ui").forEach((x) => x.remove());
    return c.textContent;
  };

  // --- map a DOM node to the officecli location of its paragraph / cell ---
  function target(node) {
    const el = node.nodeType === 1 ? node : node.parentElement;
    if (!el || el.closest("#or-panel")) return null;
    if (S.format === "xlsx") {
      const td = el.closest("td[data-path]");
      return td && /\/[A-Z]+\d+$/.test(td.dataset.path) ? { el: td, loc: { path: td.dataset.path } } : null;
    }
    if (S.format === "pptx") {
      const para = el.closest(".para"), shape = el.closest(".shape[data-path]");
      if (!para || !shape) return null;
      const k = [...shape.querySelectorAll(".para")].indexOf(para) + 1;
      return { el: para, loc: { path: shape.dataset.path, para: k }, x: parseFloat(shape.style.left), y: parseFloat(shape.style.top) };
    }
    const block = el.closest("[data-path]");
    if (!block) return null;
    const p = block.dataset.path;
    if (/\/tc\[\d+\]$/.test(p)) { // table cell: paragraphs are its child blocks
      let child = el;
      while (child.parentElement && child.parentElement !== block) child = child.parentElement;
      if (child === block) return null;
      const paras = [...block.children].filter((c) => /^(DIV|P|H\d)$/.test(c.tagName));
      const k = paras.indexOf(child) + 1;
      return k ? { el: child, loc: { path: `${p}/p[${k}]` } } : null;
    }
    return /^\/body\/p\[\d+\]$/.test(p) ? { el: block, loc: { path: p } } : null;
  }
  const sameLoc = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const jump = (path) => {
    const e = path && (document.querySelector(`[data-path="${CSS.escape(path)}"]`) || document.querySelector(`[data-path^="${CSS.escape(path + "/")}"]`));
    if (!e) return;
    e.scrollIntoView({ block: "center", behavior: "smooth" });
    e.classList.add("or-flash");
    setTimeout(() => e.classList.remove("or-flash"), 1600);
  };

  // officecli's page binds Space/arrows/F on document (slide nav, fullscreen) and preventDefaults them;
  // stop keys typed into our inputs or an edited paragraph at <body>, before they bubble up to it.
  document.body.addEventListener("keydown", (e) => {
    const t = e.target;
    if (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) e.stopPropagation();
  });

  // --- panel ---
  const panel = h("aside", { id: "or-panel", class: "or-ui" });
  document.body.append(panel);
  document.body.classList.add("or-has-panel");
  const qBox = h("div"), revBox = h("div"), comBox = h("div"), composer = h("div");
  const note = h("textarea", { placeholder: "Ghi chú chung cho Claude (vd: viết thêm phần bảo mật, rút gọn mục 3.2…)", rows: 3 });
  const banner = h("div", { class: "or-banner", hidden: "" });
  const authorIn = h("input", { value: author, onchange: (e) => { author = e.target.value.trim() || S.author; localStorage.setItem("office-review:author", author); } });
  let showDone = false;
  // collapsible block; open/closed survives the auto-reload
  const fold = (key, open, summary, ...kids) => {
    const k = "office-review:fold:" + key, d = h("details", {}, h("summary", {}, summary), ...kids);
    d.open = (localStorage.getItem(k) ?? (open ? "1" : "")) === "1";
    // remember only a choice that differs from the default (setting d.open above fires "toggle" too)
    d.addEventListener("toggle", () => d.open === open ? localStorage.removeItem(k) : localStorage.setItem(k, d.open ? "1" : ""));
    return d;
  };

  panel.append(...[
    h("header", {}, h("b", {}, S.file), h("label", {}, "Người review ", authorIn)),
    banner,
    h("p", { class: "or-hint" }, S.format === "xlsx" ? "Bấm vào ô để sửa hoặc bình luận." : "Bôi đen để bình luận · Nhấp đúp để sửa đoạn · Enter để xong, Esc để huỷ."),
    composer,
    h("section", {}, h("h3", {}, "Hàng chờ"), qBox, note,
      h("button", { class: "or-send", onclick: send }, "Gửi cho Claude")),
    S.format === "docx" ? h("section", {}, fold("rev", false, h("h3", {}, `Thay đổi theo dõi (${S.revisions.length})`), revBox)) : null,
    // the checkbox stays out of <summary>: a click there would also fold the section
    h("section", {}, fold("com", false, h("h3", {}, `Bình luận (${S.comments.filter((c) => c.parent == null).length})`),
      h("label", { class: "or-small" }, h("input", { type: "checkbox", onchange: (e) => { showDone = e.target.checked; renderComments(); } }), " hiện đã xử lý"), comBox)),
  ].filter(Boolean));
  window.dispatchEvent(new Event("resize")); // officecli pptx scales slides to .main width; recompute now that the panel narrows it

  const describe = (it) => ({
    edit: () => `✎ Sửa: “${it.new.slice(0, 80)}”`,
    comment: () => `💬 “${(it.quote || "").slice(0, 40)}” — ${it.text}`,
    reply: () => `↳ Trả lời #${it.cid}: ${it.text}`,
    resolve: () => `${it.done ? "✓ Đóng" : "↺ Mở lại"} bình luận #${it.cid}`,
    revision: () => `${it.action === "accept" ? "✓ Chấp nhận" : "✗ Từ chối"} thay đổi #${it.rid}`,
    note: () => `📝 ${it.text}`,
  }[it.kind] || (() => it.kind))();

  function renderQueue() {
    qBox.replaceChildren(...(queue.length ? queue.map((it, i) =>
      h("div", { class: "or-item" }, h("span", { onclick: () => jump(it.loc?.path) }, describe(it)),
        h("button", { class: "or-x", title: "Bỏ", onclick: () => { queue.splice(i, 1); save(); } }, "×"))) : [h("p", { class: "or-muted" }, "Chưa có gì.")]));
  }
  const enqueue = (it, replaceWhere) => {
    if (replaceWhere) queue = queue.filter((q) => !replaceWhere(q));
    if (it) queue.push(it);
    save();
  };

  function renderRevisions() {
    const rows = []; // a deletion followed by an insertion at the same anchor by the same author is one replacement row
    S.revisions.forEach((r) => {
      const p = rows.at(-1);
      if (r.type === "ins" && p?.length === 1 && p[0].type === "del" && p[0].anchor === r.anchor && p[0].author === r.author) p.push(r);
      else rows.push([r]);
    });
    revBox.replaceChildren(...(rows.length ? rows.map((rs) => {
      const [r] = rs, mine = (q) => q.kind === "revision" && rs.some((x) => x.rid === q.rid);
      const mq = queue.filter(mine), queued = mq.length === rs.length && mq.every((q) => q.action === mq[0].action) ? mq[0] : null;
      const decide = (action) => {
        enqueue(null, mine);
        if (queued?.action !== action) rs.forEach((x) => enqueue({ kind: "revision", rid: x.rid, action }));
      };
      return h("div", { class: `or-rev or-${r.type}` },
        h("div", { class: "or-meta", onclick: () => jump(r.anchor) }, rs.length > 1 ? `Thay thế · ${r.author} · ${r.date}` : `${{ del: "Xoá", ins: "Thêm", paraMarkIns: "Thêm đoạn", paraMarkDel: "Xoá đoạn" }[r.type] || r.type} · ${r.author} · ${r.date}`),
        h("div", { class: "or-text", onclick: () => jump(r.anchor) }, rs.map((x) => x.text || "(định dạng)").join(" → ")),
        h("button", { class: queued?.action === "accept" ? "on" : "", onclick: () => { decide("accept"); renderRevisions(); } }, "✓ Chấp nhận"),
        h("button", { class: queued?.action === "reject" ? "on" : "", onclick: () => { decide("reject"); renderRevisions(); } }, "✗ Từ chối"));
    }) : [h("p", { class: "or-muted" }, "Không có.")]));
  }

  function renderComments() {
    const kids = (id) => S.comments.filter((c) => c.parent != null && String(c.parent) === String(id));
    const roots = S.comments.filter((c) => c.parent == null && (showDone || !c.done));
    comBox.replaceChildren(...(roots.length ? roots.map((c) => {
      const replyIn = h("textarea", { rows: 2, placeholder: "Trả lời…", hidden: "" });
      const queuedResolve = queue.find((q) => q.kind === "resolve" && String(q.cid) === String(c.cid));
      // the whole card jumps to the comment, except its controls
      return h("div", { class: "or-thread" + (c.done ? " or-done" : ""), onclick: (e) => e.target.closest("button, textarea, summary") || jump(c.anchor) },
        ...((msgs) => [msgs[0], msgs.length > 1 && fold("r" + c.cid, false, `${msgs.length - 1} trả lời`, msgs.slice(1))])(
          [c, ...kids(c.cid)].map((m, i) => h("div", { class: i ? "or-reply" : "" },
            h("div", { class: "or-meta" }, `${m.author} · ${m.date}${i === 0 && c.done ? " · đã xử lý" : ""}`), h("div", { class: "or-text" }, m.text)))),
        replyIn,
        h("button", { onclick: () => {
          if (replyIn.hidden) return (replyIn.hidden = false, replyIn.focus());
          if (replyIn.value.trim()) enqueue({ kind: "reply", cid: c.cid, text: replyIn.value.trim() });
          replyIn.value = ""; replyIn.hidden = true;
        } }, "Trả lời"),
        h("button", { class: queuedResolve ? "on" : "", onclick: () => {
          enqueue(queuedResolve ? null : { kind: "resolve", cid: c.cid, done: !c.done }, (q) => q.kind === "resolve" && String(q.cid) === String(c.cid));
          renderComments();
        } }, c.done ? "Mở lại" : "Đã xử lý"));
    }) : [h("p", { class: "or-muted" }, "Không có bình luận mở.")]));
  }

  // --- new comment from a selection (docx/pptx) or a cell (xlsx) ---
  function openComposer(t, quote = "", prefix = "", suffix = "") {
    const box = h("textarea", { rows: 3, placeholder: "Nội dung bình luận…" });
    const valueIn = S.format === "xlsx" ? h("input", { value: t.el.dataset.formula || textOf(t.el).trim() }) : null;
    composer.replaceChildren(h("div", { class: "or-composer" },
      h("div", { class: "or-meta" }, S.format === "xlsx" ? `Ô ${t.loc.path}${quote ? `: “${quote.slice(0, 120)}”` : ""}` : `Bình luận cho: “${quote.slice(0, 120)}”`),
      valueIn && h("label", {}, "Giá trị / công thức ", valueIn,
        h("button", { onclick: () => {
          const v = valueIn.value;
          enqueue({ kind: "edit", loc: t.loc, old: textOf(t.el).trim(), new: v }, (q) => q.kind === "edit" && sameLoc(q.loc, t.loc));
          t.el.classList.add("or-edited");
        } }, "Lưu sửa")),
      box,
      h("button", { onclick: () => {
        if (!box.value.trim()) return;
        enqueue({ kind: "comment", loc: t.loc, quote, prefix, suffix, text: box.value.trim(), x: t.x, y: t.y });
        t.el.classList.add("or-commented");
        composer.replaceChildren();
      } }, "Thêm bình luận"),
      h("button", { onclick: () => composer.replaceChildren() }, "Huỷ")));
    (quote ? box : valueIn || box).focus();
  }

  const fab = h("button", { id: "or-fab", class: "or-ui", hidden: "" }, "💬 Bình luận");
  document.body.append(fab);
  let pending = null;
  document.addEventListener("mouseup", (e) => {
    if (e.target === fab) return;
    const sel = getSelection();
    fab.hidden = true;
    if (S.format === "xlsx" || sel.isCollapsed) return;
    const r = sel.getRangeAt(0), t = target(r.startContainer);
    if (!t || !t.el.contains(r.endContainer) || t.el.isContentEditable) return;
    const quote = sel.toString();
    const pre = document.createRange();
    pre.setStart(t.el, 0); pre.setEnd(r.startContainer, r.startOffset);
    const div = h("div"); div.append(pre.cloneContents());
    const full = textOf(t.el), before = textOf(div);
    pending = [t, quote, before.slice(-40), full.slice(before.length + quote.length, before.length + quote.length + 40)];
    const rect = r.getBoundingClientRect();
    Object.assign(fab.style, { top: `${rect.bottom + scrollY + 6}px`, left: `${rect.left + scrollX}px` });
    fab.hidden = false;
  });
  fab.addEventListener("click", () => { fab.hidden = true; openComposer(...pending); });

  // --- in-place edits ---
  if (S.format === "xlsx") {
    document.addEventListener("click", (e) => {
      const t = target(e.target), s = getSelection();
      // text selected inside this one cell → comment on the cell quoting that text
      if (t) openComposer(t, !s.isCollapsed && t.el.contains(s.anchorNode) && t.el.contains(s.focusNode) ? s.toString().trim() : "");
    });
  } else {
    document.addEventListener("dblclick", (e) => {
      const t = target(e.target);
      if (!t || t.el.isContentEditable) return;
      const el = t.el;
      el.dataset.orOrig ??= textOf(el);
      const html = el.innerHTML;
      el.contentEditable = "true";
      el.classList.add("or-editing");
      el.focus();
      const done = (cancel) => {
        el.contentEditable = "false";
        el.classList.remove("or-editing");
        el.removeEventListener("keydown", onKey);
        if (cancel) el.innerHTML = html;
        const now = textOf(el), orig = el.dataset.orOrig;
        const changed = norm(now) !== norm(orig);
        enqueue(changed ? { kind: "edit", loc: t.loc, old: orig, new: now } : null, (q) => q.kind === "edit" && sameLoc(q.loc, t.loc));
        el.classList.toggle("or-edited", changed);
      };
      const onKey = (k) => {
        if (k.key === "Enter" && !k.shiftKey) { k.preventDefault(); el.blur(); }
        if (k.key === "Escape") { k.preventDefault(); done(true); }
      };
      el.addEventListener("keydown", onKey);
      el.addEventListener("blur", () => el.isContentEditable && done(false), { once: true });
    });
  }

  async function send() {
    if (note.value.trim()) queue.push({ kind: "note", text: note.value.trim() });
    if (!queue.length) return;
    const payload = JSON.stringify({ version: S.version, author, items: queue });
    if (STATIC) {
      const box = h("textarea", { rows: 6, readonly: "" }, payload);
      banner.hidden = false;
      banner.replaceChildren("Đã chép JSON. Dán vào khung chat với Claude (nếu chưa chép được: bấm vào ô dưới, Ctrl/⌘+A rồi Ctrl/⌘+C).", box,
        h("button", { onclick: () => { queue = []; note.value = ""; save(); banner.hidden = true; } }, "Đã dán xong — xoá hàng chờ"));
      box.select();
      try { await navigator.clipboard.writeText(payload); } catch { document.execCommand("copy"); }
      return;
    }
    const res = await fetch("/api/feedback", { method: "POST", headers: { "Content-Type": "application/json" }, body: payload });
    if (!res.ok) return alert("Gửi lỗi: " + (await res.text()));
    queue = []; note.value = ""; save();
    banner.hidden = false; banner.replaceChildren("Đã gửi. Claude đang xử lý — trang sẽ tự tải lại khi tài liệu được cập nhật.");
  }

  // reload when the agent writes the file; keep drafts (they live in localStorage)
  if (!STATIC) setInterval(async () => {
    try {
      const { version, busy, unread } = await (await fetch("/api/version")).json();
      if (unread) {
        banner.hidden = false;
        return banner.replaceChildren("⚠ Claude chưa nhận phản hồi (không có lệnh wait đang chạy). Hãy nhắn Claude chạy lại R wait.");
      }
      if (version === S.version || busy) return; // busy: the agent is still writing
      // don't reload over unsent text: queue, inline edits, or a half-typed comment/reply/note
      const typing = [...document.querySelectorAll("textarea:not([readonly])")].some((t) => t.value.trim())
        || ["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName);
      if (!queue.length && !typing && !document.querySelector("[contenteditable=true]")) return location.reload();
      banner.hidden = false;
      banner.replaceChildren("Tài liệu vừa được cập nhật. ", h("button", { onclick: () => location.reload() }, "Tải lại (giữ hàng chờ)"));
    } catch { /* server stopped */ }
  }, 2000);

  renderQueue(); renderRevisions(); renderComments();
})();
