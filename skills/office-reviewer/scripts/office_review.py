#!/usr/bin/env python3
"""Review .docx / .pptx / .xlsx in a browser page rendered by officecli, apply feedback in place.

  start   <file>                 make the working copy <stem>.review.<ext> + style profile (source never touched)
  serve   <work> [--port N]      review page on http://127.0.0.1:N (detaches; returns the URL)
  stop    <work>                 stop the review server
  export  <work> <out.html>      self-contained review page (no server; Send = copy JSON to paste back), for Claude chat
  wait    <work> [--timeout S]   block until the reviewer clicks Send; print the feedback file path + a one-line summary
  apply   <work> <items.json|->  apply feedback/edit items (docx edits become tracked changes)
  check   <work>                 report content that drifts from the source's style profile
  profile <file>                 (re)build the style profile only

Item kinds (JSON list, or {"items": [...]}):
  edit     {"loc": LOC, "old": "...", "new": "..."}       docx/pptx paragraph text, xlsx cell value (=... is a formula)
  comment  {"loc": LOC, "quote": "...", "prefix": "...", "suffix": "...", "text": "...", "x": pt, "y": pt}
  reply    {"cid": "...", "text": "..."}
  resolve  {"cid": "...", "done": true|false}
  revision {"rid": "...", "action": "accept"|"reject"}  docx only
  add      {"after": PATH, "role": "body|h1..h9|bullet|number|caption", "text": "...", "level": 0}  docx only
  note     {"text": "..."}                                  free-form instruction, passed through to the agent
LOC is {"path": "/body/p[@paraId=X]" or any officecli path to a paragraph, e.g. "/body/table[2]/tr[1]/tc[1]/p[1]"}
     | {"path": "/slide[N]/shape[@id=M]", "para": k} | {"path": "/Sheet1/B2"}
"""
import argparse
import collections
import datetime as dt
import difflib
import getpass
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from html import escape as html_escape
from pathlib import Path

HERE = Path(__file__).parent
OC = shutil.which("officecli") or str(Path.home() / ".local/bin/officecli")
MARKERS = ["darkMagenta", "darkCyan", "darkYellow", "darkRed", "darkGreen", "darkBlue", "lightGray"]
DIRECT_KEYS = re.compile(r"^(font(\..*)?|size|color)$")  # run props that bypass the style system
HEADING = re.compile(r"^heading\s*(\d)$", re.I)
NUMBERED = re.compile(r"^(\d+(?:\.\d+)*)\.?\s")


class OcError(RuntimeError):
    pass


# --- officecli ---------------------------------------------------------------


def oc(*args: str, check: bool = True):
    """Run officecli with --json; return the envelope's data (or the whole envelope when there is no data)."""
    res = subprocess.run([OC, *args, "--json"], capture_output=True, text=True)
    try:
        env = json.loads(res.stdout)
    except json.JSONDecodeError:
        env = {"success": res.returncode == 0, "message": (res.stdout + res.stderr).strip()}
    if check and (res.returncode == 1 or env.get("success") is False):
        err = env.get("error") or env.get("message") or res.stderr.strip()
        raise OcError(f"officecli {' '.join(args[:2])}: {err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)}")
    data = env.get("data") if isinstance(env, dict) else None
    return data if isinstance(data, (dict, list)) else env  # string data: keep envelope (it carries "matched")


def oc_get(file: str, path: str, depth: int = 0) -> dict:
    args = ["get", file, path] + (["--depth", str(depth)] if depth else [])
    return oc(*args)["results"][0]


def oc_query(file: str, selector: str) -> list:
    data = oc("query", file, selector, check=False)
    return data.get("results", []) if isinstance(data, dict) else []


def oc_close(file: str) -> None:
    subprocess.run([OC, "close", file], capture_output=True)


def matched(data) -> int:
    return data.get("matched", 0) if isinstance(data, dict) else 0


# --- paths & state -----------------------------------------------------------


def kind_of(file: Path) -> str:
    ext = file.suffix.lower().lstrip(".")
    if ext not in ("docx", "pptx", "xlsx"):
        sys.exit(f"unsupported file type: {file.name}")
    return ext


def work_path(src: Path) -> Path:
    return src.with_name(f"{src.stem}.review{src.suffix}")


def state_dir(work: Path) -> Path:
    stem = work.stem.removesuffix(".review")
    d = work.with_name(f"{stem}.review")
    d.mkdir(exist_ok=True)
    return d


def source_of(work: Path) -> Path:
    f = state_dir(work) / "source.txt"
    if not f.exists():
        sys.exit(f"{work} is not a review copy; run `start` on the source file first")
    return Path(f.read_text().strip())


def version(work: Path) -> str:
    return str(work.stat().st_mtime_ns)


def default_author() -> str:
    try:
        name = subprocess.run(["git", "config", "user.name"], capture_output=True, text=True).stdout.strip()
    except OSError:
        name = ""
    return name or getpass.getuser()


