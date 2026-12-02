"""Diagnostic probe: records how an Aparat page works so the downloader can be built on facts.

Usage:  python probe.py <aparat video / playlist / channel url> [seconds]
Output: probe_report.json (+ a short summary in the terminal)

Safety: uses a FRESH browser profile (no cookies, not logged in). Signed tokens, JWTs and
query values that look like secrets are replaced with <redacted> before anything is saved.
"""
import json
import os
import re
import sys
import time
from collections import Counter
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from playwright.sync_api import sync_playwright

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
SENSITIVE = re.compile(r"(sign|token|auth|key|sid|session|secret|hash)", re.I)
JWT = re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}")
MAX_BODIES, BODY_CHARS = 40, 4000
NAV_TIMEOUT = int(os.environ.get("PROBE_NAV_TIMEOUT", "45000"))  # ms


def redact_url(u):
    p = urlsplit(u)
    q = [(k, "<redacted>" if SENSITIVE.search(k) else v) for k, v in parse_qsl(p.query, keep_blank_values=True)]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q, safe="<>"), ""))


def redact_text(t):
    return JWT.sub("<jwt>", t or "")


def launch(pw):
    last = None
    for channel in ("msedge", "chrome", None):
        try:
            return pw.chromium.launch(channel=channel, headless=True) if channel else pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise SystemExit(f"No usable browser found (install Edge or Chrome): {last}")


