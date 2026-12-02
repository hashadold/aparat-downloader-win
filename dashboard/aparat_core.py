"""Core logic: read Aparat pages through a headless browser and download videos.

All Playwright calls run in ONE dedicated thread (the sync API is not thread-safe),
downloads themselves run in parallel in the caller's threads.
"""
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from yt_dlp import YoutubeDL

try:
    from yt_dlp.utils import DownloadCancelled
except ImportError:  # very old yt-dlp
    class DownloadCancelled(Exception):
        pass

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
MB = 1024 * 1024
DEFAULT_HEIGHTS = [1080, 720, 480, 360, 240]
VIDEO_EXTS = (".mp4", ".mkv", ".webm")
VIDEO_RE = re.compile(r"aparat\.com/v/([\w-]+)")
MEDIA_RE = re.compile(r"\.(m3u8|mp4)(\?|$)", re.I)
QUALITY_RE = re.compile(r"-(\d{3,4})p(?=[./])")
# " | Aparat" / "- Aparat" suffix of page titles (Persian name written with unicode escapes)
SITE_SUFFIX_RE = re.compile(r"\s*[|\-\u2013]\s*(\u0622\u067e\u0627\u0631\u0627\u062a|aparat)\s*$", re.I)


class Cancelled(Exception):
    pass


# folder that contains ffmpeg.exe (set by the packaged Windows app); needed only for the HLS fallback
FFMPEG_LOCATION = None


# ------------------------------------------------------------------ helpers --
def clean_title(t):
    return SITE_SUFFIX_RE.sub("", (t or "").strip()).strip()


def safe_name(name, limit=80):
    name = re.sub(r'[\\/:*?"<>|%\r\n\t]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:limit].strip(" .")


def kind_of(url):
    if VIDEO_RE.search(url):
        return "video"
    if "/playlist/" in url:
        return "playlist"
    return "channel"


# ------------------------------------------------------------ browser thread --
_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="browser")
_B = {"pw": None, "browser": None}


def run_in_browser(fn, *args, **kw):
    return _exec.submit(fn, *args, **kw).result()


def _get_browser():
    if _B["browser"]:
        return _B["browser"]
    from playwright.sync_api import sync_playwright  # imported lazily

    _B["pw"] = sync_playwright().start()
    last = None
    for channel in ("msedge", "chrome", None):  # installed browsers first, no download needed
        try:
            if channel:
                _B["browser"] = _B["pw"].chromium.launch(channel=channel, headless=True)
            else:
                _B["browser"] = _B["pw"].chromium.launch(headless=True)
            return _B["browser"]
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise RuntimeError(f"No usable browser found. Install Microsoft Edge or Google Chrome. ({last})")


def _scroll_collect(page):
    sel = 'a[href*="/v/"]'
    if page.query_selector('a.thumb.playlist-page[href*="/v/"]'):  # real playlist items only (no sidebar/recommended)
        sel = 'a.thumb.playlist-page[href*="/v/"]'
    last, stable = -1, 0
    for _ in range(100):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(1500)
        n = page.eval_on_selector_all(sel, "els => els.length")
        stable = stable + 1 if n == last else 0
        if stable >= 4:  # link count stopped growing -> reached the end
            break
        last = n
    return page.evaluate(
        """(sel) => Array.from(document.querySelectorAll(sel)).map(a => {
            const img = a.querySelector('img');
            const tt = a.querySelector('.title-text');
            const t = (tt && tt.textContent || '').trim() || (a.getAttribute('title') || '').trim()
                      || (img && img.alt || '').trim() || (a.innerText || '').trim().split('\\n')[0];
            return {href: a.href, title: t};
        })""",
        sel,
    )


def _inspect(url):
    browser = _get_browser()
    page = browser.new_page(user_agent=UA)
    try:
        if kind_of(url) == "video":
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1500)
            items = []
        else:
            # NOTE: "networkidle" never happens on Aparat (ads/analytics keep requesting), so wait for the links instead
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector('a[href*="/v/"]', timeout=30000)
            except Exception:  # noqa: BLE001  (empty or slow page: collect whatever is there)
                pass
            items = _scroll_collect(page)
        title = clean_title(page.title())
    finally:
        page.close()
    return title, items


