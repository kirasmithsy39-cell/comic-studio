"""Optimized download & collection engine.

- Dispatcher reads ONLY pending (`queued`/`running`) jobs from SQLite.
- Preserves: 1 chapter per site at a time, max 2 images per site, 0.5s interval per site.
- Never re-downloads already downloaded or cancelled/skipped items.
- Updates only changed DB rows and recomputes counters only for the affected album(s).
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
import requests
from ehentai_site import LimitReached
from sites import (
    album_chapters,
    album_id_from_url,
    album_listing,
    album_media,
    chapter_media,
    clean_album_url,
    fetch_bytes,
    fetch_page,
    resolve_media_url,
)


class Paused(Exception):
    pass


class Engine:
    def __init__(self, store, notify, max_parallel=5):
        self._next_start = {}
        self.store = store
        self.notify = notify
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.ctrl_lock = threading.RLock()
        self.active_controls = {}
        self.cancelled = set()
        self.max_parallel = max(1, min(8, int(max_parallel)))
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.running = set()
        self._last_group = None
        self.worker = threading.Thread(target=self.dispatch, daemon=True)
        self.worker.start()

    @property
    def active(self):
        with self.ctrl_lock:
            return bool(self.active_controls)

    def set_max_parallel(self, n):
        self.max_parallel = max(1, min(8, int(n)))
        self.wake.set()

    def queue(self, ids):
        added = self.store.queue_media_jobs(ids)
        if added:
            self.wake.set()
            self.notify("refresh")
        return added

    def pause(self):
        with self.ctrl_lock:
            for ev in self.active_controls.values():
                ev.set()
        self.store.pause_all_queued()
        self.notify("refresh")

    def resume(self):
        self.store.resume_paused_and_failed()
        self.wake.set()
        self.notify("refresh")

    def retry_failed(self):
        count = self.store.retry_failed_jobs()
        if count:
            self.wake.set()
            self.notify("refresh")
        return count

    def cancel(self, keys):
        rows = self.store.get_jobs_for_cancel(keys)
        affected_albums = set()
        for r in rows:
            if r["state"] == "done":
                continue
            key = r["key"]
            mid = r["media_id"]
            self.store.mark_skipped(mid)
            it = self.store.get_media(mid)
            if it:
                self.store.delete_item_artifacts(it)
            with self.ctrl_lock:
                ev = self.active_controls.get(key)
                if ev:
                    self.cancelled.add(key)
                    ev.set()
                    continue
            self.store.update_job(key, state="cancelled")
            if r["album_id"]:
                affected_albums.add(r["album_id"])
        if affected_albums:
            self.store.recompute_album_counters(affected_albums)
        self.notify("refresh")

    def change(self, key, **values):
        self.store.update_job(key, **values)

    def move_group_priority(self, target_group, mode="top"):
        """Reorder (album_id, chapter) pending groups via SQL priority integers."""
        ok = self.store.move_group_priority(target_group, mode)
        if ok:
            self._last_group = None
            self.wake.set()
            self.notify("refresh")
        return ok

    def dispatch(self):
        while not self.stop.is_set():
            started = False
            with self.ctrl_lock:
                active_keys = set(self.running)
            # Only reads queued/running rows via indexed SQL query!
            candidates, target = self.store.get_dispatch_candidates(active_keys=active_keys, max_per_site=5, per_site_limits={"e-hentai.org": 2})
            for key, job in candidates:
                if self.stop.is_set():
                    break
                with self.ctrl_lock:
                    if key in self.active_controls or len(self.running) >= self.max_parallel:
                        continue
                    ev = threading.Event()
                    self.active_controls[key] = ev
                    self.running.add(key)
                self.change(key, state="running", error="")
                started = True
                self.pool.submit(self._run_job, key, dict(job), ev)
            if started and target != self._last_group:
                self._last_group = target
                self.notify("refresh")
            self.wake.wait(0.4)
            self.wake.clear()

    def _run_job(self, key, job, control):
        album_id = job.get("album_id", "")
        chapter = (job.get("chapter") or "").strip()
        try:
            item = self.store.get_media(job["id"])
            if not item:
                self.change(key, state="failed", error="Media record missing")
                return
            album_id = item.get("album_id") or album_id
            chapter = (item.get("chapter") or "").strip()
            album = self.store.get_album(album_id) or {}

            dest = self.store.photo_path(item, create_dirs=True, album=album)
            if self.store.is_duplicate_source(item):
                self.store.delete_item_artifacts(item)
                self.change(key, state="done", error="Duplicate skipped")
                return
            if not dest.exists():
                if control.is_set():
                    raise Paused()
                referer = album.get("url") or item["source"]
                # 0.5 s between image starts on the same site
                host = urlsplit(referer).netloc
                with self.ctrl_lock:
                    slot = max(time.monotonic(), self._next_start.get(host, 0))
                    gap = 1.5 if "e-hentai.org" in host else 0.5
                    self._next_start[host] = slot + gap
                if control.wait(max(0, slot - time.monotonic())):
                    raise Paused()
                dl_url = resolve_media_url(item["source"], referer=referer) if item.get("resolve") else item["source"]
                dl_ref = item["source"] if item.get("resolve") else referer
                if control.is_set():
                    raise Paused()
                data = fetch_bytes(dl_url, referer=dl_ref, timeout=30)
                if control.is_set():
                    raise Paused()
                part = Path(str(dest) + ".part")
                part.write_bytes(data)
                part.replace(dest)
            self.store.mark_downloaded(item, dest_path=dest)
            self.store.delete_item_artifacts(item)
            self.change(key, state="done", error="")
        except Paused:
            with self.ctrl_lock:
                was_cancelled = key in self.cancelled
                self.cancelled.discard(key)
            if self.stop.is_set() and not was_cancelled:
                pass
            elif was_cancelled:
                self.change(key, state="cancelled")
            else:
                self.change(key, state="paused")
        except LimitReached as exc:
            self.store.pause_site_jobs("e-hentai.org", key, str(exc)[:200])
            self.notify("note", f"{exc} • E-Hentai paused, press Resume all later")
            self.notify("refresh")
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                it = self.store.get_media(job["id"])
                if it:
                    self.store.delete_item_artifacts(it)
                self.store.delete_job_and_skip(key, job["id"])
                self.notify("note", f"Skipped deleted image {job['id']} ({status})")
            else:
                self.change(key, state="failed", error=str(exc)[:200])
        except Exception as exc:
            self.change(key, state="failed", error=str(exc)[:200])
        finally:
            with self.ctrl_lock:
                self.active_controls.pop(key, None)
                self.running.discard(key)
            if album_id and not self.store.has_pending_in_group(album_id, chapter):
                self._last_group = None
                self.notify("refresh")
            self.wake.set()

    def collect(self, url, cancel):
        record = self.store.get_collection(url) or {"pending": [url], "done": []}
        if not record["pending"]:
            def number(u):
                tail = u.split("/page/")[-1].split("/")[0] if "/page/" in u else ""
                return int(tail) if tail.isdigit() else 1
            last = max(record["done"], key=number, default=url)
            record["pending"] = [last]
            record["done"] = [u for u in record["done"] if u != last]
        record["active"] = not cancel.is_set()
        self.store.upsert_collection(url, record)

        fails = empty = 0
        last_ids = None
        while not cancel.is_set():
            record = self.store.get_collection(url)
            if not record or not record["pending"]:
                if record:
                    record["active"] = False
                    self.store.upsert_collection(url, record)
                break
            page = record["pending"][0]
            if record.get("done"):
                if cancel.wait(0.3):
                    break
            prev_ref = record["done"][-1] if record.get("done") else url
            try:
                actual, soup = fetch_page(page, referer=prev_ref)
            except Exception as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (404, 410) and record.get("done"):
                    record["pending"] = [p for p in record["pending"] if p != page]
                    self.store.upsert_collection(url, record)
                    continue
                if status not in (404, 410) and not isinstance(exc, ValueError) and fails < 5:
                    fails += 1
                    self.notify("note", f"Connection problem, retry {fails}/5 in 2 minutes: {page}")
                    if cancel.wait(120):
                        break
                    continue
                if status in (404, 410) or isinstance(exc, ValueError):
                    self.store.delete_collection(url)
                else:
                    record["active"] = False
                    self.store.upsert_collection(url, record)
                self.notify("error", f"Stopped invalid/unreachable link:\n{page}\n\n{exc}")
                break
            fails = 0
            albums, pages = album_listing(actual, soup)
            if not albums and not record.get("done"):
                chapters = album_chapters(actual, soup)
                direct_imgs = album_media(actual, soup, "direct")
                if chapters or direct_imgs:
                    cu = clean_album_url(actual)
                    ident = album_id_from_url(cu)
                    h1 = soup.select_one("h1#gn, h1.mdr-ci-title, h1.post-title, h1")
                    title = h1.get_text(" ", strip=True) if h1 else ident
                    img = soup.select_one(".mdr-ci-cover img, .summary_image img, .post-image img")
                    cover = ""
                    if img:
                        cover = (img.get("data-src") or img.get("data-lazy-src") or img.get("src") or "").strip()
                    entry = {
                        "id": ident,
                        "url": cu,
                        "title": title,
                        "author": "",
                        "cover": cover,
                        "tags": "",
                    }
                    if chapters:
                        entry["chapter_count"] = len(chapters)
                    else:
                        entry["page_count"] = len(direct_imgs)
                    albums = [entry]
                    pages = []
            if not albums and record.get("done"):
                empty += 1
                if empty > 3:
                    self.notify("error", f"Page came back empty, stopped here (kept for later):\n{page}")
                    break
                if cancel.wait(60):
                    break
                continue
            empty = 0

            added_new = self.store.upsert_albums(albums, source_url=url, respect_skipped=True)
            record["pending"].pop(0)
            if page not in record["done"]:
                record["done"].append(page)
            for p in pages:
                if p not in record["done"] and p not in record["pending"]:
                    record["pending"].append(p)
            ids = {a["id"] for a in albums}
            if not record["pending"] and len(ids) >= 20 and ids != last_ids and added_new > 0 and "allporncomic.com" in page:
                base, _, query = page.partition("?")
                head, sep, num = base.rstrip("/").rpartition("/page/")
                if not (sep and num.isdigit()):
                    head, num = base.rstrip("/"), "1"
                nxt = f"{head}/page/{int(num) + 1}/" + (f"?{query}" if query else "")
                if nxt not in record["done"]:
                    record["pending"].append(nxt)
            today_iso = date.today().isoformat()
            record["last_checked"] = today_iso
            record["last_checked_ts"] = time.time()
            if albums and (page == url or not record.get("last_newest_id")):
                first = albums[0]
                record["last_newest_id"] = first["id"]
                record["last_newest_date"] = (first.get("date") or today_iso)[:10]
            last_ids = ids
            self.store.upsert_collection(url, record)
            self.notify("collect", len(record["done"]), len(albums), added_new)
        self.notify("refresh")

    def download_albums(self, album_ids):
        total = 0
        self.store.set_finished(list(album_ids), False)
        for ident in dict.fromkeys(album_ids):
            album = self.store.get_album(ident)
            if not album:
                continue
            try:
                actual, soup = fetch_page(album["url"])
            except requests.HTTPError as exc:
                if getattr(getattr(exc, "response", None), "status_code", None) in (404, 410):
                    self.store.skip_and_remove_album(ident)
                    self.notify("note", f"Album {ident} deleted on site — removed")
                    continue
                self.notify("download_failed", ident, album["title"], str(exc))
                self.notify("error", f"Could not read {album['title']}: {exc}")
                continue
            except Exception as exc:
                self.notify("download_failed", ident, album["title"], str(exc))
                self.notify("error", f"Could not read {album['title']}: {exc}")
                continue

            chapters = album_chapters(actual, soup)
            items = []
            if chapters:
                for ch_idx, ch in enumerate(chapters, 1):
                    if self.stop.is_set():
                        break
                    self.notify("note", f"Reading {album['title']} • ch {ch_idx}/{len(chapters)}")
                    if ch_idx > 1:
                        time.sleep(0.35)
                    try:
                        c_url, c_soup = fetch_page(ch["url"], referer=actual)
                    except requests.HTTPError as exc:
                        st = getattr(getattr(exc, "response", None), "status_code", None)
                        if st in (404, 410):
                            continue
                        self.notify("note", f"Skipped chapter {ch['title']}: {exc}")
                        continue
                    except Exception as exc:
                        self.notify("note", f"Skipped chapter {ch['title']}: {exc}")
                        continue
                    items.extend(chapter_media(c_url, c_soup, ident, chapter_idx=ch_idx, chapter_id=ch["id"]))
            else:
                try:
                    items = album_media(actual, soup, ident)
                except Exception as exc:
                    self.notify("download_failed", ident, album["title"], str(exc))
                    self.notify("error", f"Could not read {album['title']}: {exc}")
                    continue

            # Multporn category index expansion
            if not items and not chapters:
                sub_albums, sub_pages = album_listing(actual, soup)
                if sub_albums:
                    visited = {actual}
                    pending = [p for p in sub_pages if p not in visited]
                    all_sub = list(sub_albums)
                    page_num = 1
                    while pending and not self.stop.is_set():
                        nxt_url = pending.pop(0)
                        if nxt_url in visited:
                            continue
                        visited.add(nxt_url)
                        page_num += 1
                        time.sleep(0.8)
                        try:
                            n_actual, n_soup = fetch_page(nxt_url, referer=actual)
                            n_albums, n_pages = album_listing(n_actual, n_soup)
                        except Exception as exc:
                            self.notify("note", f"Stopped category '{album['title']}' at page {page_num}: {exc}")
                            break
                        all_sub.extend(n_albums)
                        for p in n_pages:
                            if p not in visited and p not in pending:
                                pending.append(p)
                        self.notify("note", f"Expanding '{album['title']}' • page {page_num} ({len(all_sub)} albums)")
                    self.store.upsert_albums(all_sub, source_url=actual, respect_skipped=True)
                    self.notify("note", f"Expanded '{album['title']}' → {len(all_sub)} albums ({page_num} pages)")
                    self.notify("refresh")
                    continue

            if not items:
                self.notify("download_failed", ident, album["title"], "No images found")
                self.notify("note", f"No images found in {album['title']}")
                continue

            self.store.update_album_counts_meta(
                ident,
                page_count=len(items),
                chapter_count=len(chapters) if chapters else None,
            )
            self.store.clear_album_failed([ident])
            accepted = self.store.upsert_media_batch(items, respect_skipped=True)
            total += self.queue(accepted)
        self.notify("photos_queued", total)

    def download_chapters(self, ident, selected_chapters, referer=None):
        """Download only user-selected (1-based chapter_idx, chapter_dict) items for a comic."""
        album = self.store.get_album(ident)
        if not album or not selected_chapters:
            return
        self.store.set_finished([ident], False)
        ref = referer or album.get("url")
        all_items = []
        total_sel = len(selected_chapters)
        for pos, (ch_idx, ch) in enumerate(selected_chapters, 1):
            if self.stop.is_set():
                break
            self.notify(
                "note",
                f"Reading {album['title']} • {ch.get('title') or f'Ch {ch_idx}'} ({pos}/{total_sel})",
            )
            if pos > 1:
                time.sleep(0.35)
            try:
                c_url, c_soup = fetch_page(ch["url"], referer=ref)
            except requests.HTTPError as exc:
                st = getattr(getattr(exc, "response", None), "status_code", None)
                if st in (404, 410):
                    self.notify("note", f"Skipped deleted chapter {ch.get('title', ch_idx)} ({st})")
                    continue
                self.notify("note", f"Skipped chapter {ch.get('title', ch_idx)}: {exc}")
                continue
            except Exception as exc:
                self.notify("note", f"Skipped chapter {ch.get('title', ch_idx)}: {exc}")
                continue
            all_items.extend(chapter_media(c_url, c_soup, ident, chapter_idx=ch_idx, chapter_id=ch["id"]))
        if not all_items:
            self.notify("note", f"No images found in selected chapter(s) of {album['title']}")
            return
        accepted = self.store.upsert_media_batch(all_items, respect_skipped=True)
        queued = self.queue(accepted)
        self.notify("photos_queued", queued)

    def close(self):
        self.stop.set()
        with self.ctrl_lock:
            for ev in self.active_controls.values():
                ev.set()
        self.wake.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.worker.join(timeout=2)
        self.store.flush()
