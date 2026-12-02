import atexit
import json
import re
import sys
import urllib.request
from pathlib import Path

from yt_dlp import YoutubeDL

ROOT_DIR = Path("downloads")
DOWNLOAD_DIR = ROOT_DIR  # becomes a per-playlist sub-folder while a playlist is downloaded
_ctx = {"prefix": ""}  # "01 - " style file prefix for numbered playlists
MAX_VIDEOS = 200  # max number of videos taken from a channel/playlist
MIN_SIZE_MB = 3  # files smaller than this are treated as failed downloads (usually ads)
DEFAULT_HEIGHTS = [1080, 720, 480, 360, 240]
URL_RE = re.compile(r"https?://(?:www\.)?aparat\.com/\S+")
VIDEO_RE = re.compile(r"aparat\.com/v/([\w-]+)")
MEDIA_RE = re.compile(r"\.(m3u8|mp4)(\?|$)", re.I)
VIDEO_EXTS = (".mp4", ".mkv", ".webm")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
MB = 1024 * 1024

_state = {"tip_shown": False}


# ---------------------------------------------------------------- browser ----
_B = {"pw": None, "browser": None}


def get_browser():
    """Start (once) a headless browser using the installed Edge/Chrome."""
    if _B["browser"]:
        return _B["browser"]
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed:  pip install playwright")
        return None
    _B["pw"] = sync_playwright().start()
    for channel in ("msedge", "chrome", None):  # installed browsers first, no download needed
        try:
            if channel:
                _B["browser"] = _B["pw"].chromium.launch(channel=channel, headless=True)
            else:
                _B["browser"] = _B["pw"].chromium.launch(headless=True)
            return _B["browser"]
        except Exception:
            continue
    print("No usable browser found. Install Microsoft Edge or Google Chrome.")
    return None


def close_browser():
    try:
        if _B["browser"]:
            _B["browser"].close()
        if _B["pw"]:
            _B["pw"].stop()
    except Exception:
        pass
    _B["browser"] = _B["pw"] = None


atexit.register(close_browser)


def browser_links(url):
    """Fully load a playlist/channel page, scroll to the end and collect video links."""
    browser = get_browser()
    if not browser:
        return []
    sel = 'a[href*="/v/"]'
    page = browser.new_page()
    # "networkidle" never happens on Aparat (ads/analytics keep requesting), so wait for the links instead
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector(sel, timeout=30000)
    except Exception:
        pass  # empty or slow page: collect whatever is there
    last, stable = -1, 0
    for _ in range(100):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1500)
        n = page.eval_on_selector_all(sel, "els => els.length")
        stable = stable + 1 if n == last else 0
        if stable >= 4:  # link count stopped growing -> reached the end
            break
        last = n
    hrefs = page.eval_on_selector_all(sel, "els => els.map(e => e.href)")
    page.close()
    ids = dict.fromkeys(VIDEO_RE.findall("\n".join(hrefs)))
    return [f"https://www.aparat.com/v/{i}" for i in ids]


def is_ad(u):
    low = u.lower()
    return "aparat-ads" in low or "/ads/" in low or "//ads." in low


def browser_media(url, wait_seconds=60):
    """Open a video page, start playback and capture the REAL stream URLs (ads are ignored)."""
    browser = get_browser()
    if not browser:
        return "", []
    found = []

    def on_response(r):
        if MEDIA_RE.search(r.url) and not is_ad(r.url) and r.url not in found:
            found.append(r.url)

    page = browser.new_page(user_agent=UA)
    page.on("response", on_response)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        for i in range(wait_seconds):  # a pre-roll ad may delay the real stream
            if found:
                break
            page.evaluate(
                "() => { const v = document.querySelector('video');"
                " if (v && v.paused) { v.muted = true; v.play().catch(() => {}); } }"
            )
            if i == 0:  # some players need one click on the video area
                try:
                    page.mouse.click(400, 300)
                except Exception:
                    pass
            page.wait_for_timeout(1000)
        page.wait_for_timeout(2000)  # let other quality variants show up
        title = page.title()
    finally:
        page.close()
    return title, found


# ---------------------------------------------------------------- links ------
def video_info(url):
    with YoutubeDL({"quiet": True, "skip_download": True, "noplaylist": True}) as ydl:
        return ydl.extract_info(url, download=False)