def walk(node: dict, fn) -> None:
    fn(node)
    for c in node.get("children") or []:
        walk(c, fn)


def para_id(path: str):
    m = re.findall(r"paraId=([0-9A-Fa-f]+)", path or "")
    return m[-1] if m else None


# --- profile -----------------------------------------------------------------


def profile_docx(file: str) -> dict:
    styles = {}
    for s in oc_get(file, "/styles", 1).get("children", []):
        f = s.get("format", {})
        if s.get("type") == "style" and f.get("styleId"):
            styles[f["styleId"]] = {"name": f.get("name", ""), "type": f.get("type", "")}
    body = oc_get(file, "/body", 1)
    paras = [c for c in body.get("children", []) if c["type"] == "paragraph"]
    tables = [(i + 1, c) for i, c in enumerate([c for c in body.get("children", []) if c["type"] == "table"])]
    use = collections.Counter(p.get("format", {}).get("styleId", "") for p in paras)
    heads = collections.defaultdict(collections.Counter)  # styleId -> numbering depth counts
    lists = collections.defaultdict(collections.Counter)  # bullet|number -> (styleId, numId, level)
    body_c, caption_c = collections.Counter(), collections.Counter()
    for p in paras:
        f, text = p.get("format", {}), p.get("text", "")
        sid = f.get("styleId", "")
        name = styles.get(sid, {}).get("name") or f.get("styleName", sid)
        if not text.strip():
            continue  # image holders, spacers: say nothing about the role
        if HEADING.match(name) or HEADING.match(sid.replace("Heading", "heading ")):
            m = NUMBERED.match(text)
            heads[sid][m.group(1).count(".") + 1 if m else 0] += 1
        elif f.get("numId"):
            role = "bullet" if f.get("listStyle") == "bullet" else "number"
            lists[role][(sid, f["numId"], int(f.get("numLevel", 0)))] += 1
        elif "caption" in name.lower():
            caption_c[sid] += 1
        elif len(text) >= 60:
            body_c[sid] += 1
    roles = {}
    for sid, depths in heads.items():  # numbered text decides the level: "1.2.3." is h3 whatever the style name says
        name = styles.get(sid, {}).get("name") or sid
        outline = int(HEADING.match(name).group(1)) if HEADING.match(name) else 9
        depth = max((d for d in depths if d), key=lambda d: depths[d], default=outline)
        cur = roles.get(f"h{depth}")
        if not cur or sum(depths.values()) > cur["count"]:
            roles[f"h{depth}"] = {"style": sid, "count": sum(depths.values())}
    if body_c:
        sid, n = body_c.most_common(1)[0]
        roles["body"] = {"style": sid, "count": n}
    if caption_c:
        sid, n = caption_c.most_common(1)[0]
        roles["caption"] = {"style": sid, "count": n}
    for role, c in lists.items():
        (sid, num, _), n = c.most_common(1)[0]
        levels = sorted({lv for (s, nm, lv) in c if nm == num})
        roles[role] = {"style": sid, "numId": num, "levels": levels, "count": sum(c.values())}
    tbl = collections.Counter()
    for i, t in tables:
        f = t.get("format", {})
        tbl[(f.get("style", ""), f.get("tblLook", ""), bool(f.get("firstRow")))] += 1
    if tbl:
        (style, look, first), n = tbl.most_common(1)[0]
        sample = next(i for i, t in tables if (t["format"].get("style", ""), t["format"].get("tblLook", ""), bool(t["format"].get("firstRow"))) == (style, look, first))
        roles["table"] = {"style": style, "tblLook": look, "firstRow": first, "count": n, "clone_from": f"/body/tbl[{sample}]"}
    used = {s for s in use if s}
    return {
        "format": "docx",
        "roles": roles,
        "heading_styles": {sid: {str(k): v for k, v in sorted(d.items())} for sid, d in sorted(heads.items())},  # numbering depth -> count; 0 = unnumbered
        "styles_used": dict(use.most_common()),
        "undefined_styles": sorted(s for s in used if s not in styles),
        "num_ids": sorted({p["format"]["numId"] for p in paras if p.get("format", {}).get("numId")}),
        "para_ids": sorted({para_id(p["path"]) for p in paras if para_id(p["path"])}),
    }


def profile_pptx(file: str) -> dict:
    root = oc_get(file, "/", 1)
    layouts, fonts, sizes, sample = collections.Counter(), collections.Counter(), collections.Counter(), {}
    shape_ids = []
    for s in root.get("children", []):
        if s["type"] != "slide":
            continue
        lay = s.get("format", {}).get("layout", "")
        layouts[lay] += 1
        sample.setdefault(lay, s["path"])

        def visit(n, slide=s["path"]):
            f = n.get("format", {})
            if n["type"] in ("shape", "title", "textbox", "placeholder") and "id" in f:
                shape_ids.append(f"{slide}/shape[@id={f['id']}]")
            if n["type"] == "run":
                fonts[f.get("font") or f.get("effective.font", "")] += 1
                sizes[f.get("size") or f.get("effective.size", "")] += 1

        walk(oc_get(file, s["path"], 4), visit)
    return {
        "format": "pptx",
        "slide_size": [root["format"].get("slideWidth"), root["format"].get("slideHeight")],
        "default_font": root["format"].get("defaultFont"),
        "layouts": dict(layouts.most_common()),
        "clone_from": sample,
        "fonts": [f for f, _ in fonts.most_common() if f],
        "sizes": [s for s, _ in sizes.most_common() if s],
        "shape_ids": shape_ids,
    }


