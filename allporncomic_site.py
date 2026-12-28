import hashlib
import re
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
import requests
from bs4 import BeautifulSoup

try:
    import lxml  # noqa: F401
    PARSER = "lxml"
except ImportError:
    PARSER = "html.parser"

BASE_HOME = "https://allporncomic.com/"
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

_SKIP_PREFIXES = (
    "/user-settings",
    "/contact-us",
    "/advertise",
    "/collections",
    "/home-",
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
        _tls.session = s
    return s


def site_url(value):
    text = (value or "").strip()
    p = urlsplit(text)
    if (
        p.scheme != "https"
        or p.hostname not in ("allporncomic.com", "www.allporncomic.com")
        or p.username
        or p.password
    ):
        raise ValueError("Enter an HTTPS allporncomic.com URL.")
    return text


def media_url(base, value):
    raw = (value or "").strip()
    if not raw or raw.startswith("data:"):
        return ""
    u = urljoin(base, raw)
    p = urlsplit(u)
    if (
        p.scheme == "https"
        and (p.hostname == "allporncomic.com" or (p.hostname or "").endswith(".allporncomic.com"))
        and not p.username
        and not p.password
    ):
        return u
    return ""


def clean_album_url(url):
    p = urlsplit(url)
    path = p.path if p.path.endswith("/") else p.path + "/"
    return urlunsplit((p.scheme, p.netloc, path, "", ""))


def album_id_from_url(url):
    path = urlsplit(url).path.strip("/")
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", path).strip("_")
    if len(slug) > 64:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
        slug = slug[:55] + "_" + digest
    return slug or hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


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
            r = s.get(url, headers=hdrs, timeout=timeout)
            if r.status_code in (403, 429, 503) and attempt < 3:
                last_exc = requests.HTTPError(f"{r.status_code} for {url}", response=r)
                continue
            if r.status_code >= 400:
                raise requests.HTTPError(f"{r.status_code} for {url}", response=r)
            site_url(r.url)
            return r.url, BeautifulSoup(r.content, PARSER)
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
    for attr in ("data-full-url", "data-src", "data-lazy-src", "data-original", "src"):
        val = img.get(attr)
        u = media_url(base, val)
        if u:
            return u
    return ""


def _page_prefix(url):
    path = urlsplit(url).path
    return re.sub(r"/page/\d+/?$", "/", path).rstrip("/") + "/"


def album_listing(base, soup):
    albums = {}
    cards = soup.select(".page-item-detail, .manga__item, .c-tabs-item__content")
    for card in cards:
        a = card.select_one(
            ".post-title a[href], h3 a[href], h5 a[href], .item-thumb a[href], a[href]"
        )
        if not a:
            continue
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        raw_url = urljoin(base, href)
        try:
            site_url(raw_url)
        except ValueError:
            continue
        p = urlsplit(raw_url)
        if p.path.startswith(_SKIP_PREFIXES) or re.search(r"/page/\d+/?$", p.path):
            continue
        url = clean_album_url(raw_url)
        ident = album_id_from_url(url)
        if ident in albums:
            continue

        title_node = card.select_one(".post-title a, h3 a, h5 a") or a
        title = _text(title_node) or (title_node.get("title") or "").strip()
        img = card.select_one("img")
        if not title and img:
            title = (img.get("alt") or "").strip()
        title = title or ident

        author = _text(card.select_one(".mg_author .summary-content, .post-author"))
        tags = _text(card.select_one(".mg_genres .summary-content, .genres"))
        cover = _pick_img_src(img, base)

        ch_count = None
        ch_node = card.select_one(".list-chapter .chapter-item .chapter a, .latest-chap .chapter a")
        if ch_node:
            m = re.search(r"\b(\d+)\b", _text(ch_node))
            if m:
                ch_count = int(m.group(1))

        entry = {
            "id": ident,
            "url": url,
            "title": title,
            "author": author,
            "cover": cover,
            "tags": tags,
        }
        if isinstance(ch_count, int) and ch_count > 0:
            entry["chapter_count"] = ch_count
        albums[ident] = entry

    pages = []
    base_p = urlsplit(base)
    prefix = _page_prefix(base)
    for a in soup.select("a.next, .nav-previous a, .wp-pagenavi a, .pagination a, a[href*='/page/']"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        u = urljoin(base, href)
        p = urlsplit(u)
        if (
            p.scheme == "https"
            and p.hostname == base_p.hostname
            and re.search(r"/page/\d+/?$", p.path)
            and _page_prefix(u) == prefix
        ):
            clean_u = urlunsplit((p.scheme, p.netloc, p.path.rstrip("/") + "/", p.query, ""))
            pages.append(clean_u)

    return list(albums.values()), list(dict.fromkeys(pages))


def album_chapters(base, soup):
    """Return chapters ordered oldest-to-newest from a Madara comic page."""
    raw = []
    seen = set()
    for a in soup.select("li.wp-manga-chapter a[href]"):
        href = (a.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        u = urljoin(base, href)
        try:
            site_url(u)
        except ValueError:
            continue
        cu = clean_album_url(u)
        if cu in seen:
            continue
        seen.add(cu)
        label = _text(a) or album_id_from_url(cu)
        raw.append({"id": album_id_from_url(cu), "url": cu, "title": label})
    # WordPress Madara lists newest chapter first; reverse so reading order is 1..N.
    raw.reverse()
    return raw


def chapter_media(base, soup, album_id, chapter_idx=0, chapter_id=""):
    """Extract ordered reader images from a single Madara chapter page."""
    items = []
    seen = set()
    imgs = soup.select(".reading-content img")
    prefix = chapter_id or album_id
    ch_label = f"Ch{chapter_idx:02d}" if chapter_idx > 0 else ""
    for idx, img in enumerate(imgs, 1):
        src = _pick_img_src(img, base)
        if not src or src in seen:
            continue
        seen.add(src)
        ident = f"{prefix}_{idx:03d}"
        title = f"{ch_label} - Page {idx:03d}" if ch_label else f"Page {idx:03d}"
        items.append({
            "id": ident,
            "album": album_id,
            "chapter": ch_label,
            "page": idx,
            "kind": "image",
            "source": src,
            "poster": src,
            "title": title,
            "width": 0,
            "height": 0,
        })
    return items


def album_page_count(base, soup, album_id="tmp"):
    """Fast count helper: returns chapter count on comic pages, or image count on a chapter page."""
    chapters = album_chapters(base, soup)
    if chapters:
        return len(chapters)
    for stat in soup.select(".mdr-ci-stat"):
        if "chapter" in _text(stat).lower():
            b = stat.select_one("b")
            m = re.search(r"(\d+)", _text(b))
            if m:
                return int(m.group(1))
    return len(soup.select(".reading-content img"))
