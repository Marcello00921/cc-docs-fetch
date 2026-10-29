#!/usr/bin/env python
"""docs_fetch: download a whole documentation site, website section or GitHub repository into one
`all.md` an agent can read end to end.

Fetching docs one page at a time is slow and skips pages. This tool does the whole set at once:
  * index first: <dir>/llms.txt gives the real .md URLs; without it, llms-full.txt; then sitemap.xml
    (including the ones listed in robots.txt); with no index that covers the path, it follows the
    page links, only inside the same path prefix, up to --depth;
  * static Markdown when the site offers it (a .md URL, `Accept: text/markdown`, or the `.md` suffix
    that Mintlify-style sites serve);
  * HTML becomes text from <article>/<main>, without script/style/svg/nav/footer, images by their alt
    text; title, URL and date on top of each page;
  * drops the "> ## Documentation Index" block some doc hosts paste into every page;
  * --repo: README, LICENSE, docs/, the file tree, the latest commits and issues, through
    api.github.com and raw.githubusercontent.com.
Speed and politeness: ~8 parallel connections, retry with backoff on 429/5xx/network errors,
Retry-After honored (a 429 pauses the whole host), robots.txt respected when crawling a site.

Usage:
  python docs_fetch.py --url https://example.com/docs/getting-started
  python docs_fetch.py --url https://example.com/docs/en/overview --prefix /docs/en/
  python docs_fetch.py --list urls.txt [--depth 1]
  python docs_fetch.py --repo owner/name

Output: ./docs_fetch/<domain>_<YYYY-MM-DD>/ (or --out) with pages/, index.json (url, title, chars,
date, status...), all.md (every page, with a header per page) and, last, the line
"N pages, M failed (which), X chars, T seconds".
rc: 0 everything downloaded - 1 some pages failed (listed) - 2 nothing found - 3 usage error.
Repo mode: the GitHub API allows 60 requests/hour without a token (repo mode spends 4); GITHUB_TOKEN
or GH_TOKEN is used if set. Issue comments are not fetched (one request per issue); bodies are.
"""
import argparse
import collections
import datetime as dt
import gzip
import hashlib
import html as htmllib
import http.client
import json
import os
import random
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zlib
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/129.0.0.0 Safari/537.36")
ROBOTS_AGENT = "docs_fetch"             # only the "*" rules apply to us
ACCEPT_PAGE = "text/markdown, text/plain;q=0.9, text/html;q=0.8, */*;q=0.5"
GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
SKIP_EXT = {"png", "jpg", "jpeg", "gif", "svg", "webp", "avif", "ico", "css", "js", "mjs", "map", "woff",
            "woff2", "ttf", "eot", "otf", "mp4", "webm", "mov", "mp3", "wav", "ogg", "zip", "gz", "tgz",
            "tar", "bz2", "7z", "pdf", "json", "xml", "rss", "atom", "exe", "dmg", "msi", "whl"}
TEXT_EXT = {".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc"}
REPO_ROOT_FILES = re.compile(r"^(readme|license|licence|copying|notice|changelog|changes|contributing|security|"
                             r"code_of_conduct)(\.[\w.-]+)?$", re.I)