def profile_xlsx(file: str) -> dict:
    root = oc_get(file, "/", 1)
    sheets = {}
    for s in root.get("children", []):
        if s["type"] != "sheet" and not s["path"].count("/") == 1:
            continue
        name = s["path"].strip("/")
        cols = collections.defaultdict(collections.Counter)
        fonts = collections.Counter()

        def visit(n):
            f = n.get("format", {})
            if n["type"] == "cell":
                col = re.sub(r"\d", "", n["path"].rsplit("/", 1)[-1])
                cols[col][f.get("numFmt") or f.get("numberFormat") or "General"] += 1
                fonts[f.get("font") or f.get("font.name") or ""] += 1

        walk(oc_get(file, s["path"], 2), visit)
        sheets[name] = {"num_formats": {c: v.most_common(1)[0][0] for c, v in cols.items()}, "fonts": [f for f, _ in fonts.most_common(3) if f]}
    return {"format": "xlsx", "sheets": sheets}


def build_profile(file: Path) -> dict:
    fn = {"docx": profile_docx, "pptx": profile_pptx, "xlsx": profile_xlsx}[kind_of(file)]
    prof = fn(str(file))
    prof["source"] = str(file)
    return prof


# --- edit planning (pure; unit-tested) ---------------------------------------

TOKEN = re.compile(r"\w+|\s+|[^\w\s]")
SENTENCE_END = re.compile(r"[.!?;:](?=\s|$)|\n")  # dots inside 1.2.3 / 1.000 don't match


def esc(s: str) -> str:
    """Escape a literal for both Python re and .NET regex (officecli)."""
    return "".join("\\" + ch if ch in r"\.^$|?*+()[]{}" else ch for ch in s)


def unique_regex(cur: str, c1: int, c2: int) -> str:
    """Regex matching cur[c1:c2] exactly once in cur, using the least lookbehind/lookahead context."""
    chunk = esc(cur[c1:c2])
    for k in range(0, len(cur) + 1):
        left, right = cur[max(0, c1 - k):c1], cur[c2:c2 + k]
        pat = (f"(?<={esc(left)})" if left else "") + chunk + (f"(?={esc(right)})" if right else "")
        hits = [m.start() for m in re.finditer(pat, cur)]
        if hits == [c1]:
            return pat
    raise ValueError("no unique context")  # unreachable: k = len(cur) pins the position


def plan_edit(cur: str, new: str, tracked: bool) -> list[dict]:
    """Turn cur -> new into ops, right to left so each op's context reflects the text it will run against.
    tracked=False (pptx) widens pure insertions to replace an adjacent token: no ins-run support there."""
    if cur == new:
        return []
    if not cur:
        return [{"op": "set_text", "text": new}]
    a, b = TOKEN.findall(cur), TOKEN.findall(new)
    pos_a = [0]
    for t in a:
        pos_a.append(pos_a[-1] + len(t))
    pos_b = [0]
    for t in b:
        pos_b.append(pos_b[-1] + len(t))
    ops = []
    hunks = []  # [i1, i2, j1, j2]; hunks separated by no sentence boundary merge, first change to last
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if hunks and not SENTENCE_END.search(cur[pos_a[hunks[-1][1]]:pos_a[i1]]):
            hunks[-1][1], hunks[-1][3] = i2, j2
        else:
            hunks.append([i1, i2, j1, j2])
    for i1, i2, j1, j2 in reversed(hunks):
        c1, c2, text = pos_a[i1], pos_a[i2], new[pos_b[j1]:pos_b[j2]]
        if c1 == c2 and not tracked:  # widen insertion onto the neighbouring token
            if i1 > 0:
                c1, text = pos_a[i1 - 1], a[i1 - 1] + text
            else:
                c2, text = pos_a[i1 + 1], text + a[i1]
        if c1 == c2:
            if c1 > 0:
                anchor = next(cur[c1 - k:c1] for k in range(1, c1 + 1) if cur.find(cur[c1 - k:c1]) == c1 - k)
                ops.append({"op": "insert_after", "anchor": anchor, "text": text})
            else:
                ops.append({"op": "insert_before", "anchor": cur[:1], "text": text})
        else:
            ops.append({"op": "replace", "regex": unique_regex(cur, c1, c2), "text": text})
        cur = cur[:c1] + text + cur[c2:]
    assert cur == new, "plan does not reproduce the target text"
    return ops