def scrape_links(url):
    """Fallback: extract video links from the raw page HTML."""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    ids = dict.fromkeys(re.findall(r"/v/([A-Za-z0-9]+)", html))
    return [f"https://www.aparat.com/v/{i}" for i in ids]


def collect_links(url):
    links = []
    try:
        with YoutubeDL({"quiet": True, "extract_flat": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        for e in (info or {}).get("entries") or []:
            u = e.get("url") or e.get("webpage_url")
            if u:
                links.append(u if u.startswith("http") else f"https://www.aparat.com/v/{u}")
    except Exception as exc:
        print(f"(yt-dlp could not read the list: {exc})")
    if not links:
        print("Opening a headless browser to read the list (may take a few seconds) ...")
        links = browser_links(url)
    if not links:
        links = scrape_links(url)
    return list(dict.fromkeys(links))[:MAX_VIDEOS]


def links_from_file(path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    ids = dict.fromkeys(VIDEO_RE.findall(text))
    return [f"https://www.aparat.com/v/{i}" for i in ids][:MAX_VIDEOS]


# ---------------------------------------------------------------- progress ---
class SilentLogger:
    def debug(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


def fmt_eta(s):
    if s is None:
        return "--:--"
    s = int(s)
    return f"{s // 60:02d}:{s % 60:02d}"


def make_hook(state):
    """Single-line progress bar (or one line per 10% when output is not a real terminal)."""
    tty = sys.stdout.isatty()
    state["step"] = -1

    def hook(d):
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            speed = (d.get("speed") or 0) / MB
            if total:
                pct = min(done * 100.0 / total, 100.0)
                bar = "#" * int(pct // 5) + "-" * (20 - int(pct // 5))
                line = f"  [{bar}] {pct:5.1f}%  {done / MB:7.1f}/{total / MB:.1f} MB  {speed:5.2f} MB/s  ETA {fmt_eta(d.get('eta'))}"
            else:
                pct = None
                line = f"  {done / MB:.1f} MB  {speed:.2f} MB/s"
            if tty:
                sys.stdout.write("\r" + line.ljust(90))
                sys.stdout.flush()
            elif pct is not None and int(pct // 10) > state["step"]:
                state["step"] = int(pct // 10)
                print(line)
        elif st == "finished":
            state["file"] = d.get("filename")
            if tty:
                sys.stdout.write("\r" + " " * 90 + "\r")
                sys.stdout.flush()
            print("  Download finished, finalizing ...")

    return hook


# ---------------------------------------------------------------- download ---
def fmt_for(height):
    # height=0 means best available quality
    return f"best[height<={height}]/best" if height else "best"


def base_opts(state, silent=False):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [make_hook(state)],
        "concurrent_fragment_downloads": 4,
        "retries": 10,
        "fragment_retries": 10,
        "windowsfilenames": True,
    }
    if silent:
        opts["logger"] = SilentLogger()
    return opts


def video_files(vid):
    if not DOWNLOAD_DIR.exists():
        return []
    return [p for p in DOWNLOAD_DIR.iterdir() if f"[{vid}]" in p.name and p.suffix.lower() in VIDEO_EXTS]


def download_with_ytdlp(url, height, state):
    opts = base_opts(state, silent=True)
    opts.update(
        {
            "format": fmt_for(height),
            "outtmpl": str(DOWNLOAD_DIR / "%(title).80s [%(id)s].%(ext)s"),
            "noplaylist": True,
        }
    )
    with YoutubeDL(opts) as ydl:
        ydl.download([url])


QUALITY_RE = re.compile(r"-(\d{3,4})p(?=[./])")


def probe(url):
    """True if the (signed) URL is accepted by the server. Reads only 1 byte."""
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "https://www.aparat.com/", "Range": "bytes=0-0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status in (200, 206)
    except Exception:
        return False


def pick_stream(media, height):
    """Prefer the direct mp4 (faster, resumable); try to switch it to the requested quality."""
    mp4 = [u for u in media if ".mp4" in u.lower() and "aparat-video" in u.lower()]
    mp4 = mp4 or [u for u in media if ".mp4" in u.lower()]
    m3u8 = [u for u in media if ".m3u8" in u.lower()]
    if mp4:
        base = mp4[0]
        m = QUALITY_RE.search(base)
        if not m:
            return base
        have = int(m.group(1))
        wanted = ([height] + [h for h in DEFAULT_HEIGHTS if h < height]) if height else DEFAULT_HEIGHTS
        for h in wanted:
            if h == have:
                print(f"  Quality: {have}p")
                return base
            cand = QUALITY_RE.sub(f"-{h}p", base, count=1)
            if probe(cand):
                print(f"  Quality: {h}p")
                return cand
        print(f"  Could not switch quality; using {have}p (what the player loaded)")
        return base
    if m3u8:
        return next((u for u in m3u8 if "master" in u.lower()), m3u8[0])
    return None


def download_with_browser(url, height, state):
    """Fallback when the yt-dlp Aparat extractor is broken: grab the stream URL via the browser."""
    print("  Using browser fallback (waiting for the real stream, ads are skipped) ...")
    title, media = browser_media(url)
    stream = pick_stream(media, height)
    if not stream:
        raise RuntimeError("no stream URL was captured from the page (only ads or nothing loaded)")
    vid = (VIDEO_RE.search(url) or [None, "video"])[1]
    name = re.sub(r'[\\/:*?"<>|%]+', " ", title).strip()[:80] or "aparat"
    opts = base_opts(state)
    opts.update(
        {
            "format": fmt_for(height) if "master" in stream.lower() else "best",
            "outtmpl": str(DOWNLOAD_DIR / f"{_ctx['prefix']}{name} [{vid}].%(ext)s"),
            "http_headers": {"Referer": "https://www.aparat.com/", "User-Agent": UA},
        }
    )
    with YoutubeDL(opts) as ydl:
        ydl.download([stream])


API_URL = "https://www.aparat.com/api/v0/videos/{uid}?pr=1&mf=1&referer=direct"
SITE_SUFFIX_RE = re.compile(r"\s*[|\-\u2013]\s*(\u0622\u067e\u0627\u0631\u0627\u062a|aparat)\s*$", re.I)


def api_via_browser(url):
    """Same API request, made by the browser from an aparat.com page."""
    browser = get_browser()
    if not browser:
        raise RuntimeError("no browser available")
    page = _B.get("api_page")
    if page is None or page.is_closed():
        page = browser.new_page(user_agent=UA)
        try:
            page.goto("https://www.aparat.com/robots.txt", wait_until="domcontentloaded", timeout=45000)
        except Exception:
            page.goto("https://www.aparat.com/", wait_until="domcontentloaded", timeout=60000)
        _B["api_page"] = page
    return page.evaluate(
        "async (u) => { const r = await fetch(u, {headers: {Accept: 'application/json'}});"
        " if (!r.ok) throw new Error('HTTP ' + r.status); return await r.json(); }",
        url,
    )


def fetch_json(url, referer="https://www.aparat.com/"):
    """GET a JSON endpoint of aparat.com: plain HTTP first, then through the browser."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", "Referer": referer})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return api_via_browser(url)


def fetch_api(uid):
    """JSON `data` of the video API (title, every quality as direct mp4, HLS manifest)."""
    data = fetch_json(API_URL.format(uid=uid), referer=f"https://www.aparat.com/v/{uid}").get("data")
    if not data:
        raise RuntimeError("video API returned no data")
    return data


PLAYLIST_API = "https://www.aparat.com/api/fa/v1/video/playlist/one/playlist_id/{pid}"


def _find_uid_lists(obj):
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj) and any("uid" in x for x in obj):
            yield obj
        for x in obj:
            yield from _find_uid_lists(x)
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _find_uid_lists(v)


def _find_key(obj, key):
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r:
                return r
    return None


def api_playlist(pid):
    """Exact playlist from the API. Returns (title, [video ids in playlist order], reported_count, channel_username)."""
    ref = f"https://www.aparat.com/playlist/{pid}"
    data = fetch_json(PLAYLIST_API.format(pid=pid), referer=ref).get("data") or {}
    if not data:
        raise RuntimeError("playlist API returned no data")
    ids = []

    def add(items):
        before = len(ids)
        for it in items:
            uid = it.get("uid")
            if uid and uid not in ids:
                ids.append(uid)
        return len(ids) - before

    add((data.get("video") or {}).get("data") or [])
    try:
        reported = int(data.get("cnt"))
    except (TypeError, ValueError):
        reported = None
    nxt = (data.get("list_videos_playlist") or {}).get("link_next")
    pages = 0
    while nxt and (reported is None or len(ids) < reported) and len(ids) < MAX_VIDEOS and pages < 50:
        pages += 1
        resp = fetch_json("https://www.aparat.com" + nxt if nxt.startswith("/") else nxt, referer=ref)
        if add(next(iter(_find_uid_lists(resp)), [])) == 0:
            break
        nxt = _find_key(resp, "link_next")
    title = SITE_SUFFIX_RE.sub("", (data.get("title") or "").strip()).strip()
    return title, ids[:MAX_VIDEOS], reported, (data.get("username") or "")


def api_heights(data):
    out = set()
    for it in data.get("file_link_all") or []:
        m = re.match(r"(\d+)", str(it.get("profile", "")))
        if m and it.get("urls"):
            out.add(int(m.group(1)))
    return sorted(out, reverse=True)


def choose_files(data, height):
    items = []
    for it in data.get("file_link_all") or []:
        m = re.match(r"(\d+)", str(it.get("profile", "")))
        urls = [u for u in (it.get("urls") or []) if u]
        if m and urls:
            items.append((int(m.group(1)), urls))
    if not items:
        return [], None
    items.sort()
    if height:
        fits = [x for x in items if x[0] <= height]
        h, urls = fits[-1] if fits else items[0]
    else:
        h, urls = items[-1]
    return urls, h


def download_with_api(url, height, state):
    vid = (VIDEO_RE.search(url) or [None, "video"])[1]
    data = fetch_api(vid)
    title = SITE_SUFFIX_RE.sub("", (data.get("title") or "").strip()).strip()
    name = re.sub(r'[\\/:*?"<>|%\r\n\t]+', " ", title).strip(" .")[:80] or "aparat"
    urls, h = choose_files(data, height)
    if not urls and not data.get("hls_link"):
        raise RuntimeError("the API returned no downloadable files")
    headers = {"Referer": "https://www.aparat.com/", "User-Agent": UA}
    last = None
    for u in urls:  # mirrors
        try:
            opts = base_opts(state)
            opts.update({"format": "best", "outtmpl": str(DOWNLOAD_DIR / f"{_ctx['prefix']}{name} [{vid}].%(ext)s"), "http_headers": headers})
            print(f"  Quality: {h}p (direct mp4)")
            with YoutubeDL(opts) as ydl:
                ydl.download([u])
            return
        except Exception as exc:
            last = exc
    if data.get("hls_link"):
        print("  mp4 refused, trying the HLS manifest ...")
        opts = base_opts(state)
        opts.update({"format": fmt_for(height), "outtmpl": str(DOWNLOAD_DIR / f"{_ctx['prefix']}{name} [{vid}].%(ext)s"), "http_headers": headers})
        with YoutubeDL(opts) as ydl:
            ydl.download([data["hls_link"]])
        return
    raise last or RuntimeError("download failed")


def download(url, height):
    vid = (VIDEO_RE.search(url) or [None, "video"])[1]
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    # skip videos that are already downloaded; remove tiny files left by failed/ad downloads
    for p in video_files(vid):
        if p.stat().st_size >= MIN_SIZE_MB * MB:
            print(f"  Already downloaded ({p.stat().st_size / MB:.1f} MB), skipping.")
            return
        print(f"  Removing small leftover file ({p.stat().st_size / MB:.1f} MB, probably an ad).")
        p.unlink()

    state = {}
    try:
        download_with_api(url, height, state)  # fast path: official video API, no ads, exact qualities
    except Exception as exc:
        print(f"  API method failed: {str(exc)[:110]}")
        print("  Falling back to the browser capture method ...")
        state = {}
        download_with_browser(url, height, state)

    # sanity check on the result
    f = state.get("file")
    if f and Path(f).exists():
        size = Path(f).stat().st_size
        if size < MIN_SIZE_MB * MB:
            Path(f).unlink()
            raise RuntimeError(f"downloaded file is only {size / MB:.1f} MB (probably an ad); removed it")
        print(f"  Saved: {size / MB:.1f} MB")


# ---------------------------------------------------------------- ui ---------
def choose_quality(heights):
    print("\nChoose quality:")
    for i, h in enumerate(heights, 1):
        print(f"  {i}) {h}p")
    best = len(heights) + 1
    print(f"  {best}) Best available")
    while True:
        c = input("Number: ").strip()
        if c.isdigit() and 1 <= int(c) <= best:
            c = int(c)
            return 0 if c == best else heights[c - 1]
        print("Invalid number.")


def run(target):
    global DOWNLOAD_DIR
    DOWNLOAD_DIR = ROOT_DIR
    _ctx["prefix"] = ""
    numbered = False
    path = Path(target.strip('"'))
    url = target
    if path.is_file():
        # input is a text file containing video links
        links = links_from_file(path)
        if not links:
            print("No video links found in the file.")
            return
        print(f"\nRead {len(links)} videos from the file.")
        heights = DEFAULT_HEIGHTS
    elif VIDEO_RE.search(url):
        # single video: offer the qualities that actually exist
        links = [url]
        heights = []
        try:
            data = fetch_api(VIDEO_RE.search(url).group(1))
            heights = api_heights(data)
            owner = data.get("username") or _find_key(data, "username") or ""
            if re.fullmatch(r"[\w.\-]+", owner):
                print(f"Channel: https://www.aparat.com/{owner}")
        except Exception as exc:
            print(f"(could not read the quality list: {str(exc)[:120]})")
        heights = heights or DEFAULT_HEIGHTS
    else:
        # channel / playlist
        print("\nCollecting video links ...")
        links = []
        pm = re.search(r"/playlist/(\d+)", url)
        if pm:  # exact list from the API (the page itself also shows sidebar/recommended videos)
            try:
                title, ids, reported, owner = api_playlist(pm.group(1))
                links = [f"https://www.aparat.com/v/{i}" for i in ids]
                folder = re.sub(r'[\\/:*?"<>|%\r\n\t]+', " ", title).strip(" .")[:80] or f"playlist-{pm.group(1)}"
                DOWNLOAD_DIR = ROOT_DIR / folder
                numbered = True
                if re.fullmatch(r"[\w.\-]+", owner or ""):
                    print(f"Channel: https://www.aparat.com/{owner}")
                print(f"Playlist API: {len(ids)} videos" + (f" (Aparat reports {reported})" if reported not in (None, len(ids)) else ""))
            except Exception as exc:
                print(f"(playlist API failed: {str(exc)[:100]}; reading the page instead)")
        if not links:
            links = collect_links(url)
        if not links:
            print("No videos found.")
            print("Save the links to links.txt (via browser console) and enter that file name instead.")
            return
        print(f"Found {len(links)} videos.")
        Path("links.txt").write_text("\n".join(links), encoding="utf-8")
        print("Links saved to links.txt. If it contains extra links (e.g. sidebar suggestions),")
        print("answer 'n', edit links.txt, then run again with links.txt as input.")
        if input("Continue and download? (y/n): ").strip().lower() != "y":
            return
        heights = DEFAULT_HEIGHTS

    height = choose_quality(heights)

    ok, failed = 0, []
    width = max(2, len(str(len(links))))
    for i, link in enumerate(links, 1):
        print(f"\n[{i}/{len(links)}] {link}")
        _ctx["prefix"] = f"{i:0{width}d} - " if numbered else ""
        try:
            download(link, height)
            ok += 1
        except Exception as exc:
            print(f"  ERROR: {exc}")
            failed.append(link)
    print(f"\nDone: {ok} of {len(links)} videos. Folder: {DOWNLOAD_DIR.resolve()}")
    if failed:
        Path("failed.txt").write_text("\n".join(failed), encoding="utf-8")
        print(f"{len(failed)} failed. Their links were saved to failed.txt - retry with:  python aparat_cli.py failed.txt")


def main():
    args = sys.argv[1:]
    while True:
        text = args.pop(0) if args else input("\nAparat link or links file, e.g. links.txt (q to quit): ").strip()
        if text.lower() in ("q", "quit", "exit"):
            break
        if Path(text.strip('"')).is_file():
            target = text
        else:
            m = URL_RE.search(text)
            if not m:
                print("Not a valid Aparat link or file.")
                continue
            target = m.group(0)
        try:
            run(target)
        except Exception as exc:
            print(f"ERROR: {exc}")


if __name__ == "__main__":
    main()