# ───────────────────────── HTTP with retry, per-host pause and robots ─────────────────────────
class Resp:
    __slots__ = ("url", "status", "headers", "body", "error", "attempts")

    def __init__(self, url, status=None, headers=None, body=b"", error="", attempts=0):
        self.url, self.status, self.headers = url, status, headers or {}
        self.body, self.error, self.attempts = body, error, attempts

    @property
    def ok(self):
        return self.status is not None and 200 <= self.status < 300

    @property
    def ctype(self):
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    def text(self):
        m = re.search(r"charset=([\w-]+)", self.headers.get("content-type", ""), re.I)
        try:
            return self.body.decode(m.group(1) if m else "utf-8", errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def is_text(self):
        """Real text (md/plain), not the index.html a single-page app returns with 200."""
        if not self.ok or not self.body:
            return False
        if self.ctype in ("text/markdown", "text/x-markdown", "text/plain"):
            head = self.body[:200].lstrip().lower()
            return not (head.startswith(b"<!doctype") or head.startswith(b"<html"))
        return False


def _decompress(body, enc):
    try:
        if enc == "gzip" or body[:2] == b"\x1f\x8b":
            return gzip.decompress(body)
        if enc == "deflate":
            return zlib.decompress(body)
    except (OSError, zlib.error, EOFError):
        pass
    return body


class Fetcher:
    def __init__(self, connections=8, retries=4, backoff=1.0, timeout=30.0, robots=True):
        self.connections = max(1, connections)
        self.retries, self.backoff, self.timeout = max(1, retries), backoff, timeout
        self.robots_on = robots
        self.lock = threading.Lock()
        self.pause = {}                      # host -> monotonic time to wait until (429)
        self.robots = {}                     # "scheme://host" -> RobotFileParser | None
        self.md_suffix = {}                  # host -> [hits, misses]
        self.requests = 0
        self.token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""

    def _wait_host(self, host):
        while True:
            with self.lock:
                until = self.pause.get(host, 0.0)
            left = until - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 5.0))

    def should_retry(self, status):
        return status is None or status == 429 or 500 <= status < 600

    def get(self, url, accept=None, retries=None):
        host = urllib.parse.urlsplit(url).netloc.lower()
        h = {"User-Agent": UA, "Accept-Encoding": "gzip", "Accept": accept or "*/*"}
        if self.token and url.startswith("https://api.github.com/"):
            h["Authorization"] = "Bearer " + self.token
        top = retries or self.retries
        r = Resp(url)
        for n in range(1, top + 1):
            self._wait_host(host)
            with self.lock:
                self.requests += 1
            r = Resp(url, attempts=n)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=self.timeout) as f:
                    r.status = f.status
                    r.headers = {k.lower(): v for k, v in f.headers.items()}
                    r.body = _decompress(f.read(), r.headers.get("content-encoding", ""))
                    r.url = f.geturl() or url
            except urllib.error.HTTPError as e:
                r.status = e.code
                r.headers = {k.lower(): v for k, v in (e.headers or {}).items()}
                try:
                    r.body = _decompress(e.read(), r.headers.get("content-encoding", ""))
                except Exception:
                    r.body = b""
                r.error = "HTTP %d" % e.code
            except (urllib.error.URLError, http.client.HTTPException, socket.timeout, TimeoutError,
                    ConnectionError, OSError) as e:
                r.error = (type(e).__name__ + ": " + str(getattr(e, "reason", e)))[:160]
            if not self.should_retry(r.status) or n == top:
                return r
            wait = self.backoff * (2 ** (n - 1)) * (1 + 0.25 * random.random())
            ra = r.headers.get("retry-after", "")
            if re.fullmatch(r"\s*\d+(\.\d+)?\s*", ra or ""):
                wait = min(float(ra), 60.0)
            if r.status == 429:              # the whole host waits, not only this request
                with self.lock:
                    self.pause[host] = max(self.pause.get(host, 0.0), time.monotonic() + wait)
            else:
                time.sleep(wait)
        return r

    # robots.txt: read once per host, before each batch
    def prepare_robots(self, urls):
        if not self.robots_on:
            return
        new = sorted({_origin(u) for u in urls} - set(self.robots))
        for origin, rp in zip(new, self.pool_map(self._read_robots, new)):
            self.robots[origin] = rp

    def _read_robots(self, origin):
        r = self.get(origin + "/robots.txt", accept="text/plain", retries=2)
        if not r.ok or r.ctype == "text/html":
            return None
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(r.text().splitlines())
        return rp

    def sitemaps_from_robots(self, origin):
        r = self.get(origin + "/robots.txt", accept="text/plain", retries=2)
        if not r.ok or r.ctype == "text/html":
            return []
        return re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r.text())

    def allowed(self, url):
        if not self.robots_on:
            return True
        rp = self.robots.get(_origin(url))
        return True if rp is None else rp.can_fetch(ROBOTS_AGENT, url)

    def pool_map(self, fn, items):
        items = list(items)
        if not items:
            return []
        with ThreadPoolExecutor(max_workers=min(self.connections, len(items))) as ex:
            return list(ex.map(fn, items))

    def safe_page(self, url):
        """page() that never takes the batch down: an exception on ONE page (bad URL, parser)
        becomes a failure of that page, with the error in the index."""
        try:
            return self.page(url)
        except Exception as e:  # noqa: BLE001 - recorded in the index and the summary line
            return {"url": url, "status": "failed", "error": ("%s: %s" % (type(e).__name__, e))[:160], "links": []}

    # ── one page: .md when the site offers it, otherwise cleaned HTML ──
    def page(self, url):
        if not self.allowed(url):
            return {"url": url, "status": "robots", "error": "disallowed by robots.txt", "links": []}
        host = urllib.parse.urlsplit(url).netloc.lower()
        path = urllib.parse.urlsplit(url).path.lower()
        if path.endswith((".md", ".markdown", ".txt", ".mdx")):
            r = self.get(url, accept="text/markdown, text/plain;q=0.9, */*;q=0.5")
            if r.ok and r.ctype != "text/html":
                return _from_markdown(url, r, "md")
            if r.ok:
                return _from_html(url, r, "html")
            return _failure(url, r)
        r = self.get(url, accept=ACCEPT_PAGE)
        if not r.ok:
            return _failure(url, r)
        if r.is_text():
            return _from_markdown(url, r, "accept-md")
        if r.ctype not in ("text/html", "application/xhtml+xml", ""):
            return {"url": url, "status": "failed", "http": r.status, "error": "content type %s" % r.ctype,
                    "links": [], "attempts": r.attempts}
        with self.lock:
            hits, misses = self.md_suffix.get(host, [0, 0])
        if hits or misses < 3:               # 3 misses and no hit: the host has no .md, stop trying
            mu = _md_url(url)
            r2 = self.get(mu, accept="text/markdown, text/plain;q=0.9", retries=2) if self.allowed(mu) else None
            with self.lock:
                c = self.md_suffix.setdefault(host, [0, 0])
                if r2 is not None and r2.is_text():
                    c[0] += 1
                else:
                    c[1] += 1
            if r2 is not None and r2.is_text():
                res = _from_markdown(url, r2, "md-suffix")
                res["links"] = sorted(set(res["links"]) | set(_html_links(r.text(), url)))
                return res
        return _from_html(url, r, "html")