def inspect(url, max_videos=500):
    """Return {kind, title, source_url, videos:[{index,id,url,title}]} for a video/playlist/channel URL."""
    kind = kind_of(url)
    if kind == "video":  # fast path: no browser needed
        uid = VIDEO_RE.search(url).group(1)
        try:
            d = fetch_video_api(uid)
            title = clean_title(d.get("title") or "")
            ch = channel_info(d.get("channel_name") or _find_key(d, "channel_name"), d.get("username") or _find_key(d, "username"))
            return {"kind": "video", "title": title, "source_url": url, "qualities": list_qualities(d), "channel": ch,
                    "videos": [{"index": 1, "id": uid, "url": f"https://www.aparat.com/v/{uid}", "title": title}]}
        except Exception:  # noqa: BLE001
            pass  # fall back to reading the page
    pm = PLAYLIST_RE.search(url) if kind == "playlist" else None
    if pm:  # exact list from the API (the page also shows sidebar/recommended videos, the API does not)
        try:
            pl = fetch_playlist(pm.group(1), max_videos)
            if pl["videos"]:
                return {"kind": "playlist", "title": pl["title"], "channel": pl["channel"], "reported_count": pl["reported"],
                        "source_url": url,
                        "videos": [{"index": i, "id": v["id"], "url": f"https://www.aparat.com/v/{v['id']}", "title": v["title"],
                                    "duration": v["duration"]} for i, v in enumerate(pl["videos"], 1)]}
        except Exception:  # noqa: BLE001
            pass  # fall back to reading the page
    title, items = run_in_browser(_inspect, url)
    videos = {}
    if kind == "video":
        m = VIDEO_RE.search(url)
        videos[m.group(1)] = title
    else:
        for it in items:
            m = VIDEO_RE.search(it.get("href", ""))
            if not m:
                continue
            vid, t = m.group(1), (it.get("title") or "").strip()
            if len(t) > len(videos.get(vid, "")):
                videos[vid] = t
            else:
                videos.setdefault(vid, t)
    out = []
    for i, (vid, t) in enumerate(list(videos.items())[:max_videos], 1):
        out.append({"index": i, "id": vid, "url": f"https://www.aparat.com/v/{vid}", "title": clean_title(t)})
    return {"kind": kind, "title": title, "source_url": url, "videos": out}


def _is_ad(u):
    low = u.lower()
    return "aparat-ads" in low or "/ads/" in low or "//ads." in low


def _capture(url, wait_seconds=60):
    """Open a video page, start playback and capture the REAL stream URLs (ads are ignored)."""
    browser = _get_browser()
    found = []

    def on_response(r):
        if MEDIA_RE.search(r.url) and not _is_ad(r.url) and r.url not in found:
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
            if i == 0:
                try:
                    page.mouse.click(400, 300)
                except Exception:  # noqa: BLE001
                    pass
            page.wait_for_timeout(1000)
        page.wait_for_timeout(2000)  # let other quality variants show up
        title = page.title()
    finally:
        page.close()
    return clean_title(title), found


# ------------------------------------------------------------------ video API --
# Found with probe.py: the player itself calls this JSON endpoint. It returns the title, every quality as a
# direct signed mp4 URL (file_link_all) and an HLS master manifest (hls_link). No ads, no waiting.
API_URL = "https://www.aparat.com/api/v0/videos/{uid}?pr=1&mf=1&referer=direct"


