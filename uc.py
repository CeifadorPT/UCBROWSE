#!/usr/bin/env python3
"""UC Browser - a free local UnknownCheats reader for the agent.

Drives a real, headed Chrome via the DevTools protocol with a persistent profile
(C:\\dev\\uc\\profile). The Cloudflare browser check is passed by the real browser;
headless Chrome and plain HTTP clients get the 403/challenge page.

Usage (from any directory):
    python C:\\dev\\uc\\uc.py open <url>          navigate, wait for Cloudflare, save text + links
    python C:\\dev\\uc\\uc.py search <query>      DuckDuckGo html search restricted to unknowncheats.me
    python C:\\dev\\uc\\uc.py forum [rust] [N]    thread list of a forum page (default rust, page 1)
    python C:\\dev\\uc\\uc.py links [--grep RE]   links of the last opened page
    python C:\\dev\\uc\\uc.py eval "<js>"          evaluate javascript in the current tab
    python C:\\dev\\uc\\uc.py tabs | status | close

Saved pages: C:\\dev\\uc\\pages\\<slug>.txt (+ .links.json). C:\\dev\\uc\\last.json points at
the most recent one. Nothing here is paid: it's Chrome + the DevTools protocol.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime, timedelta

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent
PROFILE = ROOT / "profile"
PAGES = ROOT / "pages"
LAST = ROOT / "last.json"
STATE = ROOT / "state.json"
PORT = 9333
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
BASE = "https://www.unknowncheats.me/forum/"
HDRS = {"User-Agent": "Mozilla/5.0"}

CHALLENGE_TITLES = ("just a moment", "checking your browser", "attention required",
                    "a validar", "validando", "validating your request",
                    "verifying you are human", "vérification", "verificação",
                    "überprüfung", "verificando", "comprobando")
CHALLENGE_TEXT = ("a validar o seu pedido", "vai poder continuar dentro de alguns segundos",
                  "checking your browser", "verifying you are human", "just a moment",
                  "enable javascript and cookies to continue",
                  "checking if the site connection is secure")


# ----------------------------------------------------------------------------- CDP plumbing
def _jget(path: str, timeout: float = 3.0):
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def chrome_alive() -> bool:
    try:
        _jget("/json/version", 1.5)
        return True
    except Exception:
        return False


def ensure_chrome() -> None:
    if chrome_alive():
        return
    PROFILE.mkdir(parents=True, exist_ok=True)
    args = [
        CHROME,
        f"--remote-debugging-port={PORT}",
        "--remote-allow-origins=*",
        f"--user-data-dir={PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--window-size=1280,960",
        "--window-position=30,30",
        "about:blank",
    ]
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    for _ in range(80):
        time.sleep(0.4)
        if chrome_alive():
            return
    raise SystemExit("could not start Chrome / devtools endpoint on port %d" % PORT)


def page_tabs():
    tabs = [p for p in _jget("/json/list") if p.get("type") == "page"]
    return tabs


def current_tab():
    tabs = page_tabs()
    if not tabs:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/json/new?about:blank", method="PUT")
        urllib.request.urlopen(req, timeout=5).read()
        tabs = page_tabs()
    # stick to the tab we were last using - Chrome can have several page targets
    try:
        want = json.loads(STATE.read_text(encoding="utf-8")).get("tab")
        for t in tabs:
            if t.get("id") == want:
                return t
    except Exception:
        pass
    # prefer a normal http(s) page over a chrome:// tab
    tabs.sort(key=lambda p: 0 if str(p.get("url", "")).startswith("http") else 1)
    try:
        STATE.write_text(json.dumps({"tab": tabs[0].get("id")}), encoding="utf-8")
    except Exception:
        pass
    return tabs[0]


class Tab:
    """One CDP websocket connection to a page target."""

    def __init__(self, ws):
        self.ws = ws
        self.n = 0

    async def send(self, method: str, **params):
        self.n += 1
        mid = self.n
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            raw = await self.ws.recv()
            m = json.loads(raw)
            if m.get("id") == mid:
                return m

    async def ev(self, expr: str):
        m = await self.send("Runtime.evaluate", expression=expr, returnByValue=True,
                            awaitPromise=True)
        res = m.get("result", {})
        if res.get("exceptionDetails"):
            raise RuntimeError("JS exception: %s" % str(res.get("exceptionDetails"))[:500])
        r = res.get("result", {})
        if r.get("subtype") == "error":
            raise RuntimeError("JS error: %s" % r.get("description"))
        return r.get("value")


async def _with_tab(coro_fn):
    import websockets
    tabinfo = current_tab()
    try:
        STATE.write_text(json.dumps({"tab": tabinfo.get("id")}), encoding="utf-8")
    except Exception:
        pass
    async with websockets.connect(tabinfo["webSocketDebuggerUrl"], max_size=None) as ws:
        tab = Tab(ws)
        return await coro_fn(tab)


def _page_info_js():
    return ("JSON.stringify({t: document.title||'', r: document.readyState||'', "
            "n: document.body ? document.body.innerText.length : 0, "
            "b: document.body ? document.body.innerText.slice(0,300) : '', "
            "cf: !!document.querySelector('#challenge-running,#challenge-stage,#cf-challenge-running,#challenge-form,.cf-browser-verification,iframe[src*=\\\"challenges.cloudflare.com\\\"]'), "
            "u: location.href||''})")


async def wait_ready(tab: Tab, timeout: float = 90.0):
    """Wait until the Cloudflare challenge (if any) is over and the document is loaded."""
    start = time.time()
    reloaded = False
    while time.time() - start < timeout:
        await asyncio.sleep(0.8)
        try:
            info = json.loads(await tab.ev(_page_info_js()))
        except Exception:
            continue
        t = (info.get("t") or "").lower()
        b = (info.get("b") or "").lower()
        is_challenge = (info.get("cf") or any(k in t for k in CHALLENGE_TITLES)
                        or any(k in b for k in CHALLENGE_TEXT))
        if is_challenge:
            # Cloudflare's localized "validating your request" screen shows a spinner and
            # automatically continues. Wait it out; if it sticks for 40 s, one reload usually
            # unsticks it, then give it a fresh timeout.
            if not reloaded and time.time() - start > 40:
                reloaded = True
                try:
                    await tab.send("Page.reload", ignoreCache=True)
                    start = time.time()
                except Exception:
                    pass
            continue
        if info.get("r") == "complete" and (info.get("n") or 0) > 20:
            await asyncio.sleep(0.5)
            return info
    raise RuntimeError("page did not become ready (Cloudflare challenge?) after %.0fs" % timeout)


async def get_page_text(tab: Tab) -> str:
    t = await tab.ev("document.body ? document.body.innerText : ''")
    return (t or "").replace("\r\n", "\n").replace("\r", "\n")


async def get_page_links(tab: Tab):
    js = """JSON.stringify(Array.from(document.querySelectorAll('a')).map(a => ({
        t: (a.innerText||'').trim().replace(/\\s+/g,' ').slice(0,300),
        h: a.href
    })).filter(x => x.h && /^https?:/i.test(x.h)))"""
    raw = await tab.ev(js)
    try:
        links = json.loads(raw or "[]")
    except Exception:
        links = []
    # dedupe on href, drop empties
    seen = set(); out = []
    for l in links:
        h = (l.get("h") or "").strip()
        if not h or h in seen:
            continue
        seen.add(h)
        out.append({"t": (l.get("t") or ""), "h": h})
    return out


# ----------------------------------------------------------------------------- saving
def slug_for(url: str) -> str:
    u = urllib.parse.urlparse(url)
    p = u.path.strip("/").replace("/", "_") or "page"
    p = re.sub(r"[^A-Za-z0-9._-]+", "_", p)[:80]
    h = hashlib.sha1(url.encode("utf-8", "replace")).hexdigest()[:6]
    return f"{p}_{h}"


def save_page(url: str, title: str, text: str, links) -> dict:
    PAGES.mkdir(parents=True, exist_ok=True)
    slug = slug_for(url)
    tp = PAGES / f"{slug}.txt"
    lp = PAGES / f"{slug}.links.json"
    tp.write_text("URL: %s\nTITLE: %s\n\n%s" % (url, title, text), encoding="utf-8")
    lp.write_text(json.dumps(links, ensure_ascii=False, indent=1), encoding="utf-8")
    meta = {"url": url, "title": title, "text": str(tp), "links": str(lp),
            "chars": len(text), "saved": time.strftime("%Y-%m-%d %H:%M:%S")}
    LAST.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


# ----------------------------------------------------------------------------- commands
async def _nav(url: str):
    async def run(tab: Tab):
        r = await tab.send("Page.navigate", url=url)
        if r.get("error"):
            raise RuntimeError(str(r["error"]))
        info = await wait_ready(tab)
        text = await get_page_text(tab)
        links = await get_page_links(tab)
        return info, text, links
    return await _with_tab(run)


def cmd_open(args):
    ensure_chrome()
    info, text, links = asyncio.run(_nav(args.url))
    title = info.get("t", "")
    meta = save_page(info.get("u", args.url), title, text, links)
    print("TITLE:", title)
    print("URL:  ", info.get("u", args.url))
    print("TEXT:  %d chars -> %s" % (meta["chars"], meta["text"]))
    print("LINKS: %d -> %s" % (len(links), meta["links"]))
    print("---- first 600 chars ----")
    print(text[:600])
    return meta


def decode_ddg(href: str) -> str:
    if "duckduckgo.com/l/" in href:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
        if "uddg" in q:
            return urllib.parse.unquote(q["uddg"][0])
    return href


def cmd_search(args):
    ensure_chrome()
    q = " ".join(args.query)
    if "site:" not in q:
        q = "site:unknowncheats.me " + q
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(q) + "&kl=us-en"
    info, text, links = asyncio.run(_nav(url))
    # parse result anchors + snippets
    async def rem():
        async def run(tab: Tab):
            js = """JSON.stringify({
              a: Array.from(document.querySelectorAll('.result__a')).map(a => [a.innerText.trim(), a.href]),
              s: Array.from(document.querySelectorAll('.result__snippet')).map(s => s.innerText.trim())
            })"""
            return await tab.ev(js)
        return await _with_tab(run)
    raw = asyncio.run(rem())
    d = json.loads(raw or "{}")
    arr = d.get("a", [])
    snips = d.get("s", [])
    out = []
    for i, (title, href) in enumerate(arr):
        out.append({"n": i + 1, "title": title, "url": decode_ddg(href),
                    "snippet": snips[i] if i < len(snips) else ""})
    # save as a small file too
    PAGES.mkdir(parents=True, exist_ok=True)
    sp = PAGES / ("search_" + hashlib.sha1(q.encode()).hexdigest()[:8] + ".json")
    sp.write_text(json.dumps({"query": q, "results": out}, ensure_ascii=False, indent=1),
                  encoding="utf-8")
    print("SEARCH:", q)
    for r in out:
        print("[%d] %s\n    %s" % (r["n"], r["title"], r["url"]))
        if r["snippet"]:
            print("    %s" % r["snippet"][:240])
    print("\n%d results -> %s" % (len(out), sp))
    return out


def cmd_forum(args):
    ensure_chrome()
    forum = args.forum
    page = args.page or 1
    if page <= 1:
        url = f"{BASE}{forum}/"
    else:
        url = f"{BASE}{forum}/index{page}.html"
    info, text, links = asyncio.run(_nav(url))
    meta = save_page(info.get("u", url), info.get("t", ""), text, links)
    # thread links look like /forum/rust/123456-some-title.html
    th = [l for l in links if re.search(r"/forum/[^/]+/\d+-", l["h"]) and l["h"].endswith(".html")]
    seen = set(); rows = []
    for l in th:
        if l["h"] in seen:
            continue
        tt = (l.get("t") or "").strip()
        if not tt or tt.isdigit() or tt.lower() == "last page" or "-post" in l["h"]:
            continue
        seen.add(l["h"])
        rows.append(l)
    print("FORUM:", forum, "page", page, "|", info.get("t", ""))
    for i, l in enumerate(rows[:60]):
        print("[%d] %s\n    %s" % (i + 1, l["t"][:120], l["h"]))
    print("\n%d thread links (%d chars saved -> %s)" % (len(rows), meta["chars"], meta["text"]))
    return rows


def cmd_links(args):
    if not LAST.exists():
        raise SystemExit("no page opened yet - run: uc.py open <url>")
    meta = json.loads(LAST.read_text(encoding="utf-8"))
    links = json.loads(Path(meta["links"]).read_text(encoding="utf-8"))
    rx = re.compile(args.grep, re.I) if args.grep else None
    rows = [l for l in links if (not rx or rx.search((l.get("t", "") + " " + l["h"])))]
    for i, l in enumerate(rows[: args.limit]):
        print("[%d] %s\n    %s" % (i + 1, l.get("t", "")[:140], l["h"]))
    print("\n%d link(s) shown of %d (page: %s)" % (min(len(rows), args.limit), len(links), meta.get("url")))


def cmd_eval(args):
    ensure_chrome()
    async def run(tab: Tab):
        return await tab.ev(args.js)
    v = asyncio.run(_with_tab(run))
    if isinstance(v, str):
        print(v)
    else:
        print(json.dumps(v, ensure_ascii=False))


def cmd_tabs(_args):
    for p in page_tabs():
        print(p.get("id"), "|", p.get("title"), "|", p.get("url"))


def cmd_status(_args):
    print("chrome:", "alive" if chrome_alive() else "not running")
    if chrome_alive():
        cmd_tabs(None)
    if LAST.exists():
        meta = json.loads(LAST.read_text(encoding="utf-8"))
        print("last:", meta.get("title"), "|", meta.get("url"), "|", meta.get("text"))


def cmd_close(_args):
    if not chrome_alive():
        print("chrome not running")
        return
    import websockets
    v = _jget("/json/version")

    async def run():
        async with websockets.connect(v["webSocketDebuggerUrl"], max_size=None) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
            try:
                await asyncio.wait_for(ws.recv(), timeout=2)
            except Exception:
                pass
    asyncio.run(run())
    print("closed")


# ----------------------------------------------------------------------------- threads
THREADS = ROOT / "threads"
REVERSAL_URL = "https://www.unknowncheats.me/forum/rust/164256-rust-reversal-structs-offsets.html"

POSTS_JS = r"""
JSON.stringify(Array.from(document.querySelectorAll('table[id^="post"]')).map(function(t){
  var id=(t.id||'').replace('post','');
  var msg=t.querySelector('[id^="post_message_"]');
  var th=t.querySelector('td.thead');
  var us=t.querySelector('a.bigusername');
  return {id:id, date: th ? th.innerText.replace(/\s+/g,' ').trim() : '',
          author: us ? us.innerText.trim() : '', text: msg ? msg.innerText : ''};
}))
"""


async def _fetch_full(url: str):
    """Navigate one tab to url; return (info, text, links, rawPosts)."""
    async def run(tab: Tab):
        await tab.send("Page.navigate", url=url)
        info = await wait_ready(tab)
        text = await get_page_text(tab)
        links = await get_page_links(tab)
        raw = await tab.ev(POSTS_JS)
        try:
            posts = json.loads(raw or "[]")
        except Exception:
            posts = []
        return info, text, links, posts
    return await _with_tab(run)


def eval_now(js: str):
    async def run(tab: Tab):
        return await tab.ev(js)
    return asyncio.run(_with_tab(run))


def _thread_id_of(url: str):
    m = re.search(r"/forum/[^/]+/(\d+)-", url or "")
    if m:
        return m.group(1)
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        for k in ("t", "p"):
            if qs.get(k) and qs[k][0].isdigit():
                return qs[k][0]
    except Exception:
        pass
    return None


_MONTHS = {m: i + 1 for i, m in enumerate(
    "january february march april may june july august september october november december".split())}
_MONTHS.update({m[:3]: i for m, i in _MONTHS.items()})


def _parse_post_datetime(s, now=None):
    """UC post dates: 'Today, 09:41 PM' / 'Yesterday, 04:04 PM' / '12th December 2015, 11:38 AM'."""
    s = " ".join((s or "").split())
    if not s:
        return None
    now = now or datetime.now()
    m = re.match(r"(?i)(today|yesterday),\s*(\d{1,2}):(\d{2})\s*(am|pm)", s)
    if m:
        h = int(m.group(2)) % 12 + (12 if m.group(4).lower() == "pm" else 0)
        d = now.replace(hour=h, minute=int(m.group(3)), second=0, microsecond=0)
        if m.group(1).lower() == "yesterday":
            d -= timedelta(days=1)
        return d
    m = re.match(r"(?i)(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)\s+(\d{4}),?\s*(\d{1,2}):(\d{2})\s*(am|pm)", s)
    if m:
        mi = _MONTHS.get(m.group(2).lower())
        if mi:
            h = int(m.group(4)) % 12 + (12 if m.group(6).lower() == "pm" else 0)
            try:
                return datetime(int(m.group(3)), mi, int(m.group(1)), h, int(m.group(5)))
            except ValueError:
                return None
    return None


def _thread_url_for_page(canon: str, page: int) -> str:
    p = urllib.parse.urlparse(canon)
    m = re.match(r"^(.*?)(?:-(\d+))?\.html$", p.path)
    if not m:
        return canon
    path = m.group(1) + ("" if page <= 1 else "-%d" % page) + ".html"
    return urllib.parse.urlunparse(p._replace(path=path, query="", fragment=""))


def _thread_total_pages(text: str, links, tid) -> int:
    total = 1
    m = re.search(r"Page\s+\d+\s+of\s+(\d+)", text or "")
    if m:
        total = int(m.group(1))
    for l in links or []:
        try:
            h = urllib.parse.urlparse(l.get("h", "")).path
        except Exception:
            continue
        if tid and ("/%s-" % tid) in h:
            mm = re.search(r"-(\d+)\.html$", h)
            if mm:
                total = max(total, int(mm.group(1)))
    return total


def _parse_page_list(spec: str):
    out = set()
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    return sorted(out)


def _thread_dir(tid) -> Path:
    d = THREADS / str(tid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _enrich_posts(raw_posts, now=None):
    now = now or datetime.now()
    out = []
    for p in raw_posts or []:
        dt = _parse_post_datetime(p.get("date", ""), now)
        pid = p.get("id") or p.get("post_id") or ""
        text = p.get("text") or ""
        out.append({
            "post_id": str(pid),
            "author": (p.get("author") or "").strip(),
            "date": (p.get("date") or "").strip(),
            "ts": dt.timestamp() if dt else None,
            "text": text,
            "url": "https://www.unknowncheats.me/forum/showthread.php?p=%s#post%s" % (pid, pid),
        })
    return out


def _store_thread_page(tid, page, info, posts):
    d = _thread_dir(tid)
    for p in posts:
        p["page"] = int(page)
    obj = {"thread_id": str(tid), "page": int(page), "url": info.get("u", ""),
           "title": info.get("t", ""), "fetched": datetime.now().isoformat(timespec="seconds"),
           "posts": posts}
    pf = d / ("page_%d.json" % page)
    pf.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    mp = d / "meta.json"
    meta = {}
    if mp.exists():
        try:
            meta = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    meta["thread_id"] = str(tid)
    meta["title"] = info.get("t", "")
    meta["url"] = info.get("u", "")
    meta.setdefault("pages", {})[str(page)] = {"file": str(pf), "posts": len(posts)}
    mp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return pf


def _thread_all_posts(tid):
    d = _thread_dir(tid)
    out = []
    pages = []
    for f in sorted(d.glob("page_*.json"), key=lambda p: int(p.stem.split("_")[1])):
        try:
            o = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        pages.append(o.get("page"))
        out.extend(o.get("posts", []))
    if out:
        (d / "all_posts.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out, pages


def _print_post_line(p, show_text=120):
    tx = " ".join((p.get("text") or "").split())
    print("[%s] %s | post %s | %s" % (p.get("date", ""), p.get("author", ""), p.get("post_id", ""), tx[:show_text]))
    print("    %s" % p.get("url", ""))


def cmd_thread(args):
    ensure_chrome()
    target = args.target
    if str(target).isdigit():
        target = "https://www.unknowncheats.me/forum/showthread.php?t=%s" % target
    info, text, links, rawposts = asyncio.run(_fetch_full(target))
    canon = info.get("u") or target
    tid = _thread_id_of(canon) or _thread_id_of(target)
    if not tid:
        raise SystemExit("could not parse thread id from %r" % target)
    total = _thread_total_pages(text, links, tid)
    now = datetime.now()
    first_posts = _enrich_posts(rawposts, now)
    _store_thread_page(tid, 1, info, first_posts)
    fetched = {1: first_posts}

    # which pages?
    want = None
    if getattr(args, "pages", None):
        want = _parse_page_list(args.pages)
    elif getattr(args, "last", None):
        want = list(range(max(1, total - args.last + 1), total + 1))
    elif getattr(args, "all", False):
        want = list(range(1, total + 1))
    if want is None:
        # a normal thread: just take all its pages; a monster thread: page 1 + hint
        want = list(range(1, total + 1)) if total <= 12 else [1]

    for n in want:
        if n == 1:
            continue
        if n < 1:
            continue
        url = _thread_url_for_page(canon, n)
        try:
            inf2, txt2, links2, raw2 = asyncio.run(_fetch_full(url))
        except Exception as e:
            print("page %d FAILED: %s" % (n, e))
            continue
        posts2 = _enrich_posts(raw2, now)
        _store_thread_page(tid, n, inf2, posts2)
        fetched[n] = posts2
        newest_txt = "?"
        tp = [p for p in posts2 if p.get("ts")]
        if tp:
            newest_txt = max(tp, key=lambda p: p["ts"])["date"]
        print("page %d: %d posts, newest %s" % (n, len(posts2), newest_txt))

    allposts, pages = _thread_all_posts(tid)
    print("\nTHREAD %s | %s" % (tid, info.get("t", "")))
    print("total pages: %d | fetched: %s" % (total, ",".join(str(x) for x in pages)))
    print("saved -> %s (all_posts.json)" % _thread_dir(tid))
    newest = [p for p in allposts if p.get("ts")]
    if newest:
        nw = max(newest, key=lambda p: p["ts"])
        print("newest: %s | %s | post %s" % (nw["date"], nw["author"], nw["post_id"]))
    # hint for the next page(s)
    missing = []
    if getattr(args, "pages", None) or getattr(args, "last", None) or args.all:
        missing = [p for p in want if p not in fetched]
    else:
        missing = list(range(1, total + 1)) if total <= 12 else []
    if total > 1:
        print("more: uc.py thread %s --pages <n[,n]|a-b>   (e.g. --pages %d,%d)" % (
            tid, max(1, total - 1), total))

    if getattr(args, "grep", None):
        rx = re.compile(args.grep, re.I)
        hits = [p for p in allposts if rx.search(p.get("text", "") or "")]
        hits.sort(key=lambda p: p.get("ts") or 0, reverse=True)
        print("\n%d match(es) for /%s/ (newest first):" % (len(hits), args.grep))
        for p in hits[: getattr(args, "show", 20)]:
            _print_post_line(p, 200)
        gf = _thread_dir(tid) / "grep_hits.json"
        gf.write_text(json.dumps(hits, ensure_ascii=False), encoding="utf-8")
        print("matches -> %s" % gf)
    return allposts


def cmd_offsets(args):
    args.target = REVERSAL_URL
    if not getattr(args, "pages", None) and not getattr(args, "last", None) and not getattr(args, "all", False):
        args.last = 5
    return cmd_thread(args)


def cmd_posts(args):
    """Read the already-saved thread posts (no network); newest first, optional regex."""
    d = _thread_dir(args.tid)
    fp = d / "all_posts.json"
    if fp.exists():
        posts = json.loads(fp.read_text(encoding="utf-8"))
    else:
        posts, _pages = _thread_all_posts(args.tid)
    if args.page:
        posts = [p for p in posts if p.get("page") == args.page]
    if args.grep:
        rx = re.compile(args.grep, re.I)
        posts = [p for p in posts if rx.search(p.get("text", "") or "")]
    posts.sort(key=lambda p: p.get("ts") or 0, reverse=True)
    for p in posts[: args.show]:
        tx = " ".join((p.get("text") or "").split())
        print("[%s] %s | post %s | page %s | %s" % (
            p.get("date", ""), p.get("author", ""), p.get("post_id", ""), p.get("page", "?"), tx[:220]))
        print("    %s" % p.get("url", ""))
    print("\n%d post(s) (newest first)" % len(posts))


# ----------------------------------------------------------------------------- google search (sorted / filtered)
def _cite_to_url(cite: str) -> str:
    c = (cite or "").replace("\n", " ").replace("›", "/")
    tail = c.rstrip(". ").split("/")[-1].strip()
    if "..." in tail or "\u2026" in tail:
        return ""
    m = re.search(r"(\d+)(?:-post(\d+))?", tail)
    if not m:
        return ""
    if m.group(2):
        return "https://www.unknowncheats.me/forum/showthread.php?p=%s" % m.group(1)
    return "https://www.unknowncheats.me/forum/showthread.php?t=%s" % m.group(1)


def _google_date_from_text(txt: str, now=None):
    now = now or datetime.now()
    s = " ".join((txt or "").split())
    m = re.search(r"\b(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{4})\b", s)
    if m:
        try:
            d = datetime(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
            return m.group(0), d.timestamp()
        except Exception:
            pass
    m = re.search(r"\b(\d+)\s+(hour|hours|day|days|week|weeks|month|months|year|years)\s+ago\b", s, re.I)
    if m:
        n = int(m.group(1)); u = m.group(2).lower().rstrip("s")
        d = now - {"hour": timedelta(hours=n), "day": timedelta(days=n), "week": timedelta(weeks=n),
                   "month": timedelta(days=30 * n), "year": timedelta(days=365 * n)}[u]
        return m.group(0), d.timestamp()
    if "yesterday" in s.lower():
        return "Yesterday", (now - timedelta(days=1)).timestamp()
    if "today" in s.lower():
        return "Today", now.timestamp()
    return "", None


GOOGLE_RESULTS_JS = r"""
JSON.stringify(Array.from(document.querySelectorAll('a h3')).map(function(h){
  var a = h.closest('a');
  if (!a) return null;
  var b = a.closest('div.MjjYud') || a.parentElement.parentElement.parentElement;
  var c = b ? b.querySelector('cite') : null;
  return {title: h.innerText, href: a.href, cite: c ? c.innerText : '', text: b ? b.innerText.slice(0, 1200) : ''};
}).filter(Boolean))
"""


def _google_search(query, sort_date=False, num=20, start=0, forum=None):
    q = query
    if forum:
        q += " site:unknowncheats.me/forum/%s" % forum
    elif "site:" not in q:
        q = "site:unknowncheats.me " + q
    params = {"q": q, "hl": "en", "num": str(num)}
    if start:
        params["start"] = str(start)
    if sort_date:
        params["tbs"] = "sbd:1"
    url = "https://www.google.com/search?" + urllib.parse.urlencode(params)
    info, text, links = asyncio.run(_nav(url))
    raw = eval_now(GOOGLE_RESULTS_JS)
    try:
        blocks = json.loads(raw or "[]")
    except Exception:
        blocks = []
    now = datetime.now()
    out = []
    for b in blocks:
        when, ts = _google_date_from_text(b.get("text", ""), now)
        u = _cite_to_url(b.get("cite", ""))
        snippet = b.get("text", "")
        # cut the snippet after the source line (keep it short)
        out.append({"title": b.get("title", ""), "url": u,
                    "href": b.get("href", ""), "cite": b.get("cite", ""),
                    "when": when, "ts": ts, "snippet": snippet[:500]})
    if sort_date:
        out.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    return out, q, url


def cmd_gsearch(args):
    ensure_chrome()
    results, q, google_url = _google_search(" ".join(args.query), sort_date=(args.sort == "date"),
                                            num=getattr(args, "num", 20), start=getattr(args, "start", 0),
                                            forum=getattr(args, "forum", None))
    if getattr(args, "days", 0):
        cutoff = (datetime.now() - timedelta(days=args.days)).timestamp()
        results = [r for r in results if r.get("ts") and r["ts"] >= cutoff]
    # Google shows truncated cites (".../7...") and its href is a /goto?url=... redirect.
    # Resolve each result by navigating to its goto link: the final URL is the real thread.
    max_res = getattr(args, "resolve", 20)
    for i, r in enumerate(results):
        if i >= max_res:
            break
        href = r.get("href") or ""
        if not href:
            continue
        if r.get("url") and r["url"].startswith("https://www.unknowncheats.me/") and "showthread" not in r["url"]:
            continue
        try:
            inf, _t, _l = asyncio.run(_nav(href))
            r["url"] = inf.get("u") or r.get("url", "")
            r["resolved_title"] = inf.get("t", "")
        except Exception as e:
            print("resolve failed [%d]: %s" % (i + 1, e))
    for i, r in enumerate(results):
        print("[%d] %s | %s" % (i + 1, r.get("when") or "?", r.get("title", "")))
        print("    %s" % r.get("url", ""))
        sn = " ".join(r.get("snippet", "").split())
        print("    %s" % sn[:280])
    PAGES.mkdir(parents=True, exist_ok=True)
    fp = PAGES / ("gsearch_" + hashlib.sha1(q.encode("utf-8", "replace")).hexdigest()[:8] + ".json")
    fp.write_text(json.dumps({"query": q, "sort": args.sort, "results": results}, ensure_ascii=False, indent=1),
                  encoding="utf-8")
    LAST.write_text(json.dumps({"url": "https://www.google.com/search?q=" + urllib.parse.quote_plus(q),
                                "title": "google: " + q, "text": "", "links": str(fp),
                                "chars": 0}, ensure_ascii=False), encoding="utf-8")
    print("\n%d results | query: %s -> %s" % (len(results), q, fp))
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="free local UnknownCheats browser via Chrome CDP")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("open", help="open a URL, wait for Cloudflare, save text + links")
    p.add_argument("url")
    p.set_defaults(fn=cmd_open)

    p = sub.add_parser("search", help="DuckDuckGo search restricted to unknowncheats.me")
    p.add_argument("query", nargs="+")
    p.set_defaults(fn=cmd_search)

    p = sub.add_parser("gsearch", help="Google search of UC; --sort date = newest first, --days N = age filter")
    p.add_argument("query", nargs="+")
    p.add_argument("--sort", choices=["relevance", "date"], default="relevance")
    p.add_argument("--num", type=int, default=20)
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--forum", default=None)
    p.add_argument("--days", type=int, default=0)
    p.add_argument("--resolve", type=int, default=20, help="resolve at most N google goto links to real URLs")
    p.set_defaults(fn=cmd_gsearch)

    p = sub.add_parser("thread", help="fetch a thread's post pages (all pages for normal threads)")
    p.add_argument("target", help="thread URL or id")
    p.add_argument("--pages", default=None, help="page list: 2,3 or 2-4")
    p.add_argument("--last", type=int, default=None, help="fetch the last N pages")
    p.add_argument("--all", action="store_true", help="fetch every page")
    p.add_argument("--grep", default=None, help="regex over post text; prints newest first")
    p.add_argument("--show", type=int, default=20)
    p.set_defaults(fn=cmd_thread)

    p = sub.add_parser("offsets", help="Rust Reversal, Structs and Offsets thread (last 5 pages by default)")
    p.add_argument("--pages", default=None)
    p.add_argument("--last", type=int, default=None)
    p.add_argument("--all", action="store_true")
    p.add_argument("--grep", default=None)
    p.add_argument("--show", type=int, default=20)
    p.set_defaults(fn=cmd_offsets)

    p = sub.add_parser("posts", help="grep the saved posts of a thread (no network), newest first")
    p.add_argument("tid")
    p.add_argument("--grep", default=None)
    p.add_argument("--page", type=int, default=None)
    p.add_argument("--show", type=int, default=20)
    p.set_defaults(fn=cmd_posts)

    p = sub.add_parser("forum", help="list threads of a forum page")
    p.add_argument("forum", nargs="?", default="rust")
    p.add_argument("page", nargs="?", type=int, default=1)
    p.set_defaults(fn=cmd_forum)

    p = sub.add_parser("links", help="print links of the last opened page")
    p.add_argument("--grep", default="")
    p.add_argument("--limit", type=int, default=80)
    p.set_defaults(fn=cmd_links)

    p = sub.add_parser("eval", help="evaluate JS in the current tab")
    p.add_argument("js")
    p.set_defaults(fn=cmd_eval)

    p = sub.add_parser("tabs"); p.set_defaults(fn=cmd_tabs)
    p = sub.add_parser("status"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("close"); p.set_defaults(fn=cmd_close)

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