def _origin(url):
    p = urllib.parse.urlsplit(url)
    return "%s://%s" % (p.scheme, p.netloc.lower())


def _md_url(url):
    p = urllib.parse.urlsplit(url)
    path = p.path.rstrip("/")
    path = (path or "") + (".md" if path else "/index.md")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, path, "", ""))


def _failure(url, r):
    return {"url": url, "status": "failed", "http": r.status, "error": r.error or ("HTTP %s" % r.status),
            "links": [], "attempts": r.attempts}


# ───────────────────────── content: markdown, HTML, links, dates ─────────────────────────
def clean_md(t):
    """Drop the '> ## Documentation Index' block (plus its quoted lines) some doc hosts add to every page."""
    out, skipping = [], False
    for line in t.replace("\r\n", "\n").split("\n"):
        if line.startswith("> ## Documentation Index"):
            skipping = True
            continue
        if skipping and line.startswith(">"):
            continue
        skipping = False
        out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def _front_matter(t):
    m = re.match(r"\ufeff?---\s*\n(.*?)\n---\s*\n", t, re.S)
    if not m:
        return {}
    fm = {}
    for line in m.group(1).splitlines():
        k, _, v = line.partition(":")
        if v:
            fm[k.strip().lower()] = v.strip().strip("\"'")
    return fm


def _from_markdown(url, r, source):
    t = clean_md(r.text())
    fm = _front_matter(t)
    title = fm.get("title") or ""
    if not title:
        m = re.search(r"(?m)^#\s+(.+)$", t)
        title = m.group(1).strip() if m else ""
    date, date_from = "", ""
    for k in ("date", "published", "publishedon", "lastmod", "last_updated", "updated", "last-modified"):
        if fm.get(k):
            date, date_from = fm[k], "front-matter"
            break
    if not date and r.headers.get("last-modified"):
        date, date_from = r.headers["last-modified"], "last-modified"
    return {"url": url, "status": "ok", "http": r.status, "source": source, "title": title[:200],
            "date": date, "date_from": date_from, "text": t, "links": _md_links(t, url), "attempts": r.attempts}


class _Text(HTMLParser):
    """Headings, lists, pre, tables, images by alt, links."""
    SKIP = {"script", "style", "svg", "nav", "footer", "noscript", "template", "iframe"}
    BREAK = {"p", "div", "section", "blockquote", "tr", "table", "ul", "ol", "dl", "dt", "dd", "figure",
             "figcaption", "article", "main"}

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.pre, self.href, self.base = [], 0, 0, None, base

    def handle_starttag(self, t, a):
        a = dict(a)
        if t in self.SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if re.fullmatch(r"h[1-6]", t):
            self.out.append("\n\n" + "#" * int(t[1]) + " ")
        elif t in self.BREAK or t == "br":
            self.out.append("\n")
        elif t == "li":
            self.out.append("\n- ")
        elif t == "pre":
            self.out.append("\n```\n")
            self.pre += 1
        elif t in ("td", "th"):
            self.out.append(" | ")
        elif t == "img" and (a.get("alt") or "").strip():
            self.out.append("[image: %s]" % a["alt"].strip())
        elif t == "a":
            self.href = a.get("href")
            self.out.append(" ")
        elif not self.pre:
            # <span>Author</span><span>Jane</span> must not become "AuthorJane". Not inside <pre>:
            # syntax highlighting puts every token in a <span> and a space would break the code.
            self.out.append(" ")

    def handle_endtag(self, t):
        if t in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if t == "pre":
            self.out.append("\n```\n")
            self.pre = max(0, self.pre - 1)
        elif re.fullmatch(r"h[1-6]", t) or t in ("p", "li", "tr"):
            self.out.append("\n")
        elif t == "a" and self.href:
            h, self.href = self.href.strip(), None
            j = _join(self.base, h) if h and not h.startswith(("#", "javascript:", "mailto:", "tel:")) else None
            if j:
                self.out.append(" <%s> " % j)
        elif not self.pre:
            self.out.append(" ")

    def handle_data(self, d):
        if self.skip:
            return
        self.out.append(d if self.pre else re.sub(r"\s+", " ", d))