PAGE_FACTS_JS = """() => {
  const meta = {};
  document.querySelectorAll('meta[property^="og:"], meta[name="title"], meta[name="description"]').forEach(m => {
    meta[m.getAttribute('property') || m.getAttribute('name')] = (m.content || '').slice(0, 200);
  });
  const jsonScripts = Array.from(document.querySelectorAll('script[type="application/json"], script#__NEXT_DATA__, script[type="application/ld+json"]'))
    .map(s => ({id: s.id || null, type: s.type, length: s.textContent.length, head: s.textContent.slice(0, 1500)}));
  const globals = Object.keys(window).filter(k => /^__|state|config|aparat|player|store/i.test(k)).slice(0, 40);
  const v = document.querySelector('video');
  const video = v ? {currentSrc: v.currentSrc, width: v.videoWidth, height: v.videoHeight, duration: v.duration, paused: v.paused} : null;
  const anchors = Array.from(document.querySelectorAll('a[href*="/v/"]'));
  return {
    title: document.title, meta, jsonScripts, globals, video,
    iframes: Array.from(document.querySelectorAll('iframe')).map(f => f.src).slice(0, 10),
    videoAnchors: anchors.length,
    anchorSamples: anchors.slice(0, 3).map(a => a.outerHTML.slice(0, 600)),
  };
}"""


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python probe.py <aparat url> [seconds]")
    url = sys.argv[1]
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    is_video = "/v/" in url
    t0 = time.time()

    def log(msg):
        print(f"[{time.time() - t0:5.1f}s] {msg}", flush=True)

    requests, responses, failed = [], [], []
    st = {"error": None, "doc_status": None, "final_url": None, "body_text_head": "", "facts": {}, "scroll_counts": []}
    calls, media = [], []

    try:
        with sync_playwright() as pw:
            log("starting browser ...")
            browser = launch(pw)
            ctx = browser.new_context(user_agent=UA)  # fresh profile, not logged in
            page = ctx.new_page()
            page.on("request", lambda r: requests.append((r.method, r.url, r.resource_type)))
            page.on("response", lambda r: responses.append(r))
            page.on("requestfailed", lambda r: failed.append(redact_url(r.url)))

            log(f"opening page (up to {NAV_TIMEOUT // 1000}s) ...")
            try:
                resp = page.goto(url, wait_until="commit", timeout=NAV_TIMEOUT)
                st["doc_status"] = resp.status if resp else None
                log(f"server answered: HTTP {st['doc_status']}")
            except Exception as exc:  # noqa: BLE001
                st["error"] = "goto: " + str(exc)[:200]
                log("page did not answer in time - continuing with whatever loaded")
            try:
                page.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:  # noqa: BLE001
                log("page structure not ready after 20s - continuing")
            page.wait_for_timeout(3000)

            if is_video:
                log(f"video page: trying playback for up to {seconds}s ...")
                for i in range(seconds):
                    try:
                        page.evaluate(
                            "() => { const v = document.querySelector('video');"
                            " if (v && v.paused) { v.muted = true; v.play().catch(() => {}); } }"
                        )
                        if i == 0:
                            page.mouse.click(400, 300)
                    except Exception:  # noqa: BLE001
                        pass
                    page.wait_for_timeout(1000)
                    if i and i % 10 == 0:
                        log(f"  ... {i}s")
            else:
                links_ok = False
                try:
                    page.wait_for_selector('a[href*="/v/"]', timeout=20000)
                    links_ok = True
                    log("video links appeared")
                except Exception:  # noqa: BLE001
                    log("no video links appeared within 20s - skipping scrolling")
                last, stable = -1, 0
                for i in range(8 if links_ok else 0):
                    try:
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(1500)
                        n = page.eval_on_selector_all('a[href*="/v/"]', "els => els.length")
                    except Exception:  # noqa: BLE001
                        break
                    st["scroll_counts"].append(n)
                    stable = stable + 1 if n == last else 0
                    last = n
                    log(f"scroll {i + 1}: {n} video links")
                    if stable >= 2:
                        break

            try:
                st["facts"] = page.evaluate(PAGE_FACTS_JS)
                st["final_url"] = page.url
                st["body_text_head"] = page.evaluate("() => document.body ? document.body.innerText.slice(0, 600) : ''")
            except Exception as exc:  # noqa: BLE001
                st["error"] = (st["error"] or "") + " | facts: " + str(exc)[:120]

            log("reading responses ...")
            bodies = 0
            for r in responses:
                try:
                    u, ct = r.url, (r.headers.get("content-type") or "").lower()
                    row = {"method": r.request.method, "status": r.status, "type": r.request.resource_type,
                           "content_type": ct.split(";")[0], "url": redact_url(u)}
                    is_media = bool(re.search(r"\.(m3u8|mp4)(\?|$)", u, re.I))
                    is_api = "json" in ct or r.request.resource_type in ("xhr", "fetch")
                    if (is_api or u.lower().split("?")[0].endswith(".m3u8")) and bodies < MAX_BODIES:
                        try:
                            row["body_head"] = redact_text(r.text())[:BODY_CHARS]
                            bodies += 1
                        except Exception:  # noqa: BLE001
                            row["body_head"] = None
                    if is_media:
                        media.append(row)
                    elif is_api or "aparat" in urlsplit(u).netloc:
                        calls.append(row)
                except Exception:  # noqa: BLE001
                    continue
            browser.close()
    except KeyboardInterrupt:
        log("interrupted - saving what was captured so far")
    except Exception as exc:  # noqa: BLE001
        st["error"] = (st["error"] or "") + " | " + str(exc)[:300]
        log("error: " + str(exc)[:200])

    # ---- always write the reports, even after a timeout/error ----
    facts = st["facts"] or {"title": "", "anchorSamples": [], "meta": {}, "jsonScripts": [], "video": None, "videoAnchors": 0}
    hosts = Counter(urlsplit(u).netloc for _, u, _ in requests)
    report = {
        "input_url": url, "kind": "video" if is_video else "list", "error": st["error"],
        "document_status": st["doc_status"], "final_url": st["final_url"], "body_text_head": st["body_text_head"],
        "requests_total": len(requests), "failed_requests": failed[:20],
        "page": json.loads(redact_text(json.dumps(facts, ensure_ascii=False))),
        "scroll_link_counts": st["scroll_counts"], "hosts": hosts.most_common(25),
        "media_requests": media, "api_and_site_requests": calls,
    }
    with open("probe_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    api_only = [c for c in calls if urlsplit(c["url"]).netloc.endswith("aparat.com")
                and ("/api/" in c["url"] or "playlist" in c["url"].lower() or "channel" in c["url"].lower())]
    with open("probe_api_only.json", "w", encoding="utf-8") as f:
        json.dump({"input_url": url, "error": st["error"], "document_status": st["doc_status"], "final_url": st["final_url"],
                   "body_text_head": st["body_text_head"], "page_title": facts.get("title"),
                   "anchor_samples": facts.get("anchorSamples"), "scroll_link_counts": st["scroll_counts"],
                   "failed_requests": failed[:20], "api_calls": api_only}, f, ensure_ascii=False, indent=1)

    print("\n=== Summary ===")
    print("document status:", st["doc_status"], "| error:", st["error"])
    print("requests:", len(requests), "| failed:", len(failed), "| media:", len(media), "| api/site calls:", len(calls))
    print("video links on page:", facts.get("videoAnchors"), "| per-scroll counts:", st["scroll_counts"])
    print("aparat API calls found:", len(api_only))
    for c in api_only[:12]:
        print("  ", c["method"], c["status"], c["url"][:130])
    print(f"\nDone in {time.time() - t0:.0f}s. Saved: probe_report.json (full) and probe_api_only.json (small - send me this one)")


if __name__ == "__main__":
    main()