def locate_quote(text: str, quote: str, prefix: str = "", suffix: str = "") -> int:
    """Start offset of the occurrence of quote whose surroundings best match prefix/suffix; -1 if absent."""
    best, best_score = -1, -1
    for m in re.finditer(esc(quote), text):
        before, after = text[:m.start()], text[m.end():]
        score = len(os.path.commonprefix([before[::-1], prefix[::-1]])) + len(os.path.commonprefix([after, suffix]))
        if score > best_score:
            best, best_score = m.start(), score
    return best


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace(" ", " ").replace("​", "")).strip()


# --- apply -------------------------------------------------------------------


class Applier:
    def __init__(self, work: Path, author: str):
        self.work, self.file, self.author = work, str(work), author
        self.kind = kind_of(work)
        self._marker = None

    # docx locations -> concrete paragraph path
    def resolve(self, loc: dict) -> tuple[str, str]:
        """Return (stable paragraph path, current text). Positional page paths become paraId paths here."""
        path = loc["path"]
        if self.kind == "pptx" and loc.get("para"):
            path = f"{path}/paragraph[{int(loc['para'])}]"
        node = oc_get(self.file, path)
        return node.get("path") or path, node.get("text", "")

    def marker(self) -> str:
        if not self._marker:
            oc_close(self.file)
            with zipfile.ZipFile(self.work) as z:
                xml = z.read("word/document.xml").decode()
            self._marker = next(c for c in MARKERS if f'w:highlight w:val="{c}"' not in xml)
        return self._marker

    def edit(self, it: dict) -> str:
        if self.kind == "xlsx":
            new = it["new"]
            prop = f"formula={new[1:]}" if new.startswith("=") else f"value={new}"
            oc("set", self.file, it["loc"]["path"], "--prop", prop)
            return f"{it['loc']['path']} = {new}"
        path, cur = self.resolve(it["loc"])
        if "old" in it and norm(it["old"]) != norm(cur):
            raise OcError(f"text at {path} changed since the page was rendered; re-read it and edit by hand")
        tracked = self.kind == "docx"
        rev = ["--prop", f"revision.author={self.author}"] if tracked else []
        for op in plan_edit(cur, it["new"], tracked):
            if op["op"] == "replace":
                # officecli reads a bare `--replace=` as a missing value; an empty one must be its own argument
                repl = [f"--replace={op['text']}"] if op["text"] else ["--replace", ""]
                n = matched(oc("set", self.file, path, "--find", op["regex"], "--prop", "regex=true", *repl, *rev))
                if n != 1:
                    raise OcError(f"edit at {path}: pattern matched {n} times")
            elif op["op"] == "set_text":
                oc("set", self.file, path, "--prop", f"text={op['text']}")
            else:
                where = "--after" if op["op"] == "insert_after" else "--before"
                oc("add", self.file, path, "--type", "run", where, f"find:{op['anchor']}", "--prop", f"text={op['text']}",
                   *(["--prop", "revision.type=ins"] + rev if tracked else []))
        got = oc_get(self.file, path).get("text", "")
        if norm(got) != norm(it["new"]):
            raise OcError(f"edit at {path} produced {got[:80]!r}")
        return path

    def comment(self, it: dict) -> str:
        text = it["text"]
        if self.kind == "xlsx":
            path = it["loc"]["path"]
            if it.get("quote"):  # Excel comments belong to the whole cell; keep which sentence was meant
                text = f"«{it['quote']}» — {text}"
            existing = [c for c in oc_query(self.file, "comment") if c.get("format", {}).get("ref") == path.rsplit("/", 1)[-1]]
            if existing:
                self._append(existing[0]["path"], f"{self.author}: {text}")
                return existing[0]["path"]
            oc("add", self.file, path, "--type", "comment", "--prop", f"text={text}", "--prop", f"author={self.author}")
            return self._last_comment()
        if self.kind == "pptx":
            slide = re.match(r"/slide\[\d+\]", it["loc"]["path"]).group(0)
            quote = it.get("quote")
            body = f"«{quote}» — {text}" if quote else text
            props = ["--prop", f"text={body}", "--prop", f"author={self.author}"]
            for k in ("x", "y"):
                if it.get(k) is not None:
                    props += ["--prop", f"{k}={float(it[k]):.1f}pt"]
            oc("add", self.file, slide, "--type", "comment", *props)
            return self._last_comment()
        path, cur = self.resolve(it["loc"])
        quote = it.get("quote") or ""
        start = locate_quote(cur, quote, it.get("prefix", ""), it.get("suffix", "")) if quote else -1
        props = ["--prop", f"text={text}", "--prop", f"author={self.author}"]
        if start < 0:  # whole paragraph
            oc("add", self.file, path, "--type", "comment", *props)
            return self._last_comment()
        color = self.marker()
        regex = unique_regex(cur, start, start + len(quote))
        if matched(oc("set", self.file, path, "--find", regex, "--prop", "regex=true", "--prop", f"highlight={color}")) != 1:
            raise OcError(f"comment anchor not found at {path}: {quote[:60]!r}")
        runs = [c for c in oc_get(self.file, path, 1).get("children", []) if c.get("format", {}).get("highlight") == color]
        oc("add", self.file, runs[0]["path"], "--type", "comment", *props)
        cid = self._last_comment()
        num = oc_get(self.file, cid)["format"]["id"]
        pid = para_id(oc_get(self.file, path)["path"]) or para_id(path)
        if len(runs) > 1 and pid:  # stretch the range end over every run of the quote
            oc("raw-set", self.file, "/document", "--xpath", f"//w:commentRangeEnd[@w:id='{num}']", "--action", "remove")
            oc("raw-set", self.file, "/document", "--xpath",
               f"(//w:p[@w14:paraId='{pid}']//w:r[w:rPr/w:highlight[@w:val='{color}']])[last()]",
               "--action", "insertafter", "--xml", f'<w:commentRangeEnd w:id="{num}"/>')
        oc("raw-set", self.file, "/document", "--xpath", f"//w:highlight[@w:val='{color}']", "--action", "remove")
        return f"/comments/comment[@commentId={num}]"

    def _last_comment(self) -> str:
        found = oc_query(self.file, "comment")
        return found[-1]["path"] if found else ""

    def _append(self, cpath: str, line: str) -> None:
        old = oc_get(self.file, cpath).get("text", "")
        oc("set", self.file, cpath, "--prop", f"text={old}\n{line}")

    def reply(self, it: dict) -> str:
        cid = str(it["cid"])
        if self.kind != "docx":
            self._append(cid, f"↳ {self.author}: {it['text']}")
            return cid
        c = oc_get(self.file, f"/comments/comment[@commentId={cid}]")
        anchor = c["format"].get("anchoredTo")
        if not anchor:
            raise OcError(f"comment {cid} has no anchor")
        oc("add", self.file, anchor, "--type", "comment", "--prop", f"text={it['text']}",
           "--prop", f"author={self.author}", "--prop", f"parentId={cid}")
        return self._last_comment()

    def resolve_comment(self, it: dict) -> str:
        cid, done = str(it["cid"]), bool(it.get("done", True))
        if self.kind == "docx":
            oc("set", self.file, f"/comments/comment[@commentId={cid}]", "--prop", f"done={str(done).lower()}")
            return cid
        tag = "[Đã xử lý] "
        text = oc_get(self.file, cid).get("text", "")
        new = (tag + text.removeprefix(tag)) if done else text.removeprefix(tag)
        if new != text:
            oc("set", self.file, cid, "--prop", f"text={new}")
        return cid

    def revision(self, it: dict) -> str:
        if self.kind != "docx":
            raise OcError("revisions exist only in docx")
        oc("set", self.file, f"/revision[@id={it['rid']}]", "--prop", f"revision.action={it['action']}")
        return str(it["rid"])

    def add(self, it: dict) -> str:
        if self.kind != "docx":
            raise OcError("`add` is docx only; for pptx/xlsx clone an existing slide/row with officecli add --from")
        prof = json.loads((state_dir(self.work) / "profile.json").read_text())
        role = prof["roles"].get(it["role"])
        if not role:
            raise OcError(f"role {it['role']!r} not in profile; known: {', '.join(prof['roles'])}")
        props = ["--prop", f"text={it['text']}", "--prop", f"style={role['style']}",
                 "--prop", "revision.type=ins", "--prop", f"revision.author={self.author}"]
        if "numId" in role:
            props += ["--prop", f"numId={role['numId']}", "--prop", f"numLevel={int(it.get('level', 0))}"]
        data = oc("add", self.file, "/body", "--type", "paragraph", "--after", it["after"], *props)
        m = re.search(r"at (\S+)", data.get("message", "") if isinstance(data, dict) else str(data))
        return m.group(1) if m else ""

    def run(self, items: list) -> dict:
        out = {"applied": [], "failed": [], "todo": []}
        fns = {"edit": self.edit, "comment": self.comment, "reply": self.reply, "resolve": self.resolve_comment,
               "revision": self.revision, "add": self.add}
        for it in items:
            k = it.get("kind")
            if k == "note":
                out["todo"].append({"kind": "note", "text": it.get("text", "")})
                continue
            if k not in fns:
                out["failed"].append({"item": it, "error": f"unknown kind {k!r}"})
                continue
            oc_close(self.file)
            snapshot = self.work.read_bytes()  # per-item rollback: a failed item leaves no half-edit behind
            try:
                ref = fns[k](it)
                out["applied"].append({"kind": k, "ref": ref})
                if k == "comment" and self.author != "Claude":
                    out["todo"].append({"kind": "comment", "cid": ref.split("=")[-1].rstrip("]") if self.kind == "docx" else ref,
                                        "text": it["text"], "quote": it.get("quote", ""), "loc": it.get("loc")})
            except (OcError, KeyError, ValueError, StopIteration) as e:
                oc_close(self.file)
                self.work.write_bytes(snapshot)
                out["failed"].append({"item": it, "error": str(e)})
        oc_close(self.file)
        if self.kind != "xlsx" and out["applied"]:
            v = oc("validate", self.file, check=False)
            if isinstance(v, dict) and v.get("success") is False:
                out["validate"] = v.get("message") or v.get("error")
        return out


