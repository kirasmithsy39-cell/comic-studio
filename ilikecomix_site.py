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

BASE_HOME = "https://ilikecomix.com/"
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

_SIZE_SUFFIX_RE = re.compile(r"-\d+x\d+(?=\.(?:webp|jpe?g|png|gif)$)", re.I)
_IMG_EXT_RE = re.compile(r"\.(?:webp|jpe?g|png|gif)(?:\?.*)?$", re.I)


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
        or p.hostname not in ("ilikecomix.com", "www.ilikecomix.com")
        or p.username
        or p.password
    ):
        raise ValueError("Enter an HTTPS ilikecomix.com URL.")
    return text


def media_url(base, value):
    raw = (value or "").strip()
    if not raw or raw.startswith("data:"):
        return ""
    u = urljoin(base, raw)
    p = urlsplit(u)
    if (
        p.scheme == "https"
        and (p.hostname == "ilikecomix.com" or (p.hostname or "").endswith(".ilikecomix.com"))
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
    return "ilx_" + (slug or hashlib.sha1(url.encode("utf-8")).hexdigest()[:12])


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


def _pick_raw_img(img, base):
    if not img:
        return ""
    for attr in ("data-orig-file", "data-large-file", "data-full-url", "data-src", "data-lazy-src", "src"):
        u = media_url(base, img.get(attr))
        if u:
            return u
    return ""


def _best_full_image(img, base):
    """Resolve full-size image URL (prefer wrapping <a href>, else strip WordPress -WxH suffix)."""
    parent_a = img.find_parent("a", href=True)
    if parent_a:
        href = (parent_a.get("href") or "").strip()
        if _IMG_EXT_RE.search(href):
            u = media_url(base, href)
            if u:
                return u

    srcset = (img.get("data-srcset") or img.get("srcset") or "").strip()
    if srcset:
        best_w = -1
        best_u = ""
        for part in srcset.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            cand = media_url(base, tokens[0])
            if not cand:
                continue
            w = 0
            if len(tokens) > 1 and tokens[1].endswith("w") and tokens[1][:-1].isdigit():
                w = int(tokens[1][:-1])
            if w > best_w:
                best_w = w
                best_u = cand
        if best_u:
            return _strip_size_suffix(best_u)

    raw = _pick_raw_img(img, base)
    return _strip_size_suffix(raw) if raw else ""


def _strip_size_suffix(url):
    p = urlsplit(url)
    new_path = _SIZE_SUFFIX_RE.sub("", p.path)
    return urlunsplit((p.scheme, p.netloc, new_path, p.query, ""))


def _page_prefix(url):
    path = urlsplit(url).path
    return re.sub(r"/page/\d+/?$", "/", path).rstrip("/") + "/"


def album_listing(base, soup):
    albums = {}
    for art in soup.select("article.post, article"):
        a = art.select_one("h2.post-title a[href], h2 a[href], h3 a[href], .post-image a[href], a[href]")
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
        if re.search(r"/page/\d+/?$", p.path) or p.path.startswith("/c-book/"):
            continue
        url = clean_album_url(raw_url)
        ident = album_id_from_url(url)
        if ident in albums:
            continue

        title_node = art.select_one("h2.post-title a, h2 a, h3 a") or a
        img = art.select_one("img")
        title = _text(title_node) or (title_node.get("title") or "").strip()
        if not title and img:
            title = (img.get("alt") or "").strip()
        title = title or ident

        cover = _pick_raw_img(img, base)
        tags = ", ".join(_text(t) for t in art.select(".post-tag a")[:5] if _text(t))
        albums[ident] = {
            "id": ident,
            "url": url,
            "title": title,
            "author": "",
            "cover": cover,
            "tags": tags,
        }

    pages = []
    base_p = urlsplit(base)
    prefix = _page_prefix(base)
    for a in soup.select("a.next, .pagenav a, .pagination a, .wp-pagenavi a, a[href*='/page/']"):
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


def album_media(base, soup, album_id):
    items = []
    seen = set()
    imgs = soup.select(".entry-content img, .post-content img")
    if not imgs:
        imgs = soup.select("article img")
    for idx, img in enumerate(imgs, 1):
        full = _best_full_image(img, base)
        if not full or full in seen:
            continue
        # Ignore small UI/avatar icons if any sneak in outside /comic/ or /wp-content/uploads/
        if "/comic/" not in full and "/uploads/" not in full:
            continue
        seen.add(full)
        poster = _pick_raw_img(img, base) or full
        ident = f"{album_id}_{idx:03d}"
        items.append({
            "id": ident,
            "album": album_id,
            "kind": "image",
            "page": idx,
            "source": full,
            "poster": poster,
            "title": f"Page {idx:03d}",
            "width": 0,
            "height": 0,
        })
    return items


def album_page_count(base, soup, album_id="tmp"):
    return len(album_media(base, soup, album_id))
