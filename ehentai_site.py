import hashlib
import random
import re
import threading
import time
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit
import requests
from bs4 import BeautifulSoup

try:
    import lxml  # noqa: F401
    PARSER = "lxml"
except ImportError:
    PARSER = "html.parser"

BASE_HOME = "https://e-hentai.org/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": BASE_HOME,
}

_tls = threading.local()
_html_lock = threading.Lock()
_next_html_at = 0.0
_thumb_lock = threading.Lock()
_next_thumb_at = 0.0
_ban_until = 0.0
class LimitReached(RuntimeError):
    pass


_BAN_EXPIRE_RE = re.compile(r'expires in\s+(?:(\d+)\s*hours?)?\s*(?:and\s*)?(?:(\d+)\s*minutes?)?', re.I)

def _wait_html_slot():
    global _next_html_at
    with _html_lock:
        now = time.monotonic()
        if now < _ban_until:
            mins = int((_ban_until - now) // 60) + 1
            raise LimitReached(f'E-Hentai cooldown active (~{mins} min left) — paused to prevent extending IP ban')
        wait = max(0.0, _next_html_at - now)
        if wait > 0:
            time.sleep(wait)
        # 2.5 - 3.5s polite gap between HTML page requests (/g/, /s/, ?p=)
        _next_html_at = time.monotonic() + random.uniform(2.5, 3.5)

def _record_ban(body_txt='', fallback_seconds=1800):
    global _ban_until
    secs = fallback_seconds
    m = _BAN_EXPIRE_RE.search(body_txt or '')
    if m and (m.group(1) or m.group(2)):
        hrs = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        if hrs or mins:
            secs = hrs * 3600 + mins * 60
    with _html_lock:
        _ban_until = max(_ban_until, time.monotonic() + secs)
    return secs

_GALLERY_RE = re.compile(r"^/g/(\d+)/([0-9a-fA-F]+)/?$")
_READER_RE = re.compile(r"/s/([0-9a-fA-F]+)/(\d+)-(\d+)/?$")
_PAGES_RE = re.compile(r"(\d+)\s*pages?", re.I)
_NL_RE = re.compile(r"nl\(['\"]([^'\"]+)['\"]\)")
_STYLE_URL_RE = re.compile(r"url\(['\"]?(https?://[^'\")]+)['\"]?\)", re.I)

_ALLOWED_MEDIA_SUFFIXES = (
    "e-hentai.org",
    "ehgt.org",
    "hath.network",
    "exhentai.org",
)


def _get_session():
    s = getattr(_tls, "session", None)
    if s is None:
        try:
            from curl_cffi import requests as _cf
            s = _cf.Session(impersonate="chrome")
            _tls.is_cffi = True
        except Exception:
            s = requests.Session()
            _tls.is_cffi = False
        s.headers.update(HEADERS)
        for dom in ("e-hentai.org", ".e-hentai.org"):
            try:
                s.cookies.set("nw", "1", domain=dom)
            except Exception:
                pass
        _tls.session = s
    return s


def site_url(value):
    text = (value or "").strip()
    p = urlsplit(text)
    if (
        p.scheme != "https"
        or p.hostname not in ("e-hentai.org", "www.e-hentai.org")
        or p.username
        or p.password
    ):
        raise ValueError("Enter an HTTPS e-hentai.org URL.")
    return text


def media_url(base, value):
    raw = (value or "").strip()
    if not raw or raw.startswith("data:"):
        return ""
    u = urljoin(base, raw)
    p = urlsplit(u)
    host = (p.hostname or "").lower()
    if (
        p.scheme == "https"
        and not p.username
        and not p.password
        and any(host == d or host.endswith("." + d) for d in _ALLOWED_MEDIA_SUFFIXES)
    ):
        return u
    return ""


def clean_album_url(url):
    p = urlsplit(url)
    m = _GALLERY_RE.match(p.path)
    if m:
        return f"https://e-hentai.org/g/{m.group(1)}/{m.group(2)}/"
    path = p.path if p.path.endswith("/") else p.path + "/"
    return urlunsplit((p.scheme, p.netloc, path, "", ""))


def album_id_from_url(url):
    p = urlsplit(url)
    m = _GALLERY_RE.match(p.path)
    if m:
        return f"eh_{m.group(1)}"
    path = p.path.strip("/")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", path).strip("_")
    if len(slug) > 60:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
        slug = slug[:51] + "_" + digest
    return "eh_" + (slug or hashlib.sha1(url.encode("utf-8")).hexdigest()[:12])


def fetch_page(url, referer=None):
    site_url(url)
    s = _get_session()
    hdrs = dict(HEADERS)
    if referer:
        hdrs["Referer"] = referer
    last_exc = None
    for attempt, delay in enumerate((0, 2.5, 6.0, 12.0)):
        if delay:
            time.sleep(delay)
        try:
            timeout = 45 if getattr(_tls, "is_cffi", False) else (15, 45)
            _wait_html_slot()
            r = s.get(url, headers=hdrs, timeout=timeout)
            if r.status_code in (403, 429, 503) and attempt < 3:
                last_exc = requests.HTTPError(f"{r.status_code} for {url}", response=r)
                continue
            if r.status_code >= 400:
                raise requests.HTTPError(f"{r.status_code} for {url}", response=r)
            site_url(r.url)
            soup = BeautifulSoup(r.content, PARSER)
            body_txt = soup.get_text(" ", strip=True)
            body_low = body_txt.lower()
            # Handle content-warning interstitial if nw cookie was ignored
            warn_link = soup.select_one("a[href*='nw=session'], a[href*='nw=always']")
            if warn_link or "content warning" in body_low:
                href = (warn_link.get("href") or "").strip() if warn_link else ""
                if href:
                    warn_url = urljoin(r.url, href)
                else:
                    sep = "&" if "?" in url else "?"
                    warn_url = url + ("" if "nw=" in url else f"{sep}nw=session")
                r = s.get(warn_url, headers=hdrs, timeout=timeout)
                if r.status_code >= 400:
                    raise requests.HTTPError(f"{r.status_code} for {warn_url}", response=r)
                site_url(r.url)
                soup = BeautifulSoup(r.content, PARSER)
                body_txt = soup.get_text(" ", strip=True)
                body_low = body_txt.lower()
            if "your ip address has been temporarily banned" in body_low:
                _record_ban(body_txt)
                raise LimitReached(f"E-Hentai IP banned (auto-paused): {body_txt[:160]}")
            if "this gallery has been removed" in body_low or "pining for the fjords" in body_low or "gallery has been expunged" in body_low:
                raise RuntimeError("E-Hentai gallery removed or unavailable")
            if "content warning" in body_low and not soup.select_one("#gdt") and not soup.select_one("img#img"):
                raise RuntimeError("E-Hentai content warning could not be bypassed")
            return r.url, soup
        except LimitReached:
            raise
        except Exception as exc:
            last_exc = exc
            if getattr(getattr(exc, "response", None), "status_code", None) in (404, 410):
                raise
            if attempt >= 3:
                raise
    raise last_exc


def fetch_bytes(url, referer=BASE_HOME, timeout=30):
    s = _get_session()
    hdrs = dict(HEADERS, **{"Accept": "image/avif,image/webp,image/*,*/*;q=0.8", "Referer": referer})
    t = timeout if getattr(_tls, "is_cffi", False) else (10, timeout)
    if 'ehgt.org' in (urlsplit(url).hostname or '').lower():
        global _next_thumb_at
        with _thumb_lock:
            w = max(0.0, _next_thumb_at - time.monotonic())
            if w > 0:
                time.sleep(w)
            _next_thumb_at = time.monotonic() + random.uniform(0.35, 0.6)
    r = s.get(url, headers=hdrs, timeout=t)
    if r.status_code >= 400:
        raise requests.HTTPError(f"{r.status_code} for {url}", response=r)
    if not media_url(url, r.url):
        raise ValueError("Unexpected redirect host")
    return r.content


def _text(node):
    return node.get_text(" ", strip=True) if node else ""


def _pick_img_src(img, base):
    if not img:
        return ""
    for attr in ("data-src", "src"):
        val = img.get(attr)
        u = media_url(base, val)
        if u and not u.endswith("/img/blank.gif"):
            return u
    return ""


def _extract_page_count(node):
    if not node:
        return None
    m = _PAGES_RE.search(_text(node))
    return int(m.group(1)) if m else None


def album_listing(base, soup):
    albums = {}

    # Supports Compact (gltc), Extended (glte), Minimal (gltm), and Thumbnail (gld) layouts
    candidates = soup.select("table.itg tr") + soup.select("div.itg div.gl1t")
    for row in candidates:
        link = row.select_one("a[href*='/g/']")
        if not link:
            continue
        raw_url = urljoin(base, (link.get("href") or "").strip())
        try:
            site_url(raw_url)
        except ValueError:
            continue
        if not _GALLERY_RE.match(urlsplit(raw_url).path):
            continue
        url = clean_album_url(raw_url)
        ident = album_id_from_url(url)
        if ident in albums:
            continue

        title_node = row.select_one(".glink") or row.select_one(".gl4t") or row.select_one(".glname a") or link
        title = _text(title_node) or ident

        img = row.select_one(".glthumb img, .gl1e img, .gl3t img, img")
        cover = _pick_img_src(img, base)

        uploader_node = row.select_one(".gl4c a, .gl3e a[href*='/uploader/'], .gl4m a")
        author = _text(uploader_node)
        if not author:
            p = urlsplit(base)
            if p.path.startswith("/uploader/"):
                author = p.path.split("/uploader/", 1)[1].strip("/").split("/")[0]

        tags = ", ".join(_text(t) for t in row.select(".gt")[:6] if _text(t))
        page_count = _extract_page_count(row.select_one(".gl4c, .gl3e, .gl5t, .gldown"))

        entry = {
            "id": ident,
            "url": url,
            "title": title,
            "author": author,
            "cover": cover,
            "tags": tags,
        }
        if isinstance(page_count, int) and page_count > 0:
            entry["page_count"] = page_count
        albums[ident] = entry

    # Forward-only pagination so collector walks all uploader/search pages without looping back
    pages = []
    base_p = urlsplit(base)
    next_link = soup.select_one("a#unext[href], a#dnext[href]")
    if next_link:
        u = urljoin(base, (next_link.get("href") or "").strip())
        p = urlsplit(u)
        if p.scheme == "https" and p.hostname == base_p.hostname:
            pages.append(u)
    else:
        cur_range = 0
        q_cur = parse_qs(base_p.query)
        if "range" in q_cur and q_cur["range"][0].isdigit():
            cur_range = int(q_cur["range"][0])
        for a in soup.select("table.ptt a[href], table.ptb a[href], div.searchnav a[href]"):
            href = (a.get("href") or "").strip()
            if not href:
                continue
            u = urljoin(base, href)
            p = urlsplit(u)
            if p.scheme != "https" or p.hostname != base_p.hostname or p.path.rstrip("/") != base_p.path.rstrip("/"):
                continue
            q = parse_qs(p.query)
            if "next" in q or "seek" in q:
                pages.append(u)
            elif "range" in q and q["range"][0].isdigit() and int(q["range"][0]) > cur_range:
                pages.append(u)

    return list(albums.values()), list(dict.fromkeys(pages))


def _thumb_from_node(a, base):
    img = a.select_one("img")
    thumb = _pick_img_src(img, base)
    if thumb:
        return thumb
    # Oct 2024+ E-Hentai sprite layout uses style="background:transparent url(...)" on a child div
    for el in [a, *a.select("[style*='url(']")]:
        st = el.get("style") or ""
        m = _STYLE_URL_RE.search(st)
        if m:
            u = media_url(base, m.group(1))
            if u and not u.endswith("/img/blank.gif"):
                return u
    return ""


def _gallery_page_links(base, soup):
    items = []
    seen = set()
    g_match = _GALLERY_RE.match(urlsplit(base).path)
    gid = g_match.group(1) if g_match else None

    anchors = soup.select("#gdt a[href*='/s/']")
    if not anchors:
        # Fallback for changed DOM layouts (e.g. ExHentai / updated E-Hentai grid)
        anchors = soup.select("a[href*='/s/']")

    for a in anchors:
        raw = urljoin(base, (a.get("href") or "").strip())
        m = _READER_RE.search(urlsplit(raw).path)
        if not m or raw in seen:
            continue
        if gid and m.group(2) != gid:
            continue
        seen.add(raw)
        page_num = int(m.group(3))
        thumb = _thumb_from_node(a, base)
        items.append((page_num, raw, thumb))
    return items


def album_media(base, soup, album_id):
    """Collect all /s/<hash>/<gid>-<page> reader URLs across all pages of an E-Hentai gallery."""
    collected = {}
    for page_num, reader_url, thumb in _gallery_page_links(base, soup):
        collected[page_num] = (reader_url, thumb)

    # Walk gallery pagination (?p=1, ?p=2, ...)
    base_clean = clean_album_url(base)
    max_p = 0
    for a in soup.select("table.ptt a[href], table.ptb a[href]"):
        q = parse_qs(urlsplit(urljoin(base, (a.get("href") or "").strip())).query)
        p_vals = q.get("p", [])
        if p_vals and p_vals[0].isdigit():
            max_p = max(max_p, int(p_vals[0]))

    for p_idx in range(1, max_p + 1):
        time.sleep(0.4)
        page_url = f"{base_clean}?p={p_idx}"
        p_actual, p_soup = fetch_page(page_url, referer=base_clean)
        found = _gallery_page_links(p_actual, p_soup)
        if not found:
            raise RuntimeError(f"Gallery page {p_idx + 1} came back empty")
        for page_num, reader_url, thumb in found:
            collected[page_num] = (reader_url, thumb)

    items = []
    for page_num in sorted(collected):
        reader_url, thumb = collected[page_num]
        items.append({
            "id": f"{album_id}_{page_num:03d}",
            "album": album_id,
            "kind": "image",
            "page": page_num,
            "source": reader_url,
            "poster": thumb,
            "title": f"Page {page_num:03d}",
            "width": 0,
            "height": 0,
            "resolve": True,
        })
    return items


def resolve_media_url(page_url, referer=None, retry_nl=True):
    """Resolve an E-Hentai reader page (/s/...) to a direct image URL."""
    actual, soup = fetch_page(page_url, referer=referer)
    img = soup.select_one("img#img")
    src = media_url(actual, img.get("src")) if img else ""
    if src.endswith("/509.gif"):
        _record_ban()
        raise LimitReached("E-Hentai image limit reached")
    if src:
        return src
    if retry_nl:
        lf = soup.select_one("a#loadfail[onclick]")
        m = _NL_RE.search(lf.get("onclick") or "") if lf else None
        if m:
            sep = "&" if "?" in actual else "?"
            alt_url = f"{actual}{sep}nl={m.group(1)}"
            alt_actual, alt_soup = fetch_page(alt_url, referer=actual)
            alt_img = alt_soup.select_one("img#img")
            alt_src = media_url(alt_actual, alt_img.get("src")) if alt_img else ""
            if alt_src.endswith("/509.gif"):
                _record_ban()
                raise LimitReached("E-Hentai image limit reached")
            if alt_src:
                return alt_src
    raise RuntimeError(f"Could not resolve image URL from {page_url}")


def album_page_count(base, soup, album_id="tmp"):
    for row in soup.select("#gdd tr"):
        k = _text(row.select_one("td.gdt1")).lower()
        if "length" in k:
            cnt = _extract_page_count(row.select_one("td.gdt2"))
            if cnt:
                return cnt
    return len(soup.select("#gdt a[href*='/s/']"))