# --- drift check -------------------------------------------------------------


def check(work: Path) -> list[str]:
    prof = json.loads((state_dir(work) / "profile.json").read_text())
    f, problems = str(work), []
    if prof["format"] == "docx":
        known, old_ids, nums = set(prof["styles_used"]), set(prof["para_ids"]), set(prof["num_ids"])
        body = oc_get(f, "/body", 2)
        for p in body.get("children", []):
            if p["type"] != "paragraph":
                continue
            pf, pid = p.get("format", {}), para_id(p["path"])
            sid = pf.get("styleId", "")
            if sid not in known:
                problems.append(f"{p['path']}: style {sid!r} is not used anywhere in the source")
            if pf.get("numId") and pf["numId"] not in nums:
                problems.append(f"{p['path']}: list numId {pf['numId']} is new; reuse {sorted(nums)[:5]}")
            if pid in old_ids:
                continue
            for r in p.get("children", []):
                direct = {k: v for k, v in r.get("format", {}).items() if DIRECT_KEYS.match(k)}
                if direct:
                    problems.append(f"{r['path']}: direct formatting {direct}; use a style from the profile")
    elif prof["format"] == "pptx":
        old, fonts = set(prof["shape_ids"]), set(prof["fonts"])
        for s in oc_get(f, "/", 1).get("children", []):
            if s["type"] != "slide":
                continue

            def visit(n, slide=s["path"]):
                nf = n.get("format", {})
                if n["type"] == "textbox" and f"{slide}/shape[@id={nf.get('id')}]" not in old:
                    problems.append(f"{slide}/shape[@id={nf.get('id')}]: new free textbox; prefer a layout placeholder")
                if n["type"] == "run" and nf.get("font") and nf["font"] not in fonts:
                    problems.append(f"{n['path']}: font {nf['font']!r} not used in the source ({', '.join(sorted(fonts))})")

            walk(oc_get(f, s["path"], 4), visit)
    oc_close(f)
    return problems


