import hashlib
import json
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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://multporn.net/",
}

_tls = threading.local()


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
        or p.hostname not in ("multporn.net", "www.multporn.net")
        or p.username
        or p.password
    ):
        raise ValueError("Enter an HTTPS multporn.net URL.")
    return text


def media_url(base, value):
    if not value:
        return ""
    u = urljoin(base, value)
    p = urlsplit(u)
    if (
        p.scheme == "https"
        and (p.hostname == "multporn.net" or (p.hostname or "").endswith(".multporn.net"))
        and not p.username
        and not p.password
    ):
        return u
    return ""


def clean_album_url(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path.rstrip("/"), "", ""))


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


def fetch_bytes(url, referer="https://multporn.net/", timeout=25):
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


def album_listing(base, soup):
    albums = {}
    for cell in soup.select("table.views-view-grid td"):
        a = cell.select_one(".views-field-title a[href]")
        is_category = False
        if not a:
            a = cell.select_one("strong a[href], a[href]")
            is_category = True
        if not a:
            continue
        raw_url = urljoin(base, a["href"])
        try:
            site_url(raw_url)
        except ValueError:
            continue
        url = clean_album_url(raw_url)
        ident = album_id_from_url(url)
        title = _text(a) or ident
        author = _text(cell.select_one(".views-field-field-author .field-content"))
        tags = _text(cell.select_one(".views-field-field-category .field-content"))
        characters = _text(cell.select_one(".views-field-field-characters .field-content"))
        img = cell.select_one(".views-field-field-preview img[src]") or cell.select_one("img[src]")
        cover = media_url(base, img.get("src", "")) if img else ""
        albums[ident] = {
            "id": ident,
            "url": url,
            "title": title,
            "author": author or ("Category" if is_category else ""),
            "cover": cover,
            "tags": tags,
            "characters": characters,
        }

    pages = []
    base_p = urlsplit(base)
    for a in soup.select("ul.pager a[href], .pager a[href], li.pager-next a[href]"):
        u = urljoin(base, a["href"])
        p = urlsplit(u)
        if (
            p.scheme == "https"
            and p.hostname == base_p.hostname
            and p.path.rstrip('/') == base_p.path.rstrip('/')
            and re.fullmatch(r"\d+(?:,\d+)*", parse_qs(p.query).get("page", [""])[0])
        ):
            pages.append(u)
    return list(albums.values()), list(dict.fromkeys(pages))


def album_media(base, soup, album_id):
    items = []
    seen = set()

    # Primary: multread-gallery JSON embedded in data-pages
    gallery = soup.select_one("div.multread-gallery[data-pages]")
    if gallery:
        node_id = (gallery.get("data-id") or "").strip() or album_id
        try:
            pages = json.loads(gallery.get("data-pages") or "[]")
        except ValueError:
            pages = []
        for idx, p in enumerate(pages, 1):
            if not isinstance(p, dict):
                continue
            src = media_url(base, p.get("original") or p.get("large") or p.get("src") or "")
            if not src or src in seen:
                continue
            seen.add(src)
            thumb = media_url(base, p.get("thumb") or p.get("grid") or p.get("src") or "")
            ident = f"{node_id}_{idx:03d}"
            items.append({
                "id": ident,
                "album": album_id,
                "kind": "image",
                "page": idx,
                "source": src,
                "poster": thumb,
                "title": f"Page {idx:03d}",
                "width": int(p.get("width") or 0),
                "height": int(p.get("height") or 0),
            })

    # Fallback: direct image elements inside Drupal field containers
    if not items:
        for idx, img in enumerate(
            soup.select(".field-name-field-com-pages img[src], .field-name-field-pictures img[src], .jb-image img[src]"),
            1,
        ):
            src = media_url(base, img.get("data-original") or img.get("data-src") or img.get("src") or "")
            if not src or src in seen or "/styles/" in src:
                continue
            seen.add(src)
            ident = f"{album_id}_{idx:03d}"
            items.append({
                "id": ident,
                "album": album_id,
                "kind": "image",
                "page": idx,
                "source": src,
                "poster": src,
                "title": f"Page {idx:03d}",
                "width": 0,
                "height": 0,
            })

    return items


def album_page_count(base, soup, album_id="tmp"):
    gallery = soup.select_one("div.multread-gallery[data-pages]")
    if gallery:
        try:
            pages = json.loads(gallery.get("data-pages") or "[]")
            if isinstance(pages, list):
                return len(pages)
        except ValueError:
            pass
        details = gallery.get("data-details") or ""
        m = re.search(r"(\d+)\s*page", details, re.I)
        if m:
            return int(m.group(1))
    items = album_media(base, soup, album_id)
    return len(items)
