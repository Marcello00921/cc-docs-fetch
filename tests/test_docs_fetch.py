# -*- coding: utf-8 -*-
"""Tests for docs_fetch against a local fake HTTP server (no network). Run: python -m unittest"""
import collections
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import docs_fetch as df  # noqa: E402

DELAY = 0.25
N = 12
STATE = {"hits": collections.Counter(), "live": 0, "peak": 0}
LOCK = threading.Lock()


def md(title, date, body):
    return ("---\ntitle: %s\ndate: %s\n---\n\n> ## Documentation Index\n> Fetch the complete documentation "
            "index at: http://x/llms.txt\n> Use this file to discover all available pages.\n\n# %s\n\n%s\n"
            % (title, date, title, body))


def html(title, body, links=""):
    return ("<!doctype html><html><head><title>%s | Site</title></head><body><header>Site top</header>"
            "<nav>%s</nav><article><h1>%s</h1><p>%s</p><img src=a.png alt=\"flow diagram\"></article>"
            "<script>script_junk()</script><footer>footer text</footer></body></html>" % (title, links, title, body))


CHAIN = {"/d/": ("Root D", "root text</p><div><span>Author</span><span>Jane Doe</span></div>"
                           "<pre><span>def</span> <span>f</span>():\n    <span>return</span> 1</pre><p>end",
                 '<a href="/d/n1">n1</a> <a href="/out/y">out</a> <a href="secret">s</a> <a href="#top">top</a>'),
         "/d/n1": ("Level 1", "text n1", '<a href="n2">n2</a> <a href="/d/">root</a>'),
         "/d/n2": ("Level 2", "text n2", '<a href="/d/n3">n3</a>'),
         "/d/n3": ("Level 3", "text n3", ""),
         "/d/secret": ("Secret", "should not be read", ""),
         "/out/y": ("Out", "outside the prefix", ""),
         "/s/": ("Root S", "sitemap root", ""),
         "/s/one": ("S one", "sitemap page one", ""),
         "/s/two": ("S two", "sitemap page two", "")}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, status, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        with LOCK:
            STATE["hits"][path] += 1
            n = STATE["hits"][path]
        base = "http://%s" % self.headers.get("Host")
        MD = "text/markdown; charset=utf-8"
        if path == "/robots.txt":
            return self.send(200, "User-agent: *\nDisallow: /d/secret\n\nSitemap: %s/sitemap.xml\n" % base, "text/plain")
        if path == "/sitemap.xml":
            return self.send(200, "<?xml version=\"1.0\"?><urlset><url><loc>%s/s/one</loc><lastmod>2026-08-15</lastmod>"
                             "</url><url><loc>%s/s/two</loc></url></urlset>" % (base, base), "application/xml")
        if path == "/a/llms.txt":
            items = "\n".join("- [Page %d](%s/a/p%d.md): part %d" % (i, base, i, i) for i in range(1, N + 1))
            return self.send(200, "# Doc A\n\n## Pages\n\n%s\n- [Limit](/a/limit.md)\n- [Broken](/a/broken.md)\n"
                             "- [Gone](/a/gone.md)\n- [Outside](/out/x.md)\n- [Other host](http://other.invalid/a/y.md)\n"
                             % items, "text/plain; charset=utf-8")
        m = re.fullmatch(r"/a/p(\d+)\.md", path)
        if m:
            with LOCK:
                STATE["live"] += 1
                STATE["peak"] = max(STATE["peak"], STATE["live"])
            time.sleep(DELAY)
            with LOCK:
                STATE["live"] -= 1
            i = int(m.group(1))
            return self.send(200, md("Page %d" % i, "2026-09-%02d" % i, "body of page %d " % i * 20), MD)
        if path == "/a/limit.md":
            if n <= 2:
                return self.send(429, "slow down", "text/plain")
            return self.send(200, md("Limit", "2026-09-20", "passed after the 429"), MD)
        if path == "/a/broken.md":
            return self.send(500, "internal error", "text/plain")
        if path in ("/a/", "/a"):
            return self.send(200, html("Index A", "doc A entry"))
        if path in CHAIN:
            return self.send(200, html(*CHAIN[path]))
        if path == "/m/page":
            if "text/markdown" in (self.headers.get("Accept") or ""):
                return self.send(200, "# Negotiated\n\nmarkdown through Accept\n", MD)
            return self.send(200, html("Negotiated HTML", "html"))
        if path == "/gh-api/repos/o/r":
            return self.send(200, json.dumps({"full_name": "o/r", "default_branch": "main", "description": "test repo",
                                              "license": {"name": "MIT License", "spdx_id": "MIT"},
                                              "pushed_at": "2026-09-27T10:00:00Z"}), "application/json")
        if path == "/gh-api/repos/o/r/git/trees/main":
            tree = [{"path": p, "type": "blob"} for p in ("README.md", "LICENSE", "docs/guide.md", "docs/img.png",
                                                         "src/x.py", "docs/sub/advanced.mdx")]
            return self.send(200, json.dumps({"tree": tree, "truncated": False}), "application/json")
        if path == "/gh-api/repos/o/r/commits":
            return self.send(200, json.dumps([{"sha": "abcdef1234", "commit": {
                "message": "feat: first", "author": {"name": "Jane", "date": "2026-09-27"}}}]), "application/json")
        if path == "/gh-api/repos/o/r/issues":
            return self.send(200, json.dumps([{"number": 7, "state": "open", "title": "Bug X", "body": "issue body",
                                               "user": {"login": "u"}, "comments": 2, "html_url": "h",
                                               "created_at": "2026-09-01"}]), "application/json")
        m = re.fullmatch(r"/gh-raw/o/r/main/(.+)", path)
        if m:
            return self.send(200, "content of %s\n" % urllib.parse.unquote(m.group(1)), "text/plain; charset=utf-8")
        return self.send(404, "not found", "text/plain")


class DocsFetchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        cls.tmp = tempfile.mkdtemp(prefix="docs_fetch_test_")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_main(self, name, args, fetcher_class=df.Fetcher):
        STATE["hits"].clear()
        STATE["peak"] = 0
        out = io.StringIO()
        t = time.monotonic()
        dest = os.path.join(self.tmp, name)
        with contextlib.redirect_stdout(out):
            rc = df.main(args + ["--connections", "8", "--backoff", "0.05", "--retries", "4", "--timeout", "10",
                                 "--out", dest], fetcher_class=fetcher_class)
        lines = out.getvalue().strip().splitlines()
        p = os.path.join(dest, "index.json")
        with open(p, encoding="utf-8") if os.path.exists(p) else contextlib.nullcontext(None) as f:
            idx = json.load(f) if f else []
        return rc, lines, {i["url"].replace(self.base, ""): i for i in idx}, time.monotonic() - t, dest

    # ── checks, reused by the negative controls ──
    def llms_run(self, fetcher_class=df.Fetcher):
        return self.run_main("a_%s" % fetcher_class.__name__, ["--url", self.base + "/a/"], fetcher_class)

    @staticmethod
    def retried_429(idx):
        lim = idx.get("/a/limit.md", {})
        return lim.get("status") == "ok" and lim.get("attempts") == 3 and STATE["hits"]["/a/limit.md"] == 3

    def test_llms_txt_parallel_retry_and_output(self):
        rc, lines, idx, secs, dest = self.llms_run()
        pages = ["/a/p%d.md" % i for i in range(1, N + 1)]
        self.assertTrue(all(idx.get(p, {}).get("status") == "ok" for p in pages), sorted(idx))
        self.assertEqual(STATE["hits"]["/out/x.md"], 0)
        self.assertFalse(any("other.invalid" in u for u in idx))
        self.assertGreaterEqual(STATE["peak"], 4)
        self.assertLess(secs, N * DELAY * 0.6 + 1.0)
        self.assertTrue(self.retried_429(idx), idx.get("/a/limit.md"))
        broken, gone = idx["/a/broken.md"], idx["/a/gone.md"]
        self.assertEqual((broken["status"], broken["http"], STATE["hits"]["/a/broken.md"]), ("failed", 500, 4))
        self.assertEqual((gone["status"], STATE["hits"]["/a/gone.md"]), ("failed", 1))
        self.assertEqual(rc, 1)
        self.assertRegex(lines[-1], r"^\d+ pages, 2 failed \(.*broken\.md.*gone\.md.*\), [\d,]+ chars, [\d.]+ seconds$")
        with open(os.path.join(dest, idx["/a/p1.md"]["file"]), encoding="utf-8") as f:
            p1 = f.read()
        self.assertEqual((idx["/a/p1.md"]["title"], idx["/a/p1.md"]["date"]), ("Page 1", "2026-09-01"))
        self.assertNotIn("Documentation Index", p1)
        self.assertIn("body of page 1", p1)
        with open(os.path.join(dest, "all.md"), encoding="utf-8") as f:
            everything = f.read()
        self.assertTrue(all(("URL: %s%s" % (self.base, p)) in everything for p in pages))
        self.assertEqual(everything.count("\n# ["), N + 2)
        self.assertTrue(all({"url", "title", "chars", "date", "status"} <= set(i) for i in idx.values()))

    def test_crawl_depth_robots_and_html_cleanup(self):
        rc, _, idx, _, dest = self.run_main("d2", ["--url", self.base + "/d/", "--depth", "2"])
        oks = sorted(u for u, i in idx.items() if i["status"] == "ok")
        self.assertEqual(oks, ["/d/", "/d/n1", "/d/n2"])
        self.assertEqual(STATE["hits"]["/d/n3"], 0)
        self.assertEqual(STATE["hits"]["/out/y"], 0)
        self.assertEqual(STATE["hits"]["/d/secret"], 0)
        self.assertEqual(idx["/d/secret"]["status"], "robots")
        self.assertEqual(rc, 0)
        with open(os.path.join(dest, idx["/d/"]["file"]), encoding="utf-8") as f:
            root = f.read()
        self.assertIn("root text", root)
        for junk in ("script_junk", "footer text"):
            self.assertNotIn(junk, root)
        self.assertIn("[image: flow diagram]", root)
        self.assertEqual(idx["/d/"]["title"], "Root D")
        self.assertIn("Author Jane Doe", root)
        self.assertIn("def f():\n    return 1", root)
        _, _, idx, _, _ = self.run_main("d0", ["--url", self.base + "/d/", "--depth", "0"])
        self.assertEqual(sorted(idx), ["/d/"])

    def test_sitemap_list_and_nothing_found(self):
        rc, _, idx, _, _ = self.run_main("s", ["--url", self.base + "/s/"])
        self.assertEqual(rc, 0)
        self.assertEqual((idx["/s/one"]["status"], idx["/s/two"]["status"]), ("ok", "ok"))
        self.assertEqual(idx["/s/one"]["date"], "2026-08-15")
        lst = os.path.join(self.tmp, "list.txt")
        with open(lst, "w", encoding="utf-8") as f:
            f.write("# test\n%s/m/page\n" % self.base)
        rc, _, idx, _, _ = self.run_main("m", ["--list", lst])
        self.assertEqual((rc, idx["/m/page"]["source"]), (0, "accept-md"))
        rc, _, _, _, _ = self.run_main("v", ["--url", self.base + "/empty/"])
        self.assertEqual(rc, 2)

    def test_repo_mode(self):
        api0, raw0 = df.GITHUB_API, df.GITHUB_RAW
        df.GITHUB_API, df.GITHUB_RAW = self.base + "/gh-api", self.base + "/gh-raw"
        try:
            rc, _, idx, _, _ = self.run_main("r", ["--repo", "o/r"])
        finally:
            df.GITHUB_API, df.GITHUB_RAW = api0, raw0
        files = sorted(i["title"] for i in idx.values() if i.get("source") == "raw")
        self.assertEqual(rc, 0)
        self.assertEqual(files, ["LICENSE", "README.md", "docs/guide.md", "docs/sub/advanced.mdx"])
        for prefix in ("commits", "issues", "tree"):
            self.assertTrue(any(i["title"].startswith(prefix) for i in idx.values()), prefix)

    def test_usage_errors(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(df.main([]), 3)
            self.assertEqual(df.main(["--repo", "not-a-repo"]), 3)
            self.assertEqual(df.main(["--url", "x", "--prefix", "C:/Program Files/Git/docs/"]), 3)

    # ── a broken link never takes the run down ──
    BROKEN = "see http://[::1]:8080/a and [x](http://[oops) and http://h/b"

    def test_broken_ipv6_href_is_skipped(self):
        self.assertEqual(df._md_links(self.BROKEN, "http://h/"), ["http://[::1]:8080/a", "http://h/b"])
        p = df._Text("http://h/")
        p.feed('<a href="http://[oops">x</a> <a href="/ok">y</a>')
        self.assertIn("<http://h/ok>", "".join(p.out))

    def test_page_exception_becomes_a_failed_page(self):
        class Boom(df.Fetcher):
            def page(self, url):
                raise ValueError("Invalid IPv6 URL")
        res = Boom.__new__(Boom).safe_page("http://h/x")
        self.assertEqual((res["status"], res["links"]), ("failed", []))
        self.assertIn("ValueError", res["error"])

    def test_negative_control_unguarded_join_raises(self):
        """Proves the check can fail: with the plain urljoin the same input raises."""
        guarded = df._join
        df._join = urllib.parse.urljoin
        try:
            with self.assertRaises(ValueError):
                df._md_links(self.BROKEN, "http://h/")
        finally:
            df._join = guarded

    # ── negative controls: break one behavior, the same check must catch it ──
    def test_negative_control_no_retry(self):
        class NoRetry(df.Fetcher):
            def should_retry(self, status):
                return False
        _, _, idx, _, _ = self.llms_run(NoRetry)
        self.assertFalse(self.retried_429(idx))

    def test_negative_control_sequential(self):
        class Sequential(df.Fetcher):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.connections = 1
        self.llms_run(Sequential)
        self.assertLess(STATE["peak"], 4)

    def test_negative_control_no_robots(self):
        class NoRobots(df.Fetcher):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.robots_on = False
        self.run_main("d2nr", ["--url", self.base + "/d/", "--depth", "2"], NoRobots)
        self.assertGreater(STATE["hits"]["/d/secret"], 0)


if __name__ == "__main__":
    unittest.main()