def _api_via_browser(url):
    """Same request, but made by the browser from an aparat.com page (works even if plain HTTP is refused)."""
    browser = _get_browser()
    page = _B.get("api_page")
    if page is None or page.is_closed():
        page = browser.new_page(user_agent=UA)
        try:
            page.goto("https://www.aparat.com/robots.txt", wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            page.goto("https://www.aparat.com/", wait_until="domcontentloaded", timeout=60000)
        _B["api_page"] = page
    return page.evaluate(
        "async (u) => { const r = await fetch(u, {headers: {Accept: 'application/json'}});"
        " if (!r.ok) throw new Error('HTTP ' + r.status); return await r.json(); }",
        url,
    )


def fetch_video_api(uid):
    """Return the `data` object of the video API. Plain HTTP first, then through the browser."""
    data = _get_json(API_URL.format(uid=uid), referer=f"https://www.aparat.com/v/{uid}").get("data")
    if not data:
        raise RuntimeError("Video API returned no data")
    return data


def _get_json(url, referer="https://www.aparat.com/"):
    """GET a JSON endpoint of aparat.com: plain HTTP first, then through the browser."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", "Referer": referer})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return run_in_browser(_api_via_browser, url)


# Found with probe.py: the playlist page itself calls this endpoint. It returns the playlist title, the number of
# videos (cnt), the first page of videos (video.data) and a link to the next page (list_videos_playlist.link_next).
PLAYLIST_API = "https://www.aparat.com/api/fa/v1/video/playlist/one/playlist_id/{pid}"
PLAYLIST_RE = re.compile(r"/playlist/(\d+)")


def _find_uid_lists(obj):
    """Yield every list of dicts that have a "uid" (video objects), wherever they are in the JSON."""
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


def channel_info(name, username):
    """Channel display name + its Aparat address (https://www.aparat.com/<username>)."""
    username = (username or "").strip()
    ok = bool(re.fullmatch(r"[\w.\-]+", username))
    return {"name": (name or "").strip(), "username": username if ok else "",
            "url": f"https://www.aparat.com/{username}" if ok else ""}


def fetch_playlist(pid, max_videos=500):
    """Exact playlist contents from the API. Returns {title, channel, reported, videos:[{id,title,duration}]}."""
    first = _get_json(PLAYLIST_API.format(pid=pid), referer=f"https://www.aparat.com/playlist/{pid}")
    data = first.get("data") or {}
    if not data:
        raise RuntimeError("Playlist API returned no data")
    videos = {}

    def add(items):
        added = 0
        for it in items:
            uid = it.get("uid")
            if uid and uid not in videos:
                dur = str(it.get("duration") or "")
                videos[uid] = {"id": uid, "title": clean_title(it.get("title") or ""), "duration": int(dur) if dur.isdigit() else None}
                added += 1
        return added

    add((data.get("video") or {}).get("data") or [])
    try:
        reported = int(data.get("cnt"))
    except (TypeError, ValueError):
        reported = None
    nxt = (data.get("list_videos_playlist") or {}).get("link_next")
    pages = 0
    while nxt and (reported is None or len(videos) < reported) and len(videos) < max_videos and pages < 50:
        pages += 1
        resp = _get_json("https://www.aparat.com" + nxt if nxt.startswith("/") else nxt, referer=f"https://www.aparat.com/playlist/{pid}")
        items = next(iter(_find_uid_lists(resp)), [])
        if add(items) == 0:
            break
        nxt = _find_key(resp, "link_next")
    return {"title": clean_title(data.get("title") or ""),
            "channel": channel_info(data.get("channel_name"), data.get("username")),
            "reported": reported, "videos": list(videos.values())[:max_videos]}


def list_qualities(data):
    """[{height, size}] for every quality the API offers, highest first."""
    out = []
    for it in data.get("file_link_all") or []:
        m = re.match(r"(\d+)", str(it.get("profile", "")))
        if m and it.get("urls"):
            out.append({"height": int(m.group(1)), "size": str(it.get("size") or "")})
    return sorted(out, key=lambda q: -q["height"])


def choose_files(data, quality):
    """Pick the mp4 URLs (mirrors) for the requested quality. Returns (urls, height) or ([], None)."""
    items = []
    for it in data.get("file_link_all") or []:
        m = re.match(r"(\d+)", str(it.get("profile", "")))
        urls = [u for u in (it.get("urls") or []) if u]
        if m and urls:
            items.append((int(m.group(1)), urls))
    if not items:
        return [], None
    items.sort()
    if quality:
        fits = [x for x in items if x[0] <= quality]
        h, urls = fits[-1] if fits else items[0]  # nothing small enough: take the lowest available
    else:
        h, urls = items[-1]
    return urls, h


# ------------------------------------------------------------------ download --
class _Silent:
    def debug(self, m):
        pass

    def warning(self, m):
        pass

    def error(self, m):
        pass


def _probe(url):
    """True if the signed URL is accepted by the server (reads only 1 byte)."""
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "https://www.aparat.com/", "Range": "bytes=0-0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status in (200, 206)
    except Exception:  # noqa: BLE001
        return False


def pick_stream(media, height):
    """Prefer the direct mp4 (faster, resumable); try to switch it to the requested quality.

    Returns (stream_url, actual_height_or_None).
    """
    mp4 = [u for u in media if ".mp4" in u.lower() and "aparat-video" in u.lower()]
    mp4 = mp4 or [u for u in media if ".mp4" in u.lower()]
    m3u8 = [u for u in media if ".m3u8" in u.lower()]
    if mp4:
        base = mp4[0]
        m = QUALITY_RE.search(base)
        if not m:
            return base, None
        have = int(m.group(1))
        wanted = ([height] + [h for h in DEFAULT_HEIGHTS if h < height]) if height else DEFAULT_HEIGHTS
        for h in wanted:
            if h == have:
                return base, have
            cand = QUALITY_RE.sub(f"-{h}p", base, count=1)
            if _probe(cand):
                return cand, h
        return base, have
    if m3u8:
        return next((u for u in m3u8 if "master" in u.lower()), m3u8[0]), None
    return None, None


def _fmt_for(height):
    return f"best[height<={height}]/best" if height else "best"


def existing_files(folder, vid):
    if not folder.exists():
        return []
    return [p for p in folder.iterdir() if f"[{vid}]" in p.name and p.suffix.lower() in VIDEO_EXTS]


def download_video(video, folder, quality, min_size_mb, on_progress, should_cancel, rate_limit=0):
    """Download one video into `folder`. Returns {"file": Path, "size": bytes, "skipped": bool, "quality": int|None}.

    video: {"id","url","title","prefix"}; quality 0 = best; on_progress(dict) is called often.
    rate_limit: max bytes/second for this download (0 = unlimited).
    """
    folder.mkdir(parents=True, exist_ok=True)
    vid, url = video["id"], video["url"]
    prefix = video.get("prefix") or ""
    min_bytes = int(min_size_mb * MB)

    # skip finished videos, remove tiny leftovers (failed downloads / ads)
    for p in existing_files(folder, vid):
        if p.stat().st_size >= min_bytes:
            return {"file": p, "size": p.stat().st_size, "skipped": True, "quality": None}
        p.unlink()

    state = {"file": None}

    def hook(d):
        if should_cancel():
            raise DownloadCancelled()
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            on_progress(
                {
                    "phase": "downloading",
                    "done": done,
                    "total": total,
                    "pct": round(done * 100.0 / total, 1) if total else 0,
                    "speed": d.get("speed") or 0,
                    "eta": d.get("eta"),
                }
            )
        elif st == "finished":
            state["file"] = d.get("filename")
            on_progress({"phase": "finalizing", "pct": 100})

    def opts(outtmpl, fmt, silent=False, headers=None):
        o = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "progress_hooks": [hook],
            "concurrent_fragment_downloads": 4,
            "retries": 10,
            "fragment_retries": 10,
            "windowsfilenames": True,
            "noplaylist": True,
            "format": fmt,
            "outtmpl": outtmpl,
        }
        if rate_limit:
            o["ratelimit"] = rate_limit
        if FFMPEG_LOCATION:
            o["ffmpeg_location"] = FFMPEG_LOCATION
        if silent:
            o["logger"] = _Silent()
        if headers:
            o["http_headers"] = headers
        return o

    errors = []
    headers = {"Referer": "https://www.aparat.com/", "User-Agent": UA}

    def run_dl(stream, name, fmt):
        state["file"] = None
        with YoutubeDL(opts(str(folder / f"{prefix}{name} [{vid}].%(ext)s"), fmt, headers=headers)) as y:
            y.download([stream])

    def attempt(fn):
        """True on success, False on an ordinary failure (recorded); cancellation always propagates."""
        try:
            fn()
            return True
        except (DownloadCancelled, Cancelled):
            raise Cancelled()
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc)[:140])
            return False

    ok = False
    on_progress({"phase": "capturing", "pct": 0, "speed": 0, "eta": None})

    # 1) official video API: exact qualities, direct mp4, no ads
    data = None
    try:
        data = fetch_video_api(vid)
    except Exception as exc:  # noqa: BLE001
        errors.append("API: " + str(exc)[:140])
    if should_cancel():
        raise Cancelled()
    if data:
        title = clean_title(data.get("title") or "")
        name = safe_name(title) or safe_name(video.get("title") or "") or "aparat"
        files, actual = choose_files(data, quality)
        update = {"phase": "downloading", "pct": 0}
        if title:
            update["title"] = title
        if actual:
            update["quality"] = actual
        on_progress(update)
        for u in files:  # mirrors
            if attempt(lambda u=u: run_dl(u, name, "best")):
                ok = True
                break
        # 2) HLS master manifest from the same API
        if not ok and data.get("hls_link"):
            ok = attempt(lambda: run_dl(data["hls_link"], name, _fmt_for(quality)))

    # 3) last resort: capture the stream URL through the browser player
    if not ok:
        if should_cancel():
            raise Cancelled()
        on_progress({"phase": "capturing", "pct": 0, "speed": 0, "eta": None})
        title, media = run_in_browser(_capture, url)
        if should_cancel():
            raise Cancelled()
        stream, actual = pick_stream(media, quality)
        if not stream:
            raise RuntimeError("No stream found. " + " | ".join(errors))
        name = safe_name(video.get("title") if video.get("title") not in (None, "", vid) else title) or "aparat"
        on_progress({"phase": "downloading", "pct": 0, "quality": actual})
        fmt = _fmt_for(quality) if "master" in stream.lower() else "best"
        try:
            run_dl(stream, name, fmt)
        except DownloadCancelled:
            raise Cancelled()

    f = Path(state["file"]) if state.get("file") else None
    if not f or not f.exists():
        found = existing_files(folder, vid)
        f = found[0] if found else None
    if not f:
        raise RuntimeError("Download finished but the file was not found")
    size = f.stat().st_size
    if size < min_bytes:
        f.unlink()
        raise RuntimeError(f"File is only {size / MB:.1f} MB (probably an ad); removed it")
    return {"file": f, "size": size, "skipped": False, "quality": actual}