# --- review server -----------------------------------------------------------

CSP = "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:"  # nothing leaves the machine


def doc_state(work: Path, author: str) -> dict:
    f, kind = str(work), kind_of(work)
    st = {"format": kind, "version": version(work), "author": author, "file": work.name, "comments": [], "revisions": []}
    if kind == "docx":
        body = oc_get(f, "/body", 4)
        top, counts = {}, collections.Counter()  # paraId -> positional data-path of its top-level block in the page
        for c in body.get("children", []):
            tag = {"paragraph": "p", "table": "table"}.get(c["type"])
            if not tag:
                continue
            counts[tag] += 1
            pos = f"/body/{tag}[{counts[tag]}]"
            walk(c, lambda n, pos=pos: para_id(n["path"]) and top.setdefault(para_id(n["path"]), pos))
        # table-cell paragraphs come as /body/tbl[1]/tr[4]/tc[4]/p[1] (no paraId); the page names that cell /body/table[1]/tr[4]/tc[4]
        page_path = lambda p: top.get(para_id(p)) if para_id(p) else (re.sub(r"/p\[\d+\]$", "", p.replace("/tbl[", "/table[")) or None)
        for r in oc_query(f, "revision"):
            rf = r.get("format", {})
            st["revisions"].append({"rid": rf.get("revision.id"), "type": rf.get("revision.type"), "author": rf.get("revision.author"),
                                    "date": (rf.get("revision.date") or "")[:10], "text": r.get("text", ""),
                                    "anchor": page_path(rf.get("revision.nativePath", ""))})
    for c in oc_query(f, "comment"):
        cf = c.get("format", {})
        if kind == "docx":
            cid, anchor = cf.get("id"), page_path(cf.get("anchoredTo", ""))
        elif kind == "pptx":
            cid, anchor = c["path"], re.match(r"/slide\[\d+\]", c["path"]).group(0)
        else:
            cid, anchor = c["path"], f"/{c['path'].strip('/').split('/')[0]}/{cf.get('ref', '')}"
        text = c.get("text", "")
        st["comments"].append({"cid": cid, "author": cf.get("author", ""), "date": (cf.get("date") or "")[:10], "text": text,
                               "done": cf.get("done") in ("true", True) or text.startswith("[Đã xử lý]"),
                               "parent": cf.get("parentId"), "anchor": anchor})
    oc_close(f)
    return st