def _region(raw):
    """The page body: <article> if there is exactly ONE, else <main>, else <body>."""
    if len(re.findall(r"<article\b", raw, re.I)) == 1:
        m = re.search(r"<article\b.*</article>", raw, re.S | re.I)
        if m:
            return m.group(0)
    for tag in ("main", "body"):
        m = re.search(r"<%s\b.*</%s>" % (tag, tag), raw, re.S | re.I)
        if m:
            return m.group(0)
    return raw


def _metas(raw):
    out = {}
    for tag in re.findall(r"<meta\b[^>]*>", raw, re.I):
        at = {k.lower(): v for k, v in re.findall(r"([\w:-]+)\s*=\s*[\"']([^\"']*)[\"']", tag)}
        key = (at.get("property") or at.get("name") or at.get("itemprop") or "").lower()
        if key and "content" in at:
            out.setdefault(key, htmllib.unescape(at["content"]))
    return out


def _html_date(raw, metas):
    for k in ("article:published_time", "datepublished", "date", "article:modified_time", "datemodified",
              "last-modified", "dc.date"):
        if metas.get(k):
            return metas[k], "meta"
    m = re.search(r"\"(?:datePublished|publishedOn|publishedAt|dateModified)\"\s*:\s*\"([^\"]+)\"",
                  raw.replace('\\"', '"'))
    if m:
        return m.group(1), "json"
    m = re.search(r"<time\b[^>]*\bdatetime=[\"']([^\"']+)", raw, re.I)
    if m:
        return m.group(1), "time"
    return "", ""


def _from_html(url, r, source):
    raw = r.text()
    metas = _metas(raw)
    body = _region(raw)
    p = _Text(url)
    try:
        p.feed(body)
        p.close()
    except Exception:                      # broken HTML must not stop the batch; keep what came out
        pass
    lines, code = [], False
    for line in "".join(p.out).split("\n"):
        if line.strip().startswith("```"):
            code = not code
            lines.append("```")
        else:                              # inside a code block the indentation stays
            lines.append(line.rstrip() if code else re.sub(r"[ \t]+", " ", line).strip())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"
    title = ""
    m = re.search(r"<h1\b[^>]*>(.*?)</h1>", body, re.S | re.I)
    if m:
        title = re.sub(r"<[^>]+>", "", m.group(1))
    if not title.strip():
        title = metas.get("og:title") or ""
    if not title.strip():
        m = re.search(r"<title\b[^>]*>(.*?)</title>", raw, re.S | re.I)
        title = m.group(1) if m else ""
    title = re.sub(r"\s+", " ", htmllib.unescape(title)).strip()
    date, date_from = _html_date(raw, metas)
    if not date and r.headers.get("last-modified"):
        date, date_from = r.headers["last-modified"], "last-modified"
    return {"url": url, "status": "ok", "http": r.status, "source": source, "title": title[:200],
            "date": date, "date_from": date_from, "text": text, "links": _html_links(raw, url),
            "attempts": r.attempts}


def _md_links(t, base):
    found = re.findall(r"\]\(\s*<?([^)\s>]+)", t)
    found += re.findall(r"<(https?://[^>\s]+)>", t)
    found += re.findall(r"(?<![(<\"'=])\bhttps?://(?:\[[0-9A-Fa-f:.]+\][^\s)<>\]\"'`]*|[^\s)<>\]\"'`]+)", t)
    return _resolve(found, base)


def _join(base, h):
    """urljoin that never takes the run down. A truncated IPv6 link such as `http://[::1` makes
    urljoin raise ValueError ("Invalid IPv6 URL"); raised inside a worker it used to kill the whole
    run with a traceback and nothing written, because of ONE link on ONE page. Now it is skipped."""
    try:
        return urllib.parse.urljoin(base, h)
    except ValueError:
        return None


