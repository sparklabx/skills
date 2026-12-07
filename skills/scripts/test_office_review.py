"""python3 -m unittest test_office_review  (integration tests need officecli on PATH or ~/.local/bin)"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import office_review as R


def simulate(cur: str, ops: list) -> str:
    """Apply planned ops the way officecli would, failing if any regex/anchor is ambiguous."""
    for op in ops:
        if op["op"] == "replace":
            hits = list(re.finditer(op["regex"], cur))
            assert len(hits) == 1, (op, cur)
            m = hits[0]
            cur = cur[:m.start()] + op["text"] + cur[m.end():]
        elif op["op"] == "insert_after":
            i = cur.find(op["anchor"]) + len(op["anchor"])
            cur = cur[:i] + op["text"] + cur[i:]
        elif op["op"] == "insert_before":
            i = cur.find(op["anchor"])
            cur = cur[:i] + op["text"] + cur[i:]
        else:
            cur = op["text"]
    return cur


class Planner(unittest.TestCase):
    CASES = [
        ("Hệ thống chạy trên AWS.", "Hệ thống chạy trên Databricks và AWS."),
        ("a a a a", "a b a a"),
        ("Chi phí (USD): 1.000 $", "Chi phí [VND]: 25.000.000 đ"),
        ("xóa hết", ""),
        ("", "mới"),
        ("đầu", "Thêm đầu"),
        ("the cat the cat", "the cat the dog the cat"),
        ("1.2.3. Tiêu đề", "1.2.4. Tiêu đề mới"),
        ("Hệ thống lưu dữ liệu khách hàng trong kho nội bộ.", "Hệ thống lưu trữ dữ liệu người dùng tại kho riêng."),
        ("Câu một sai. Câu hai đúng rồi.", "Câu một đúng. Câu hai sai rồi."),
    ]

    def test_merge_per_sentence(self):
        self.assertEqual(len(R.plan_edit(*self.CASES[-2], True)), 1)
        self.assertEqual(len(R.plan_edit(*self.CASES[-1], True)), 2)

    def test_roundtrip(self):
        for tracked in (True, False):
            for cur, new in self.CASES:
                with self.subTest(cur=cur, new=new, tracked=tracked):
                    ops = R.plan_edit(cur, new, tracked)
                    self.assertEqual(simulate(cur, ops), new)
                    if not tracked:
                        self.assertFalse([o for o in ops if o["op"].startswith("insert")] if cur else [])

    def test_esc(self):
        s = r"a.b*c(d)[e]{f}|g?h+i^j$k\l"
        self.assertEqual(re.fullmatch(R.esc(s), s).group(0), s)

    def test_locate_quote(self):
        t = "AWS tốt. Dùng AWS cho prod. AWS rẻ."
        self.assertEqual(R.locate_quote(t, "AWS", "Dùng ", " cho"), 14)
        self.assertEqual(R.locate_quote(t, "GCP"), -1)


OC = shutil.which("officecli") or str(Path.home() / ".local/bin/officecli")


@unittest.skipUnless(os.path.exists(OC), "officecli not installed")
class Docx(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.src = self.dir / "doc.docx"
        f = str(self.src)
        subprocess.run([OC, "create", f], check=True, capture_output=True)
        for text, style in [("1. Tổng quan", "Heading1"), ("Hệ thống chạy trên AWS và dùng AWS cho môi trường production của ngân hàng.", "Normal"),
                            ("1.1. Phạm vi", "Heading2"), ("Phạm vi gồm dữ liệu giao dịch, dữ liệu khách hàng và dữ liệu sản phẩm.", "Normal")]:
            subprocess.run([OC, "add", f, "/body", "--type", "paragraph", "--prop", f"text={text}", "--prop", f"style={style}"], check=True, capture_output=True)
        subprocess.run([OC, "close", f], capture_output=True)
        subprocess.run(["python3", str(Path(R.__file__)), "start", f], check=True, capture_output=True)
        self.work = R.work_path(self.src)
        self.paras = [c for c in R.oc_get(str(self.work), "/body", 1)["children"] if c["type"] == "paragraph" and c.get("text")]

    def tearDown(self):
        R.oc_close(str(self.work))
        shutil.rmtree(self.dir)

    def run_items(self, items, author="Huy"):
        return R.Applier(self.work, author).run(items)

    def test_flow(self):
        src_bytes = self.src.read_bytes()
        prof = json.loads((R.state_dir(self.work) / "profile.json").read_text())
        self.assertEqual(prof["roles"]["h1"]["style"], "Heading1")
        self.assertEqual(prof["roles"]["h2"]["style"], "Heading2")
        self.assertEqual(prof["roles"]["body"]["style"], "Normal")

        p = self.paras[1]
        out = self.run_items([
            {"kind": "edit", "loc": {"path": p["path"]}, "old": p["text"], "new": p["text"].replace("trên AWS", "trên Databricks")},
            {"kind": "comment", "loc": {"path": self.paras[3]["path"]}, "quote": "dữ liệu khách hàng", "text": "Thêm dữ liệu rủi ro?"},
            {"kind": "note", "text": "viết thêm phần bảo mật"},
        ])
        self.assertEqual(out["failed"], [], out)
        self.assertEqual([t["kind"] for t in out["todo"]], ["comment", "note"])
        cid = out["todo"][0]["cid"]

        st = R.doc_state(self.work, "Huy")
        self.assertTrue(st["revisions"])
        self.assertEqual(st["comments"][0]["text"], "Thêm dữ liệu rủi ro?")
        self.assertTrue(st["comments"][0]["anchor"])

        out = self.run_items([
            {"kind": "reply", "cid": cid, "text": "Đã thêm."},
            {"kind": "resolve", "cid": cid},
            {"kind": "add", "after": self.paras[3]["path"], "role": "body", "text": "Đoạn mới do Claude viết."},
            {"kind": "revision", "rid": st["revisions"][0]["rid"], "action": "accept"},
            {"kind": "edit", "loc": {"path": p["path"]}, "old": "stale text", "new": "x"},
        ], author="Claude")
        self.assertEqual(len(out["applied"]), 4, out)
        self.assertEqual(len(out["failed"]), 1)
        st = R.doc_state(self.work, "Huy")
        self.assertTrue(any(c["parent"] for c in st["comments"]))
        self.assertTrue(next(c for c in st["comments"] if str(c["cid"]) == str(cid))["done"])
        self.assertEqual(R.check(self.work), [])
        self.assertEqual(self.src.read_bytes(), src_bytes, "source must never change")

    def test_serve_detaches_and_stops(self):
        import time, urllib.error, urllib.request

        def run(*args):
            return subprocess.run(["python3", str(Path(R.__file__)), *args, str(self.work)], capture_output=True, text=True, timeout=15)
        self.addCleanup(run, "stop")
        r = subprocess.run(["python3", str(Path(R.__file__)), "serve", str(self.work), "--port", "0"], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        url = r.stdout.strip()
        self.assertTrue(url.startswith("http://"), url)
        self.assertEqual(urllib.request.urlopen(url + "_r/review.css", timeout=5).status, 200)
        # unread: feedback left in the inbox > 5 s means no `wait` is listening
        unread = lambda: json.load(urllib.request.urlopen(url + "api/version", timeout=5))["unread"]
        self.assertFalse(unread())
        inbox = R.state_dir(self.work) / "inbox"
        inbox.mkdir(exist_ok=True)
        f = inbox / "old.json"
        f.write_text("{}")
        os.utime(f, (time.time() - 10,) * 2)
        self.assertTrue(unread())
        self.assertEqual(run("stop").returncode, 0)
        self.assertFalse((R.state_dir(self.work) / "serve.pid").exists())
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(url, timeout=5)

    def test_edit_deletes_words(self):
        # a pure deletion is a replace with "" — officecli reads a bare `--replace=` as a missing value
        p = self.paras[3]
        new = p["text"].replace("dữ liệu khách hàng và ", "")
        out = self.run_items([{"kind": "edit", "loc": {"path": p["path"]}, "old": p["text"], "new": new}])
        self.assertEqual(out["failed"], [], out)
        self.assertEqual(R.norm(R.oc_get(str(self.work), p["path"])["text"]), R.norm(new))

    def test_table_cell_comment_has_page_anchor(self):
        # officecli reports table-cell anchors positionally (/body/tbl[1]/tr[2]/tc[1]/p[1]); the page needs /body/table[1]/tr[2]/tc[1]
        f = str(self.work)
        subprocess.run([OC, "add", f, "/body", "--type", "table", "--prop", "data=A,B;ô một,ô hai"], check=True, capture_output=True)
        R.oc_close(f)
        out = self.run_items([{"kind": "comment", "loc": {"path": "/body/tbl[1]/tr[2]/tc[1]/p[1]"}, "quote": "ô một", "text": "?"}])
        self.assertEqual(out["failed"], [], out)
        [c] = R.doc_state(self.work, "x")["comments"]
        self.assertEqual(c["anchor"], "/body/table[1]/tr[2]/tc[1]")
        self.assertIn(f'data-path="{c["anchor"]}"', R.render(self.work).read_text())


@unittest.skipUnless(os.path.exists(OC), "officecli not installed")
class Xlsx(unittest.TestCase):
    def test_comment_quotes_selected_sentence(self):
        # Excel comments belong to a whole cell, so the selected sentence goes into the comment text
        with tempfile.TemporaryDirectory() as d:
            f = str(Path(d) / "t.xlsx")
            subprocess.run([OC, "create", f], check=True, capture_output=True)
            subprocess.run([OC, "set", f, "/Sheet1/A1", "--prop", "value=Câu một. Câu hai."], check=True, capture_output=True)
            subprocess.run([OC, "close", f], capture_output=True)
            subprocess.run(["python3", str(Path(R.__file__)), "start", f], check=True, capture_output=True)
            work = R.work_path(Path(f))
            out = R.Applier(work, "Huy").run([{"kind": "comment", "loc": {"path": "/Sheet1/A1"}, "quote": "Câu hai.", "text": "sửa"}])
            self.assertEqual(out["failed"], [], out)
            self.assertIn("«Câu hai.» — sửa", R.oc_query(str(work), "comment")[0]["text"])
            R.oc_close(str(work))


class Wait(unittest.TestCase):
    def test_wait_summary_and_move(self):
        import argparse, contextlib, io
        with tempfile.TemporaryDirectory() as d:
            work = Path(d) / "x.review.docx"
            inbox = R.state_dir(work) / "inbox"
            inbox.mkdir()
            (inbox / "f.json").write_text(json.dumps({"author": "Huy", "items": [
                {"kind": "edit"}, {"kind": "edit"}, {"kind": "note", "text": "n"}]}))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                R.cmd_wait(argparse.Namespace(work=str(work), timeout=5))
            path, summary = buf.getvalue().splitlines()
            self.assertEqual(json.loads(summary), {"file": path, "author": "Huy", "counts": {"edit": 2, "note": 1}})
            self.assertTrue(Path(path).exists() and not (inbox / "f.json").exists())


if __name__ == "__main__":
    unittest.main()