def busy(work: Path) -> bool:
    """True while an `apply` process is writing the file (its pid is in the flag)."""
    f = state_dir(work) / "busy"
    try:
        os.kill(int(f.read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


RETRY_PAGE = '<meta http-equiv="refresh" content="2"><p style="font:14px sans-serif">Đang cập nhật tài liệu… {}</p>'


def render(work: Path) -> Path:
    d = state_dir(work)
    out = d / f"render-{version(work)}.html"
    if not out.exists():
        for old in d.glob("render-*.html"):
            old.unlink()
        tmp = d / "render.tmp.html"
        for attempt in range(3):  # a resident left by another process can refuse the first call
            oc_close(str(work))
            try:
                oc("view", str(work), "html", "-o", str(tmp))
                break
            except OcError:
                if attempt == 2:
                    raise
                time.sleep(1)
        oc_close(str(work))
        html = tmp.read_text(encoding="utf-8")
        # officecli >= 1.0.162 embeds a nonce CSP that blocks review.js; our own CSP header/meta replaces it
        html = re.sub(r'<meta http-equiv="Content-Security-Policy"[^>]*>', '', html, count=1)
        inject ='<link rel="stylesheet" href="/_r/review.css"><script src="/_r/review.js" defer></script>'
        html = html.replace("</head>", inject + "</head>", 1) if "</head>" in html else inject + html
        out.write_text(html, encoding="utf-8")
        tmp.unlink()
    return out


def make_handler(work: Path, author: str):
    lock = threading.Lock()  # officecli calls from concurrent requests would fight over the resident
    cache = {}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else (json.dumps(body, ensure_ascii=False) if not isinstance(body, str) else body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            p = self.path.split("?")[0]
            try:
                if p in ("/", "/api/state") and busy(work):
                    return self.send(503, RETRY_PAGE.format("") if p == "/" else {"error": "busy"}, "text/html; charset=utf-8" if p == "/" else "application/json")
                if p == "/":
                    with lock:
                        self.send(200, render(work).read_bytes(), "text/html; charset=utf-8")
                elif p == "/api/version":
                    # unread: feedback older than 5 s is still in the inbox → no `wait` is running (it polls every 1 s)
                    unread = any(time.time() - f.stat().st_mtime > 5 for f in (state_dir(work) / "inbox").glob("*.json"))
                    self.send(200, {"version": version(work), "busy": busy(work), "unread": unread})
                elif p == "/api/state":
                    with lock:
                        v = version(work)
                        if cache.get("v") != v:
                            cache.update(v=v, st=doc_state(work, author))
                        self.send(200, cache["st"])
                elif p in ("/_r/review.js", "/_r/review.css"):
                    f = HERE / p.rsplit("/", 1)[-1]
                    self.send(200, f.read_bytes(), "text/javascript" if p.endswith(".js") else "text/css")
                else:
                    self.send(404, {"error": "not found"})
            except OcError as e:
                if p == "/":
                    return self.send(500, RETRY_PAGE.format(html_escape(str(e))), "text/html; charset=utf-8")
                self.send(500, {"error": str(e)})

        def do_POST(self):
            if self.path != "/api/feedback":
                return self.send(404, {"error": "not found"})
            n = int(self.headers.get("Content-Length", 0))
            if n > 5_000_000:
                return self.send(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(n))
                assert isinstance(body.get("items"), list) and body["items"]
            except (ValueError, AssertionError, AttributeError):
                return self.send(400, {"error": "expected {version, items: [...]}"})
            body["file"], body["received"] = str(work), dt.datetime.now().isoformat(timespec="seconds")
            inbox = state_dir(work) / "inbox"
            inbox.mkdir(exist_ok=True)
            (inbox / f"{time.time_ns()}.json").write_text(json.dumps(body, ensure_ascii=False, indent=1))
            self.send(200, {"ok": True, "queued": len(body["items"])})

    return H


# --- commands ----------------------------------------------------------------


def cmd_start(a):
    src = Path(a.file).resolve()
    kind_of(src)
    if src.stem.endswith(".review"):
        sys.exit("that is already a review copy")
    work = work_path(src)
    if work.exists() and not a.force:
        print(f"reusing {work} (pass --force to restart from the source; that discards review edits)")
    else:
        shutil.copy2(src, work)
    d = state_dir(work)
    (d / "source.txt").write_text(f"{src}\n")
    prof = build_profile(src)
    (d / "profile.json").write_text(json.dumps(prof, ensure_ascii=False, indent=1))
    oc_close(str(src))
    print(json.dumps({"work": str(work), "state": str(d), "profile": summary(prof)}, ensure_ascii=False, indent=1))


def summary(prof: dict) -> dict:
    s = {k: v for k, v in prof.items() if k not in ("para_ids", "shape_ids", "styles_used")}
    if "styles_used" in prof:
        s["top_styles"] = dict(list(prof["styles_used"].items())[:8])
    return s


def cmd_profile(a):
    src = Path(a.file).resolve()
    prof = build_profile(src)
    oc_close(str(src))
    if src.stem.endswith(".review") or a.write:
        (state_dir(work_path(src) if not src.stem.endswith(".review") else src) / "profile.json").write_text(json.dumps(prof, ensure_ascii=False, indent=1))
    print(json.dumps(summary(prof), ensure_ascii=False, indent=1))


def cmd_serve(a):
    work = Path(a.work).resolve()
    source_of(work)
    if a.fg:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(work, a.author))
        print(f"http://127.0.0.1:{srv.server_address[1]}/", flush=True)
        srv.serve_forever()
    sd = state_dir(work)
    logf, pidf = sd / "serve.log", sd / "serve.pid"
    kw = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
          if os.name == "nt" else {"start_new_session": True})
    with open(logf, "w") as out:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "serve", str(work), "--port", str(a.port),
                                 "--author", a.author, "--fg"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, **kw)
    end = time.time() + 10
    while time.time() < end:
        m = re.search(r"^http://\S+", logf.read_text(), re.M)
        if m:
            pidf.write_text(str(proc.pid))  # only on success: a failed second serve must not clobber the running one's pid
            print(m.group(0))
            return
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    if proc.poll() is None:
        proc.kill()
    print(logf.read_text(), end="")
    sys.exit(1)