def _html_links(raw, base):
    return _resolve(re.findall(r"<a\b[^>]*?\bhref\s*=\s*[\"']([^\"']+)[\"']", raw, re.I), base)


def _resolve(hrefs, base):
    out = []
    for h in hrefs:
        h = htmllib.unescape(h.strip()).rstrip(".,;:")
        if not h or h.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        j = _join(base, h)
        u = urllib.parse.urldefrag(j)[0] if j else ""
        if u.startswith(("http://", "https://")):
            out.append(u)
    return list(dict.fromkeys(out))


def _key(u):
    p = urllib.parse.urlsplit(u)
    path = p.path[:-3] if p.path.endswith(".md") else p.path
    return (p.netloc.lower(), path.rstrip("/") or "/", p.query)


def _is_page(u):
    last = urllib.parse.urlsplit(u).path.rsplit("/", 1)[-1]
    return not ("." in last and last.rsplit(".", 1)[-1].lower() in SKIP_EXT)


def _in_scope(u, scopes):
    p = urllib.parse.urlsplit(u)
    path = (p.path.rstrip("/") or "") + "/"
    return any(p.netloc.lower() == h and path.startswith(pre) for h, pre in scopes)


def _dir(path):
    if not path or path == "/":
        return "/"
    return path if path.endswith("/") else path.rsplit("/", 1)[0] + "/"


def _ancestors(d):
    parts = [x for x in d.strip("/").split("/") if x]
    return ["/" + "/".join(parts[:i]) + ("/" if i else "") for i in range(len(parts), -1, -1)]


def _file_name(u, used):
    p = urllib.parse.urlsplit(u)
    path = p.path[:-3] if p.path.endswith(".md") else p.path
    base = (p.netloc + path.rstrip("/")).replace("/", "__")
    base = re.sub(r"[^\w.\-]+", "_", base).strip("_") or "page"
    if p.query:
        base += "_" + hashlib.sha1(p.query.encode()).hexdigest()[:6]
    if len(base) > 150:
        base = base[:140] + "_" + hashlib.sha1(u.encode()).hexdigest()[:8]
    name, i = base, 2
    while name.lower() in used:
        name, i = "%s_%d" % (base, i), i + 1
    used.add(name.lower())
    return name + ".md"


