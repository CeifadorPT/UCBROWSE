# UC Browser

A free, local **UnknownCheats** browser. No paid API (no Firecrawl).

It drives a real, headed **Chrome** over the DevTools protocol (CDP) with a persistent
profile. There is no headless mode: Cloudflare's browser check answers headless Chrome
and plain HTTP with a 403 challenge page, while this Chrome window passes it and keeps
the clearance cookies in the profile for later runs.

## Requirements

- Windows, Python 3.10+
- Google Chrome
- Python package: `websockets` (`pip install -r requirements.txt`)
- Internet access to unknowncheats.me

Chrome is launched with `--remote-debugging-port=9333` and
`--user-data-dir=<repo>\profile` on first use. If Chrome is closed, the next command
re-launches it on the same profile.

## Usage

Run from the folder containing `uc.py` (or use `uc.cmd ...` on Windows):

```
python uc.py open <url>            # navigate, wait for Cloudflare, save text + links
python uc.py search <query>        # DuckDuckGo html search, restricted to unknowncheats.me
python uc.py gsearch <query>       # Google search of UC; --sort date / --days N / --forum rust
python uc.py forum [rust] [N]      # thread list of a forum page (default rust, page 1)
python uc.py links --grep RE       # links of the last opened page
python uc.py eval "<js>"           # evaluate JavaScript in the current tab
python uc.py tabs | status | close
```

### Threads

```
python uc.py thread <url|id>                    # all pages if <= 12, else page 1
python uc.py thread <url|id> --all              # every page
python uc.py thread <url|id> --pages 2,3        # fetch more answers later
python uc.py thread <url|id> --last 5           # last 5 pages
python uc.py thread <url|id> --grep "overlay"   # regex over posts, newest first
python uc.py posts <thread-id> --grep "overlay" # grep already-saved posts (no network)
```

`thread` / `offsets` resolve the canonical thread URL, find the total page count from
the page, fetch the requested pages one by one, and parse every post (author, date,
post id, text) into JSON. Threads with <= 12 pages are fetched completely by default;
big threads use `--last N` / `--pages ...`.

### Rust offsets thread

```
python uc.py offsets                # Rust "Reversal, Structs and Offsets", last 5 pages
python uc.py offsets --last 10
python uc.py offsets --pages 1390,1391
python uc.py offsets --grep "offsets" --show 20
```

### Time-sorted search

```
python uc.py gsearch "discord overlay" --forum rust --sort date --days 30
python uc.py gsearch "overlay detection" --forum anti-cheat-research --sort date
```

`gsearch` parses Google results (title, cite, date, snippet), resolves each Google
goto link to the real UC thread URL by navigating it, and can sort newest-first or
filter by age (`--days N`).

Subforums of interest: **Rust** (`/forum/rust/`) and **Anti-Cheat Research**
(`/forum/anti-cheat-research/`).

## What gets saved

Everything is JSON/text under the repo folder so it can be read later:

- `pages/<slug>.txt` — URL, title, page innerText
- `pages/<slug>.links.json` — every anchor (text + href)
- `pages/search_<hash>.json`, `pages/gsearch_<hash>.json` — search results
- `threads/<thread-id>/page_<n>.json` — per-page posts:
  `post_id, author, date, ts, text, url, page`
- `threads/<thread-id>/all_posts.json` — combined posts from fetched pages
- `threads/<thread-id>/meta.json` — title, url, fetched pages
- `threads/<thread-id>/grep_hits.json` — `--grep` matches
- `last.json` / `state.json` — most recent page and last-used tab

`.gitignore` excludes `profile/`, `pages/`, `threads/`, caches and state files.

## Notes

- Chrome DevTools listens on `127.0.0.1:9333` only.
- The first open after a long break may sit on the Cloudflare challenge for a few
  seconds; `open` waits up to 90 s for the real page (including localized
  "validating your request" screens).
- `search` goes through `html.duckduckgo.com`; `gsearch` goes through Google in the
  same Chrome tab.
- Nothing is injected into any game; this is a plain Chrome window.