def cmd_stop(a):
    pidf = state_dir(Path(a.work).resolve()) / "serve.pid"
    try:
        os.kill(int(pidf.read_text()), signal.SIGTERM)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        print("not running")
    else:
        print("stopped")
    pidf.unlink(missing_ok=True)


def cmd_export(a):
    work = Path(a.work).resolve()
    source_of(work)
    html = render(work).read_text(encoding="utf-8")
    state = json.dumps(doc_state(work, a.author), ensure_ascii=False).replace("</", "<\\/")
    js = (HERE / "review.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    css = (HERE / "review.css").read_text(encoding="utf-8")
    csp = CSP.replace(" 'self'", "")  # file:// page: still nothing leaves the machine
    inject = '<link rel="stylesheet" href="/_r/review.css"><script src="/_r/review.js" defer></script>'
    assert inject in html
    html = html.replace(inject, f'<meta http-equiv="Content-Security-Policy" content="{csp}"><style>{css}</style>', 1)
    tail = f"<script>window.OR_STATE={state}</script><script>{js}</script>"  # at the end: the panel needs <body>
    i = html.rfind("</body>")
    Path(a.out).write_text(html[:i] + tail + html[i:] if i >= 0 else html + tail, encoding="utf-8")
    print(Path(a.out).resolve())


def cmd_wait(a):
    work = Path(a.work).resolve()
    inbox, log = state_dir(work) / "inbox", state_dir(work) / "log"
    inbox.mkdir(exist_ok=True)
    log.mkdir(exist_ok=True)
    end = time.time() + a.timeout
    while time.time() < end:
        files = sorted(inbox.glob("*.json"))
        if files:
            dest = log / files[0].name
            shutil.move(files[0], dest)
            data = json.loads(dest.read_text())
            items = data["items"] if isinstance(data, dict) else data
            counts = {}
            for it in items:
                counts[it.get("kind")] = counts.get(it.get("kind"), 0) + 1
            author = data.get("author") if isinstance(data, dict) else None
            print(dest)
            print(json.dumps({"file": str(dest), "author": author, "counts": counts}, ensure_ascii=False))
            return
        time.sleep(1)
    sys.exit(3)


def cmd_apply(a):
    work = Path(a.work).resolve()
    source_of(work)
    raw = sys.stdin.read() if a.items == "-" else Path(a.items).read_text()
    data = json.loads(raw)
    items = data["items"] if isinstance(data, dict) else data
    author = a.author or (data.get("author") if isinstance(data, dict) else None) or default_author()
    flag = state_dir(work) / "busy"
    flag.write_text(str(os.getpid()))  # the review server stays off the file until this is gone
    try:
        out = Applier(work, author).run(items)
    finally:
        flag.unlink(missing_ok=True)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    sys.exit(1 if out["failed"] else 0)


def cmd_check(a):
    work = Path(a.work).resolve()
    source_of(work)
    problems = check(work)
    print("\n".join(problems) if problems else "no style drift")
    sys.exit(1 if problems else 0)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(required=True)
    s = sub.add_parser("start")
    s.add_argument("file")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_start)
    s = sub.add_parser("profile")
    s.add_argument("file")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_profile)
    s = sub.add_parser("serve")
    s.add_argument("work")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--author", default=default_author())
    s.add_argument("--fg", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("stop")
    s.add_argument("work")
    s.set_defaults(fn=cmd_stop)
    s = sub.add_parser("export")
    s.add_argument("work")
    s.add_argument("out")
    s.add_argument("--author", default=default_author())
    s.set_defaults(fn=cmd_export)
    s = sub.add_parser("wait")
    s.add_argument("work")
    s.add_argument("--timeout", type=int, default=3600)
    s.set_defaults(fn=cmd_wait)
    s = sub.add_parser("apply")
    s.add_argument("work")
    s.add_argument("items")
    s.add_argument("--author", default=None, help="default: author in the feedback file, else git user.name")
    s.set_defaults(fn=cmd_apply)
    s = sub.add_parser("check")
    s.add_argument("work")
    s.set_defaults(fn=cmd_check)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
