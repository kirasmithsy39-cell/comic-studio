from urllib.parse import urlsplit
import allporncomic_site
import ehentai_site
import ilikecomix_site
import multporn_site

_MODULES = {
    "multporn.net": multporn_site,
    "allporncomic.com": allporncomic_site,
    "ilikecomix.com": ilikecomix_site,
    "e-hentai.org": ehentai_site,
}

_MEDIA_ALIASES = {
    "ehgt.org": ehentai_site,
    "hath.network": ehentai_site,
    "exhentai.org": ehentai_site,
}

_NAMES = {
    "multporn.net": "Multporn",
    "allporncomic.com": "AllPornComic",
    "ilikecomix.com": "ILikeComix",
    "e-hentai.org": "E-Hentai",
}


def _host_key(url):
    host = (urlsplit((url or "").strip()).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    for domain in _MODULES:
        if host == domain or host.endswith("." + domain):
            return domain
    return ""


def _mod_for(url):
    key = _host_key(url)
    if key:
        return _MODULES[key]
    host = (urlsplit((url or "").strip()).hostname or "").lower()
    for domain, mod in _MEDIA_ALIASES.items():
        if host == domain or host.endswith("." + domain):
            return mod
    raise ValueError(
        "Enter an HTTPS URL from multporn.net, allporncomic.com, ilikecomix.com, or e-hentai.org."
    )


def site_name(url):
    return _NAMES.get(_host_key(url), "")


def site_url(value):
    return _mod_for(value).site_url(value)


def fetch_page(url, referer=None):
    return _mod_for(url).fetch_page(url, referer=referer)


def fetch_bytes(url, referer=None, timeout=30):
    mod = _mod_for(referer or url)
    key = _host_key(referer or url)
    ref = referer or (f"https://{key}/" if key else "https://e-hentai.org/")
    return mod.fetch_bytes(url, referer=ref, timeout=timeout)


def resolve_media_url(url, referer=None):
    mod = _mod_for(url)
    if hasattr(mod, "resolve_media_url"):
        return mod.resolve_media_url(url, referer=referer)
    return url


def album_listing(base, soup):
    return _mod_for(base).album_listing(base, soup)


def album_chapters(base, soup):
    mod = _mod_for(base)
    if hasattr(mod, "album_chapters"):
        return mod.album_chapters(base, soup)
    return []


def album_media(base, soup, album_id):
    mod = _mod_for(base)
    if hasattr(mod, "album_media"):
        return mod.album_media(base, soup, album_id)
    if hasattr(mod, "chapter_media"):
        return mod.chapter_media(base, soup, album_id)
    return []


def chapter_media(base, soup, album_id, chapter_idx=0, chapter_id=""):
    mod = _mod_for(base)
    if hasattr(mod, "chapter_media"):
        return mod.chapter_media(base, soup, album_id, chapter_idx=chapter_idx, chapter_id=chapter_id)
    return album_media(base, soup, album_id)


def album_page_count(base, soup, album_id="tmp"):
    return _mod_for(base).album_page_count(base, soup, album_id)


def album_id_from_url(url):
    return _mod_for(url).album_id_from_url(url)


def clean_album_url(url):
    return _mod_for(url).clean_album_url(url)
