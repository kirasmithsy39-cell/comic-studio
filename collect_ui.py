"""Link collection and queue (backed by SQLite `collections` table)."""
from datetime import date
import threading
import time
from tkinter import messagebox
from urllib.parse import urlsplit
from sites import album_listing, fetch_page, site_url


def _infer_last_date(store, url, rec):
    """Return saved last date for a link, falling back to newest album's added date in SQL."""
    if rec.get("last_newest_date"):
        return str(rec["last_newest_date"])[:10]
    if rec.get("last_checked"):
        return str(rec["last_checked"])[:10]
    return store.get_newest_added_for_source(url)


def _next_page_url(current_url, albums, pages, last_ids):
    """Pick the next listing page to scan during incremental 'Check new'."""
    for p in pages or []:
        if p and p != current_url:
            return p
    ids = {a["id"] for a in albums}
    if len(ids) >= 20 and ids != last_ids and "allporncomic.com" in current_url:
        base, _, query = current_url.partition("?")
        head, sep, num = base.rstrip("/").rpartition("/page/")
        if not (sep and num.isdigit()):
            head, num = base.rstrip("/"), "1"
        return f"{head}/page/{int(num) + 1}/" + (f"?{query}" if query else "")
    return None


class CollectMixin:
    def _daily_check(self):
        stamp = self.store.root / "last_check.txt"
        today = time.strftime("%Y-%m-%d")
        last = stamp.read_text(encoding="utf-8") if stamp.exists() else ""
        if not getattr(self, "saving", False) and last != today and self.store.has_collections():
            stamp.write_text(today, encoding="utf-8")
            self._check_new_albums()
        self.root.after(3600_000, self._daily_check)

    def _refresh_queue_view(self):
        if self.queue_list is None:
            return
        self.queue_list.delete(0, "end")
        if self.collect_current:
            self.queue_list.insert("end", f"▶ [Collecting] {self.collect_current}")
        for idx, u in enumerate(self.collect_queue, 1):
            tag = "Paused" if (idx == 1 and self.collect_paused) else "Waiting"
            self.queue_list.insert("end", f"{idx:02d}. [{tag}] {u}")

    def _remove_queued_link(self):
        if self.queue_list is None:
            return
        sel = list(self.queue_list.curselection())
        offset = 1 if self.collect_current else 0
        indices = sorted((i - offset for i in sel if i >= offset), reverse=True)
        for idx in indices:
            if 0 <= idx < len(self.collect_queue):
                self._skip_links([self.collect_queue.pop(idx)])
        self._refresh_queue_view()

    def _report_saved_links(self):
        cols = self.store.get_all_collections()
        if not cols:
            self._append_log("Saved links: none yet.")
            return
        counts = self.store.get_album_counts_by_source()
        unfinished = 0
        self._append_log(f"--- Saved links ({len(cols)}) ---")
        for u, rec in sorted(cols.items()):
            done_n = len(rec.get("done") or [])
            pend_n = len(rec.get("pending") or [])
            alb_n = counts.get(u, 0)
            if pend_n > 0:
                unfinished += 1
            state = f"{pend_n} pending" if pend_n > 0 else "Done"
            last_dt = _infer_last_date(self.store, u, rec)
            dt_txt = f" | last: {last_dt}" if last_dt else ""
            self._append_log(f"  [{state}{dt_txt}] {done_n} pages • {alb_n} albums — {u}")
            urls = (rec.get("done") or []) + (rec.get("pending") or [])
            nums = {
                int(x.split("/page/")[1].split("/")[0])
                for x in urls
                if "/page/" in x and x.split("/page/")[1].split("/")[0].isdigit()
            }
            if nums:
                gaps = sorted(set(range(2, max(nums) + 1)) - nums)
                extra = f"MISSING {len(gaps)}: {gaps[:20]}" if gaps else "no gaps"
                self._append_log(f"      highest page seen {max(nums)} • {extra}")
        self._append_log(f"Summary: {unfinished} unfinished / {len(cols)} total")

    def _queue_unfinished_links(self, auto=False):
        cols = self.store.get_all_collections()
        added = 0
        for u, rec in sorted(cols.items()):
            if rec.get("pending") and not (auto and rec.get("skip")):
                before = len(self.collect_queue) + (1 if self.collect_current else 0)
                self.start_collection(u)
                after = len(self.collect_queue) + (1 if self.collect_current else 0)
                if after > before:
                    added += 1
        self._append_log(f"Queued {added} unfinished link(s) from saved collections.")
        self._refresh_queue_view()

    def _check_new_albums(self):
        urls = sorted(self.store.list_collection_urls())
        if not urls:
            self._append_log("No saved links to check.")
            return
        self._append_log(f"Checking {len(urls)} saved link(s) for new albums since each link's saved date…")
        self.background(self._run_check_new, urls)

    def _run_check_new(self, urls):
        total_new = 0
        today_iso = date.today().isoformat()
        max_pages = 10
        for idx, u in enumerate(urls, 1):
            if idx > 1:
                time.sleep(0.8)
            rec_snap = self.store.get_collection(u) or {}
            cutoff_date = _infer_last_date(self.store, u, rec_snap)
            stop_id = rec_snap.get("last_newest_id") or ""

            page_url = u
            visited = set()
            last_ids = None
            added_total = 0
            pages_checked = 0
            newest_id = ""
            newest_date = ""

            while page_url and page_url not in visited and pages_checked < max_pages:
                visited.add(page_url)
                if pages_checked > 0:
                    time.sleep(0.5)
                try:
                    actual, soup = fetch_page(page_url, referer=u)
                    albums, pages = album_listing(actual, soup)
                except Exception as exc:
                    self.emit("note", f"Check new skipped ({page_url}): {exc}")
                    break
                pages_checked += 1
                if not albums:
                    break
                if pages_checked == 1:
                    newest_id = albums[0]["id"]
                    newest_date = (albums[0].get("date") or today_iso)[:10]

                hit_boundary = False
                to_add = []
                for a in albums:
                    aid = a["id"]
                    a_date = str(a.get("date") or "")[:10]
                    if stop_id and aid == stop_id:
                        hit_boundary = True
                        break
                    if cutoff_date and a_date and a_date < cutoff_date:
                        hit_boundary = True
                        break
                    if self.store.is_album_skipped(aid) or self.store.album_exists(aid):
                        continue
                    a["source"] = u
                    to_add.append(a)

                added = self.store.upsert_albums(to_add, source_url=u, respect_skipped=True) if to_add else 0
                added_total += added
                if hit_boundary or added == 0:
                    break
                unseen_pages = [p for p in pages if p not in visited]
                nxt = _next_page_url(actual, albums, unseen_pages, last_ids)
                last_ids = {a["id"] for a in albums}
                page_url = nxt

            rec = self.store.get_collection(u)
            if rec is not None:
                rec["last_checked"] = today_iso
                rec["last_checked_ts"] = time.time()
                if newest_id:
                    rec["last_newest_id"] = newest_id
                    rec["last_newest_date"] = newest_date
                elif cutoff_date and not rec.get("last_newest_date"):
                    rec["last_newest_date"] = cutoff_date
                self.store.upsert_collection(u, rec)

            total_new += added_total
            since_txt = f" since {cutoff_date}" if cutoff_date else ""
            if added_total:
                self.emit("note", f"New found: +{added_total} album(s) ({pages_checked}p){since_txt} — {u}")
            else:
                self.emit("note", f"No new albums{since_txt} ({pages_checked}p) — {u}")

        self.emit("note", f"Check new finished • +{total_new} new album(s) added total")
        if total_new:
            self.emit("refresh")

    def _clear_queued_links(self):
        self._skip_links(self.collect_queue)
        self.collect_queue.clear()
        self._refresh_queue_view()
        self.status.set("Cleared waiting links from queue")

    def collect(self):
        try:
            url = site_url(self.url.get())
        except ValueError as exc:
            messagebox.showerror("Page URL", str(exc))
            return
        self.start_collection(url)

    def _skip_links(self, urls):
        self.store.mark_collections_skip(urls, skip=True)

    def start_collection(self, url):
        rec = self.store.get_collection(url) or {"pending": [url], "done": []}
        rec["skip"] = False
        self.store.upsert_collection(url, rec)
        if url == self.collect_current or url in self.collections:
            self.status.set("This link is already being collected")
            return
        if url in self.collect_queue:
            self.status.set(f"This link is already queued ({len(self.collect_queue)} waiting)")
            return
        if self.collect_paused:
            self.collect_queue.append(url)
            self.status.set(f"Paused • queued link ({len(self.collect_queue)} waiting) — click Resume collecting")
            self._refresh_queue_view()
            return
        if self.collect_current or self.collections:
            self.collect_queue.append(url)
            self.status.set(f"Queued link • {len(self.collect_queue)} waiting (1 at a time)")
            self._refresh_queue_view()
            return
        cancel = threading.Event()
        self.collect_current = url
        self.collections[url] = cancel
        self.status.set(
            f"Collecting: {urlsplit(url).path or url}"
            + (f" • {len(self.collect_queue)} waiting" if self.collect_queue else "")
        )
        self._refresh_queue_view()
        self.background(self.engine.collect, url, cancel)

    def toggle_saver(self):
        self.saving = self.saver.get()
        if self.saving:
            self._was_paused = self.collect_paused
            self.stop_collecting()
            if not self._was_paused:
                self.pause_file.unlink(missing_ok=True)
            self.status.set("Power saver: only downloads are running")
        else:
            if not self._was_paused:
                self.resume_collecting()
                self._queue_unfinished_links(auto=True)
            self.pending_refresh, self.last_refresh = True, 0.0
            self.status.set("Power saver off")

    def stop_collecting(self):
        self.collect_paused = True
        self.pause_file.touch()
        for url, cancel in self.collections.items():
            cancel.set()
        self.store.clear_collections_active(list(self.collections.keys()))
        q_txt = f" ({len(self.collect_queue)} link(s) still queued)" if self.collect_queue else ""
        self.status.set(f"Paused collecting{q_txt} — click Resume collecting to continue")
        self._refresh_queue_view()

    def resume_collecting(self):
        self.collect_paused = False
        self.pause_file.unlink(missing_ok=True)
        if self.collections or self.collect_current:
            self.status.set("Collection is already running")
            return
        if not self.collect_queue:
            self.status.set("No queued links to resume")
            return
        nxt = self.collect_queue.pop(0)
        self.start_collection(nxt)
