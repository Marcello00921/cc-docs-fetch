# cc-docs-fetch

Download a whole documentation site, a site section or a GitHub repository into one `all.md`, so
a coding agent (Claude Code or any other) can read it end to end from a local file instead of
fetching one page per tool call.

```sh
python docs_fetch.py --url https://example.com/docs/getting-started
python docs_fetch.py --url https://example.com/docs/en/overview --prefix /docs/en/
python docs_fetch.py --list urls.txt --depth 1
python docs_fetch.py --repo owner/name
```

Then tell the agent: *"read docs_fetch/example.com_2026-10-06/all.md before you answer"*.

## Example

The English Claude Code docs, fetched on 23 Nov 2026 from a home connection:

```sh
MSYS_NO_PATHCONV=1 python docs_fetch.py --url https://code.claude.com/docs/en/overview --prefix /docs/en/
```

```
  discovery: /docs/llms.txt (216 URLs, 205 under prefix /docs/en/)
206 pages, 0 failed, 10,798,600 chars, 5.8 seconds
```

| run | connections | pages | failed | time |
|---|---|---|---|---|
| 1 | 8 (default) | 206 | 0 | 5.8 s |
| 2 | 8 (default) | 206 | 0 | 6.0 s |
| 3 | 1 (`--connections 1`) | 206 | 0 | 38.6 s |

`llms.txt` gave the page list, so nothing was crawled. The agent then reads one local `all.md`
instead of making ~200 separate web fetches.

## How it finds the pages

1. **`llms.txt`** in the URL's folder or any parent folder. If there is none, **`llms-full.txt`**.
   Only the links under `--prefix` are kept. The default prefix is the folder of the URL.
2. **`sitemap.xml`**, including sitemaps listed in `robots.txt` and one level of sitemap index.
   `lastmod` becomes the page date.
3. With no index that covers the prefix, it **follows links** inside the same path prefix, up to
   `--depth` hops (default 2).

For each page it takes **Markdown when the site offers it**: a `.md` URL, `Accept: text/markdown`,
or the `.md` suffix that many doc hosts serve. If the host has no `.md`, it stops trying after 3
misses. Otherwise the HTML becomes text from `<article>`/`<main>`. Scripts, styles, nav and footer
are dropped, images keep their alt text, and code blocks keep their indentation. It also removes
the "Documentation Index" banner that some doc hosts paste into every page.

`--repo owner/name` reads repository metadata, the full file tree, the latest commits, the latest
issues and PRs (bodies, not comments), plus README, LICENSE and the text files under `docs/`. It
uses the GitHub API and raw.githubusercontent.com. Without a token the API allows 60 requests per
hour, and repo mode uses 4. `GITHUB_TOKEN` or `GH_TOKEN` is used if set.

## Fast and polite

- about 8 parallel connections (`--connections`);
- retries with exponential backoff on 429, 5xx and network errors (`--retries`, `--backoff`);
  `Retry-After` is honored, and a 429 pauses the whole host, not just one request;
- 404 is never retried;
- `robots.txt` is respected when crawling a site (`--ignore-robots` only with the site owner's OK).

## Output

`./docs_fetch/<domain>_<YYYY-MM-DD>/` (or `--out`):

| file | content |
|---|---|
| `all.md` | every page, each with a header: title, URL, date, size |
| `pages/` | one `.md` per page (`host__path.md`) |
| `index.json` | url, title, chars, date, status, HTTP code, source, attempts, error |
| `llms.txt` / `sitemap_urls.txt` | the index that was used |

The last line printed is always
`N pages, M failed (which), X chars, T seconds`.

Exit codes: `0` everything downloaded, `1` some pages failed (listed), `2` nothing found,
`3` usage error.

On Windows Git Bash, a `--prefix` like `/docs/en/` is rewritten into a Windows path by MSYS. The tool
detects this and asks you to run with `MSYS_NO_PATHCONV=1`.

## Requirements

Python 3.8+ and the standard library only.

## Tests

```sh
python -m unittest -v
```

The suite runs against a local fake HTTP server, with no network. It covers `llms.txt`, prefix
scoping, parallelism (peak connections and wall time), 429 retry, 500 and 404 handling, the exit
code and summary line, front matter, the banner cleanup, HTML cleanup, crawl depth, robots.txt,
sitemap `lastmod`, `Accept: text/markdown`, repo mode and usage errors. Three negative controls
turn off retry, parallelism and robots.txt, and confirm the same checks catch it.

Written up in Portuguese for Brazilian developers: [Claude Code field guide (PT-BR)](https://guia.agrodocai.com.br/).

## License

MIT, see [LICENSE](LICENSE).