# ───────────────────────── discovery: llms.txt -> llms-full.txt -> sitemap -> links ─────────────────────────
def _sitemap_urls(b, sources):
    """[(url, lastmod)] from sitemaps (and sitemap indexes, one level, up to 50 children)."""
    urls, seen, queue = [], set(), list(dict.fromkeys(sources))
    for _ in range(2):
        resps = b.pool_map(lambda u: b.get(u, accept="application/xml, text/xml;q=0.9, */*;q=0.5", retries=2),
                           queue)
        nxt = []
        for u, r in zip(queue, resps):
            seen.add(u)
            if not r.ok:
                continue
            t = r.text()
            if "<sitemapindex" in t[:2000]:
                nxt += [s for s in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", t) if s not in seen][:50]
                continue
            for block in re.findall(r"<url>(.*?)</url>", t, re.S):
                loc = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", block)
                mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", block)
                if loc:
                    urls.append((htmllib.unescape(loc.group(1)), mod.group(1) if mod else ""))
        queue = nxt
        if not queue:
            break
    return urls


def discover(b, seed, prefix, log):
    """(urls, meta) when an index covers the prefix; ([], meta) when crawling is needed."""
    p = urllib.parse.urlsplit(seed)
    origin = _origin(seed)
    scope = [(p.netloc.lower(), prefix)]
    dirs = _ancestors(_dir(p.path))
    meta = {"index": "", "index_text": "", "sitemap_lastmod": {}}
    for name in ("llms.txt", "llms-full.txt"):
        cand = [origin + d + name for d in dirs]
        resps = b.pool_map(lambda u: b.get(u, accept="text/markdown, text/plain;q=0.9", retries=2), cand)
        hit = next(((u, r) for u, r in zip(cand, resps) if r.is_text()), None)
        if hit:
            u, r = hit
            t = r.text()
            every = [x for x in _md_links(t, u) if _is_page(x)]
            inside = [x for x in every if _in_scope(x, scope)]
            log.append("%s (%d URLs, %d under prefix %s)" % (urllib.parse.urlsplit(u).path, len(every),
                                                             len(inside), prefix))
            meta["index_file"] = name
            meta["index_text"] = t
            if inside:
                meta["index"] = urllib.parse.urlsplit(u).path
                return inside, meta
            break                          # an llms.txt that does not cover the prefix: skip llms-full
    sources = b.sitemaps_from_robots(origin) + [origin + "/sitemap.xml"]
    if prefix != "/":
        sources.append(origin + prefix + "sitemap.xml")
    pairs = _sitemap_urls(b, sources)
    inside = [(u, m) for u, m in pairs if _is_page(u) and _in_scope(u, scope)]
    log.append("sitemap (%d URLs, %d under prefix)" % (len(pairs), len(inside)))
    if inside:
        meta["index"] = "sitemap.xml"
        meta["sitemap_lastmod"] = {_key(u): m for u, m in inside if m}
        meta["index_text"] = "\n".join(u for u, _ in inside) + "\n"
        meta["index_file"] = "sitemap_urls.txt"
        return [u for u, _ in inside], meta
    return [], meta


# ───────────────────────── GitHub repository ─────────────────────────
def _md_repo(m):
    lic = (m.get("license") or {})
    lines = ["# %s" % m.get("full_name", ""), "", m.get("description") or "", "",
             "- homepage: %s" % (m.get("homepage") or "-"),
             "- license: %s (%s)" % (lic.get("name") or "-", lic.get("spdx_id") or "-"),
             "- default branch: %s" % m.get("default_branch"),
             "- stars: %s - forks: %s - open issues: %s" % (m.get("stargazers_count"), m.get("forks_count"),
                                                           m.get("open_issues_count")),
             "- created: %s - last push: %s - archived: %s" % (m.get("created_at"), m.get("pushed_at"),
                                                              m.get("archived")),
             "- topics: %s" % (", ".join(m.get("topics") or []) or "-")]
    return "\n".join(lines) + "\n"


def _md_commits(lst):
    out = ["# Latest %d commits" % len(lst), ""]
    for c in lst:
        cm = c.get("commit") or {}
        au = cm.get("author") or {}
        out += ["## %s - %s - %s" % ((c.get("sha") or "")[:8], au.get("date", ""), au.get("name", "")), "",
                (cm.get("message") or "").strip(), ""]
    return "\n".join(out) + "\n"


def _md_issues(lst):
    out = ["# Issues and PRs (%d, most recently updated)" % len(lst), ""]
    for i in lst:
        pr = " [PR]" if i.get("pull_request") else ""
        out += ["## #%s [%s]%s %s" % (i.get("number"), i.get("state"), pr, i.get("title", "")),
                "%s - %s - %s comments - %s" % (i.get("created_at"), (i.get("user") or {}).get("login"),
                                                i.get("comments"), i.get("html_url")), "",
                (i.get("body") or "").strip(), ""]
    return "\n".join(out) + "\n"


def fetch_repo(b, owner, name, n_commits, n_issues, log):
    api = "%s/repos/%s/%s" % (GITHUB_API, owner, name)
    gh = "application/vnd.github+json"
    r = b.get(api, accept=gh)
    if not r.ok:
        extra = " (unauthenticated API limit: 60/h)" if r.status == 403 else ""
        log.append("repo: %s%s" % (r.error or r.status, extra))
        return [_failure(api, r)]
    meta = json.loads(r.text())
    branch = meta.get("default_branch") or "main"
    res = [{"url": api, "status": "ok", "http": r.status, "source": "api", "title": "%s/%s - repo" % (owner, name),
            "date": meta.get("pushed_at") or "", "date_from": "pushed_at", "text": _md_repo(meta), "links": [],
            "attempts": r.attempts}]
    calls = ["%s/git/trees/%s?recursive=1" % (api, urllib.parse.quote(branch, safe="")),
             "%s/commits?per_page=%d" % (api, n_commits),
             "%s/issues?state=all&sort=updated&per_page=%d" % (api, n_issues)]
    tree, com, iss = b.pool_map(lambda u: b.get(u, accept=gh), calls)
    paths = []
    if tree.ok:
        a = json.loads(tree.text())
        paths = [x["path"] for x in a.get("tree", []) if x.get("type") == "blob"]
        cut = " (TRUNCATED by the API)" if a.get("truncated") else ""
        res.append({"url": calls[0], "status": "ok", "http": tree.status, "source": "api",
                    "title": "tree (%d files)%s" % (len(paths), cut), "date": "", "date_from": "",
                    "text": "# Tree of %s/%s @ %s - %d files%s\n\n" % (owner, name, branch, len(paths), cut)
                            + "\n".join(paths) + "\n", "links": [], "attempts": tree.attempts})
    else:
        res.append(_failure(calls[0], tree))
    for u, rr, fn, tit in ((calls[1], com, _md_commits, "commits"), (calls[2], iss, _md_issues, "issues")):
        if rr.ok:
            lst = json.loads(rr.text())
            res.append({"url": u, "status": "ok", "http": rr.status, "source": "api", "title": "%s (%d)" % (tit, len(lst)),
                        "date": "", "date_from": "", "text": fn(lst), "links": [], "attempts": rr.attempts})
        else:
            res.append(_failure(u, rr))
    chosen = [c for c in paths
              if ("/" not in c and REPO_ROOT_FILES.match(c))
              or (re.match(r"(?i)docs?/", c) and os.path.splitext(c)[1].lower() in TEXT_EXT)]
    raws = ["%s/%s/%s/%s/%s" % (GITHUB_RAW, owner, name, urllib.parse.quote(branch, safe=""),
                                urllib.parse.quote(c)) for c in chosen]
    log.append("repo %s/%s @ %s: %d files in the tree, %d read (README, LICENSE, docs/)"
               % (owner, name, branch, len(paths), len(chosen)))
    for c, u, rr in zip(chosen, raws, b.pool_map(lambda u: b.get(u, accept="text/plain, */*"), raws)):
        if rr.ok:
            res.append({"url": u, "status": "ok", "http": rr.status, "source": "raw", "title": c, "date": "",
                        "date_from": "", "text": clean_md(rr.text()), "links": [], "attempts": rr.attempts})
        else:
            res.append(_failure(u, rr))
    return res


# ───────────────────────── orchestrate, write, summarize ─────────────────────────
def crawl(b, seeds, scopes, depth, max_pages, lastmod):
    seen = {_key(u) for u in seeds}
    level, everything = list(dict.fromkeys(seeds)), []
    for d in range(depth + 1):
        b.prepare_robots(level)
        results = b.pool_map(b.safe_page, level)
        nxt = []
        for res in results:
            res["depth"] = d
            k = _key(res["url"])
            if res.get("status") == "ok" and not res.get("date") and lastmod.get(k):
                res["date"], res["date_from"] = lastmod[k], "sitemap"
            everything.append(res)
            if d < depth:
                for link in res.get("links", []):
                    k = _key(link)
                    if k in seen or not _is_page(link) or not _in_scope(link, scopes):
                        continue
                    if len(seen) >= max_pages:
                        break
                    seen.add(k)
                    nxt.append(link)
        level = nxt
        if not level:
            break
    return everything


def write(dest, results, meta, header):
    pages = os.path.join(dest, "pages")
    os.makedirs(pages, exist_ok=True)
    used, index, ok = set(), [], [r for r in results if r.get("status") == "ok"]
    parts = [header]
    for r in results:
        item = {"url": r["url"], "title": r.get("title", ""), "chars": len(r.get("text", "")),
                "date": r.get("date", ""), "status": r.get("status"), "http": r.get("http"),
                "source": r.get("source", ""), "depth": r.get("depth", 0), "attempts": r.get("attempts", 0)}
        if r.get("date_from"):
            item["date_from"] = r["date_from"]
        if r.get("error"):
            item["error"] = r["error"]
        if r.get("status") == "ok":
            fname = _file_name(r["url"], used)
            item["file"] = "pages/" + fname
            with open(os.path.join(pages, fname), "w", encoding="utf-8", newline="\n") as f:
                f.write(r["text"])
        index.append(item)
    for i, r in enumerate(ok, 1):
        parts.append("\n\n# [%d/%d] %s\n> URL: %s - date: %s - %s chars\n\n%s"
                     % (i, len(ok), r.get("title") or r["url"], r["url"], r.get("date") or "-",
                        "{:,}".format(len(r["text"])), r["text"]))
    with open(os.path.join(dest, "index.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    with open(os.path.join(dest, "all.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(parts))
    if meta.get("index_text"):
        with open(os.path.join(dest, meta.get("index_file") or "index_source.txt"), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(meta["index_text"])
    return index


def main(argv=None, fetcher_class=Fetcher):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--url", help="page or site: llms.txt, llms-full.txt, sitemap.xml or same-path links")
    g.add_argument("--list", help="file with one URL per line (# starts a comment)")
    g.add_argument("--repo", help="GitHub owner/name")
    ap.add_argument("--prefix", help="path that limits index and crawl (default: the folder of the URL)")
    ap.add_argument("--depth", type=int, help="link hops when there is no index (default: --url 2, --list 0)")
    ap.add_argument("--connections", type=int, default=8)
    ap.add_argument("--retries", type=int, default=4, help="per URL, on 429/5xx/network error")
    ap.add_argument("--backoff", type=float, default=1.0, help="base retry wait, doubles each attempt (s)")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--max-pages", type=int, default=3000)
    ap.add_argument("--commits", type=int, default=30)
    ap.add_argument("--issues", type=int, default=30)
    ap.add_argument("--out", help="output folder (default ./docs_fetch/<domain>_<YYYY-MM-DD>)")
    ap.add_argument("--ignore-robots", action="store_true", help="ignore robots.txt (only with the site owner's OK)")
    a = ap.parse_args(argv)
    if not (a.url or a.list or a.repo):
        ap.print_usage()
        return 3
    if a.prefix and re.match(r"^[A-Za-z]:[\\/]", a.prefix):
        # Git Bash (MSYS) rewrites "/docs/en/" into "C:/Program Files/Git/docs/en/"
        print("--prefix became a Windows path (%s): Git Bash converted it. Run with MSYS_NO_PATHCONV=1 in front."
              % a.prefix)
        return 3
    t0 = time.monotonic()
    b = fetcher_class(a.connections, a.retries, a.backoff, a.timeout, robots=not a.ignore_robots)
    log, meta, today = [], {}, dt.date.today().isoformat()
    if a.repo:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", a.repo):
            print("--repo must be owner/name")
            return 3
        owner, name = a.repo.split("/")
        domain = "github.com_%s_%s" % (owner, name)
        results = fetch_repo(b, owner, name, a.commits, a.issues, log)
        target = "https://github.com/%s" % a.repo
    elif a.list:
        try:
            with open(a.list, encoding="utf-8-sig") as f:
                lines = f.read().splitlines()
        except OSError as e:
            print("cannot read the list: %s" % e)
            return 3
        seeds = [x.strip() for x in lines if x.strip().startswith(("http://", "https://"))]
        if not seeds:
            print("0 pages, 0 failed, 0 chars, %.1f seconds" % (time.monotonic() - t0))
            return 2
        scopes = [(urllib.parse.urlsplit(u).netloc.lower(), a.prefix or _dir(urllib.parse.urlsplit(u).path))
                  for u in seeds]
        domain = collections.Counter(urllib.parse.urlsplit(u).netloc.lower() for u in seeds).most_common(1)[0][0]
        results = crawl(b, seeds, scopes, a.depth or 0, a.max_pages, {})
        log.append("list: %d URLs, depth %d" % (len(seeds), a.depth or 0))
        target = a.list
    else:
        u = a.url if re.match(r"https?://", a.url) else "https://" + a.url
        p = urllib.parse.urlsplit(u)
        prefix = a.prefix or _dir(p.path)
        prefix = "/" + prefix.strip("/") + "/" if prefix.strip("/") else "/"
        domain = p.netloc.lower()
        urls, meta = discover(b, u, prefix, log)
        if urls:
            results = crawl(b, [u] + urls, [(domain, prefix)], 0, a.max_pages + 1, meta.get("sitemap_lastmod", {}))
        else:
            depth = 2 if a.depth is None else a.depth
            log.append("links from %s down to depth %d" % (prefix, depth))
            results = crawl(b, [u], [(domain, prefix)], depth, a.max_pages, {})
        target = u
    dest = a.out or os.path.join("docs_fetch", "%s_%s" % (re.sub(r"[^\w.\-]+", "_", domain), today))
    ok = [r for r in results if r.get("status") == "ok"]
    failed = [r for r in results if r.get("status") == "failed"]
    blocked = [r for r in results if r.get("status") == "robots"]
    secs = time.monotonic() - t0
    header = ("<!-- docs_fetch %s - %s - %s - %d pages - discovery: %s -->\n"
              % (today, target, dt.datetime.now().strftime("%H:%M"), len(ok), " - ".join(log) or "-"))
    if results:
        write(dest, results, meta, header)
    chars = sum(len(r.get("text", "")) for r in ok)
    print("docs_fetch - %s" % target)
    for line in log:
        print("  discovery: %s" % line)
    print("  output: %s  (%d HTTP requests, %d connections)" % (dest, b.requests, b.connections))
    for r in failed[:20]:
        print("  failed: %s [%s]" % (r["url"], r.get("error") or r.get("http")))
    which = ""
    if failed:
        lst = ", ".join("%s [%s]" % (r["url"], r.get("error") or r.get("http")) for r in failed[:20])
        which = " (%s%s)" % (lst, ", ... +%d in index.json" % (len(failed) - 20) if len(failed) > 20 else "")
    extra = ", %d blocked by robots.txt" % len(blocked) if blocked else ""
    print("%d pages, %d failed%s, {:,} chars, %.1f seconds%s".format(chars)
          % (len(ok), len(failed), which, secs, extra))
    if not ok:
        return 2
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
