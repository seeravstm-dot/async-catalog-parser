# async-catalog-parser

[![tests](https://github.com/seeravstm-dot/async-catalog-parser/actions/workflows/ci.yml/badge.svg)](https://github.com/seeravstm-dot/async-catalog-parser/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue)
![tests count](https://img.shields.io/badge/tests-110-brightgreen)

A resumable async catalog crawler. Kill it at hour 40 of a crawl, start it
again, and it continues from where it stopped instead of starting over.

Built after collecting ~6 300 dealer product records out of a ~194 000-URL
industrial parts catalog, where the three things that actually went wrong were
never the parsing: the process died, the site started answering 429, and a
layout change quietly turned good pages into blank rows.

## Run it

```bash
docker compose up
```

That starts a **local** catalog that fights back — cookie gate, HTTP 429 every
11th request, prices only in an embedded JSON blob — and crawls it. No external
site is touched.

```
60 products, 66 urls discovered, 0 failures (0 dead) in 5.9s - 10.1 products/s
queue: done 69, pending 0, dead 0
```

Without Docker:

```bash
pip install -r requirements-dev.txt
python -m demo.site --port 8099 &
python -m parser.cli crawl --seed http://127.0.0.1:8099/ --workers 4
python -m parser.cli stats
```

## The part worth reading

**[`parser/queue.py`](parser/queue.py) — why a crawl resumes.** Every URL is a
row with an explicit state, and a worker holds a *lease*, not a lock. When a
worker dies the lease expires and the URL goes back out; attempts are counted
at claim time, so a URL that reliably kills its worker still runs out of
attempts and lands in the dead-letter list instead of looping forever.

**[`parser/browser.py`](parser/browser.py) — rate limiting and bot checks.**
Throttling is per host with jitter, and a 429 seen by one worker cools down
the host for *all* of them. A soft cookie gate is special-cased: the response
that blocks you is the one that hands you the cookie, so retrying at once gets
straight through. Measured on the demo site — serving out the 60-second
penalty instead took the same crawl from 5.9 s to 64.7 s.

**[`parser/extract.py`](parser/extract.py) — refusing to write bad rows.** A
price of `0.00` means "log in to see the price", i.e. the dealer session
expired; a page that returns HTTP 200 without its data container means a bot
check slipped past detection. Both raise instead of producing a row. A missing
product is a retry; a silently empty one is how a dataset gets poisoned.

## Resuming, for real

```
$ python -m parser.cli crawl --seed http://127.0.0.1:8099/ --max-items 20
21 products ...        queue: done 26, pending 22, dead 0

$ python -m parser.cli crawl          # no seed needed
39 products ...        queue: done 69, pending 0,  dead 0

$ wc -l data/products.jsonl
60                                     # 60 unique SKUs, nothing written twice
```

Deduplication is a `UNIQUE` constraint, not an in-memory set: a crawl running
for days across restarts cannot keep the seen-set in RAM, and the same product
linked from two categories must not become two rows.

## Tests

```bash
python -m pytest        # 110 tests in ~1s, no network and no browser needed
```

The interesting ones are in
[`tests/test_queue.py`](tests/test_queue.py) (lease expiry, backoff growth,
crash-and-resume — on a fake clock, so no test sleeps) and
[`tests/test_http_fetcher.py`](tests/test_http_fetcher.py), which runs the real
fetcher against `httpx.MockTransport` to script a cookie gate, a 429 with
`Retry-After`, and a 200 response with the data missing.

## Layout

```
parser/queue.py      SQLite queue: leases, retry backoff, dead letters
parser/browser.py    rate limiting, bot-check detection, HTTP + Playwright fetchers
parser/extract.py    ld+json first, selectors second, validation always
parser/pipeline.py   asyncio worker pool, lease heartbeat, graceful stop
parser/export.py     JSONL sink (append-only: a killed run loses one line, not the file)
demo/site.py         the local target site, with its defences
```

## Notes

- `--fetcher http` is the default and handles any site that ships its data in
  the HTML. `--fetcher browser` (Playwright, `requirements-browser.txt`) is for
  pages that genuinely render client-side; it costs ~300 MB of RAM per browser
  and a second or two per page, which is why it is not the default.
- Proxies: `--proxy http://user:pass@host:3128` or `socks5://host:1080`.
- Politeness is configuration, not decoration. `--rps` is per host and
  defaults to 2. Check the target's `robots.txt` and terms before pointing
  this at anything you do not own.

MIT licensed.
