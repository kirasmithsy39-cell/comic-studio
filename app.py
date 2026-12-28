import csv
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from PIL import Image, ImageTk
from engine import Engine
from sites import album_chapters, album_page_count, fetch_bytes, fetch_page, site_name, site_url
from storage import Store, _album_folder_name
from ui_grid import AlbumGrid
from collect_ui import CollectMixin
from status_view import clear_archive_thumbs, move_finished, show_status

CONFIG = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "MultpornStudio" / "library.txt"
PAGE_SIZE = 500


def library_root():
    if CONFIG.exists():
        text = CONFIG.read_text(encoding="utf-8").strip()
        if text:
            return Path(text)
    return Path.home() / "Pictures" / "AllPornComicStudio"


class App(CollectMixin):
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.store = Store(library_root())
        self.parallel_var = tk.IntVar(value=8)
        self.engine = Engine(self.store, self.emit, max_parallel=8)
        self.archive_file = self.store.root / "archive.json"
        try:
            self.archive = json.loads(self.archive_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.archive = {}
        self.hidden_file = self.store.root / "hidden.json"
        try:
            self.hidden = set(json.loads(self.hidden_file.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            self.hidden = set()
        self.collections = {}
        self.collect_queue = []
        self.collect_current = None
        self.pause_file = self.store.root / "paused.flag"
        self.collect_paused = self.pause_file.exists()
        self._last_log = ""
        self.log_widget = None
        self.queue_list = None
        self._completed_groups = {}
        self._download_groups = {}
        self._page_albums = {}
        self.processing = set()
        self._optimistic_removed = set()
        self.images = {}
        self.grids = {}
        self.sort = {}
        self._page = {}
        self._page_totals = {}
        self._page_labels = {}
        self._shown, self._order = {}, {}
        self._refresh_token = 0
        self._refresh_busy = False
        self.count_seen, self.count_q, self.count_started = set(), queue.Queue(), False
        self.thumbs_seen, self.thumb_q, self.thumb_lock = set(), queue.Queue(), threading.Lock()
        self.thumb_total = self.thumb_done = self.thumb_failed = 0
        self.thumb_started = False
        self.album_actions = ThreadPoolExecutor(max_workers=1)
        self.db_worker = ThreadPoolExecutor(max_workers=1)
        self.image_token = 0
        self.pending_refresh, self.last_refresh = False, 0.0
        self._cost = 0.0
        self._disk_free_txt, self._disk_at = "", 0.0
        self.errors, self.error_open = [], False
        self.search_job = None

        self._build_ui()
        self.store.clear_collections_active()
        if self.store.migration_report:
            rep = self.store.migration_report
            self._append_log(
                f"Migrated library.db to indexed SQLite tables (backup: {Path(rep['backup']).name if rep['backup'] else 'n/a'}). "
                f"Counts verified: {rep['after_counts']}"
            )
        self.search.trace_add("write", lambda *_: self.search_later())
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(20, self.refresh)
        root.after(3000, self._daily_check)
        root.after(200, lambda: self._queue_unfinished_links(auto=True))
        root.after(200, self.poll)

    def _build_ui(self):
        root = self.root
        root.title("Comics Studio")
        root.geometry("1220x760")
        root.minsize(900, 580)
        root.configure(bg="#151b27")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", background="#202938", foreground="#e6edf7", font=("Segoe UI", 10))
        style.configure("TFrame", background="#202938")
        style.configure("TLabel", background="#202938")
        style.configure("TButton", padding=(10, 7), background="#303d50")
        style.map("TButton", background=[("active", "#415571")])
        style.configure("Accent.TButton", background="#237b83", foreground="white")
        style.map("Accent.TButton", background=[("active", "#30939b")])
        style.configure("Treeview", background="#18212f", fieldbackground="#18212f", foreground="#e6edf7", rowheight=29)
        style.configure("Treeview.Heading", background="#303d50", foreground="#e6edf7", padding=6)
        style.map("Treeview", background=[("selected", "#246c76")])
        style.configure("TNotebook.Tab", padding=(14, 9))
        style.map("TNotebook.Tab", background=[("selected", "#305365")])

        top = ttk.Frame(root, padding=12)
        top.pack(fill="x")
        ttk.Label(top, text="Comics Studio", font=("Segoe UI", 20, "bold")).pack(side="left")
        ttk.Button(top, text="Change library", command=self.change_library).pack(side="right")
        ttk.Button(top, text="Export CSV", command=self.export_csv).pack(side="right", padx=6)
        ttk.Button(top, text="Restore removed", command=self.restore_removed).pack(side="right")
        self.search = tk.StringVar()
        ttk.Entry(top, textvariable=self.search, width=22).pack(side="right", padx=6)
        ttk.Label(top, text="Search").pack(side="right")
        self.empty_link_header = "Empty links (0)"
        self.empty_link_var = tk.StringVar(value=self.empty_link_header)
        self.empty_link_map = {self.empty_link_header: None}
        self.empty_link_box = ttk.Combobox(top, textvariable=self.empty_link_var, values=[self.empty_link_header], state="readonly", width=20)
        self.empty_link_box.pack(side="right", padx=(0, 6))
        self.empty_link_box.bind("<<ComboboxSelected>>", lambda e: self._on_empty_link_selected())
        self.link_var = tk.StringVar(value="All links")
        self.link_map = {"All links": None}
        self.link_box = ttk.Combobox(top, textvariable=self.link_var, values=["All links"], state="readonly", width=24)
        self.link_box.pack(side="right", padx=(8, 4))
        self.link_box.bind("<<ComboboxSelected>>", lambda e: self._on_active_link_selected())

        bar = ttk.Frame(root, padding=(12, 3, 12, 10))
        bar.pack(fill="x")
        self.url = tk.StringVar()
        entry = ttk.Combobox(bar, textvariable=self.url, height=20)

        def fill():
            entry["values"] = self.store.list_collection_urls()

        def show_links(_event):
            if not self.url.get():
                fill()
                entry.after(1, lambda: entry.event_generate("<Down>"))

        entry.configure(postcommand=fill)
        entry.bind("<Button-1>", show_links)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        entry.bind("<Return>", lambda e: self.collect())
        ttk.Button(bar, text="Collect pages", style="Accent.TButton", command=self.collect).pack(side="left")
        ttk.Button(bar, text="Pause collecting", command=self.stop_collecting).pack(side="left", padx=5)
        ttk.Button(bar, text="Resume collecting", command=self.resume_collecting).pack(side="left", padx=(0, 5))
        self.saver = tk.BooleanVar(value=False)
        self.saving = False
        ttk.Checkbutton(bar, text="Power saver", variable=self.saver, command=self.toggle_saver).pack(side="left", padx=5)
        ttk.Button(bar, text="Clean thumbnails", command=lambda: clear_archive_thumbs(self)).pack(side="left", padx=5)
        ttk.Label(bar, text="Photos at once:").pack(side="left", padx=(10, 4))
        par_box = ttk.Combobox(bar, textvariable=self.parallel_var, values=(1, 2, 3, 4, 5, 6, 8), state="readonly", width=3)
        par_box.pack(side="left")
        par_box.bind("<<ComboboxSelected>>", lambda _: self.engine.set_max_parallel(self.parallel_var.get()))

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=4)
        self.trees = {}
        self.frames = {}
        for name in ("Albums", "Downloads", "Failed", "Completed photos", "Archive"):
            frame = ttk.Frame(self.tabs, padding=8)
            self.tabs.add(frame, text=name)
            self.frames[name] = frame
            self._page[name] = 0
            self._page_totals[name] = 0
            actions = ttk.Frame(frame)
            actions.pack(fill="x", pady=(0, 8))
            if name == "Albums":
                self._btn(actions, "Refresh pages", self.collect)
                self._btn(actions, "Download album photos", lambda: self.approve_selected("Albums"), True)
                self._btn(actions, "Choose chapters…", lambda: self.choose_chapters("Albums"))
                self._btn(actions, "Open library folder", lambda: os.startfile(self.store.root))
            elif name == "Downloads":
                self._btn(actions, "Comic status", lambda: show_status(self), True)
                self.site_var = tk.StringVar(value="All sites")
                self.site_box = ttk.Combobox(actions, textvariable=self.site_var, values=["All sites"], state="readonly", width=20)
                self.site_box.pack(side="left", padx=5)
                self.site_box.bind("<<ComboboxSelected>>", lambda e: self._reset_page_and_refresh("Downloads"))
                self._btn(actions, "Pause all", self.engine.pause)
                self.small_var = tk.BooleanVar(value=True)
                ttk.Checkbutton(actions, text="Smallest first", variable=self.small_var,
                                command=lambda: setattr(self.store, "smallest_first", self.small_var.get())).pack(side="left", padx=5)
                self._btn(actions, "Resume all", self.engine.resume, True)
                self._btn(actions, "Retry failed", self.retry_failed)
                self._btn(actions, "Mark finished", lambda: self.mark_finished("Downloads"))
                self._btn(actions, "Cancel selected", self.cancel_jobs)
                self._btn(actions, "Delete & block", self.delete_and_block_downloads)
                self._btn(actions, "Download first", lambda: self.reorder_download("top"))
                self._btn(actions, "Move up", lambda: self.reorder_download("up"))
                self._btn(actions, "Move down", lambda: self.reorder_download("down"))
            elif name == "Failed":
                self._btn(actions, "Retry selected", lambda: self.retry_failed_albums(False), True)
                self._btn(actions, "Retry all", lambda: self.retry_failed_albums(True))
                self._btn(actions, "Move to Albums", self.failed_to_albums)
                self._btn(actions, "Mark finished", lambda: self.mark_finished("Failed"))
                self._btn(actions, "Open in browser", lambda: self.open_in_browser("Failed"))
                self._btn(actions, "Delete & block", self.delete_and_block_failed)
            elif name == "Archive":
                self._btn(actions, "Restore", self.restore)
                self._btn(actions, "Download photos", lambda: self.approve_selected("Archive"), True)
                self._btn(actions, "Choose chapters…", lambda: self.choose_chapters("Archive"))
            else:
                self._btn(actions, "Move finished", lambda: move_finished(self), True)
                self._btn(actions, "Complete missing", self.complete_missing, True)
                self._btn(actions, "Open file", lambda n=name: self.open_local(n))
                self._btn(actions, "Open folder", lambda n=name: self.open_local(n, True))
                self._btn(actions, "Show hidden", self.show_hidden)
                self._btn(actions, "Rescan folder", self.rescan_folder_async)
                self._btn(actions, "Delete & block", self.delete_and_block_completed)
            ttk.Button(actions, text="Clear list", command=lambda n=name: self.remove(n, True)).pack(side="right")

            split = ttk.Panedwindow(frame, orient="horizontal")
            split.pack(fill="both", expand=True)
            left = ttk.Frame(split)
            split.add(left, weight=4)
            cols = ("title", "detail", "status", "number", "added")
            tree = ttk.Treeview(
                left, columns=cols, show="headings", selectmode="extended",
                displaycolumns=("number", "title", "detail", "status", "added"),
            )
            for c, label, width in zip(cols, ("Name", "Details", "Status", "#", "Added"), (260, 240, 100, 50, 95)):
                tree.heading(c, text=label, command=lambda n=name, i=cols.index(c): self.sort_by(n, i))
                tree.column(c, width=width, minwidth=55)
            tree.tag_configure("failed", foreground="#fca5a5")
            tree.tag_configure("done", foreground="#86efac")
            if name not in ("Albums", "Archive"):
                scroll = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
                tree.configure(yscrollcommand=scroll.set)
                scroll.pack(side="right", fill="y")
                tree.pack(fill="both", expand=True)

            # Pagination bar (500 rows per page from SQLite)
            pbar = ttk.Frame(frame)
            pbar.pack(fill="x", pady=(6, 0))
            ttk.Button(pbar, text="◀ Prev", command=lambda n=name: self._change_page(n, -1)).pack(side="left")
            lbl_var = tk.StringVar(value="Page 1 / 1")
            self._page_labels[name] = lbl_var
            ttk.Label(pbar, textvariable=lbl_var).pack(side="left", padx=10)
            ttk.Button(pbar, text="Next ▶", command=lambda n=name: self._change_page(n, 1)).pack(side="left")

            right = ttk.Frame(split, padding=12, width=290)
            split.add(right, weight=1)
            label = ttk.Label(right, text="Selection", wraplength=255, justify="left")
            label.pack(anchor="w", pady=6)
            pic = ttk.Label(right, text="No preview")
            pic.pack(fill="x", pady=8)
            self.trees[name] = (tree, label, pic)
            if name in ("Albums", "Archive"):
                self.grids[name] = AlbumGrid(left, self, name, tree)

            tree.bind("<<TreeviewSelect>>", lambda e, n=name: self.inspect(n))
            tree.bind("<Double-1>", lambda e, n=name: self.open_local(n) if n.startswith("Completed") else self.approve_selected(n) if n == "Albums" else self.retry_failed_albums(False) if n == "Failed" else None)
            tree.bind("<Button-3>", lambda e, n=name: self.context(e, n))
            tree.bind("<Delete>", lambda e, n=name: self.remove(n))
            tree.bind("<Control-a>", lambda e, n=name: self.select_all(n))
            if name == "Albums":
                tree.bind("<Return>", lambda e: self._album_enter_next())
                tree.bind("<KP_Enter>", lambda e: self._album_enter_next())
        self.tabs.hide(self.frames["Archive"])  # archive removed from the window

        self._build_activity_tab()
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self.show_current_tab())
        bottom = ttk.Frame(root, padding=10)
        bottom.pack(fill="x")
        self.totals = tk.StringVar()
        ttk.Label(bottom, textvariable=self.totals).pack(side="right", padx=10)
        self.status = tk.StringVar(value="Ready • Multporn + AllPornComic + ILikeComix + E-Hentai")
        self.status.trace_add("write", lambda *_: self._log_status())
        self._log_status()
        ttk.Label(bottom, textvariable=self.status).pack(side="left", fill="x", expand=True)

    def _build_activity_tab(self):
        frame = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(frame, text="Activity")
        self.frames["Activity"] = frame

        q_hdr = ttk.Frame(frame)
        q_hdr.pack(fill="x", pady=(0, 4))
        ttk.Label(q_hdr, text="Link queue (runs 1 at a time)", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(q_hdr, text="Remove selected", command=self._remove_queued_link).pack(side="right")
        ttk.Button(q_hdr, text="Clear queue", command=self._clear_queued_links).pack(side="right", padx=5)
        ttk.Button(q_hdr, text="Check new", command=self._check_new_albums).pack(side="right", padx=5)
        ttk.Button(q_hdr, text="Queue unfinished", command=self._queue_unfinished_links).pack(side="right", padx=5)
        ttk.Button(q_hdr, text="Saved links status", command=self._report_saved_links).pack(side="right", padx=5)

        q_wrap = ttk.Frame(frame)
        q_wrap.pack(fill="x", pady=(0, 10))
        q_sb = ttk.Scrollbar(q_wrap, orient="vertical")
        self.queue_list = tk.Listbox(
            q_wrap, height=5, selectmode="extended", activestyle="none",
            bg="#1b2431", fg="#e6edf7", selectbackground="#246c76", selectforeground="#ffffff",
            highlightthickness=1, highlightbackground="#303d50", relief="flat",
            font=("Consolas", 9), yscrollcommand=q_sb.set,
        )
        q_sb.configure(command=self.queue_list.yview)
        q_sb.pack(side="right", fill="y")
        self.queue_list.pack(side="left", fill="x", expand=True)

        l_hdr = ttk.Frame(frame)
        l_hdr.pack(fill="x", pady=(0, 4))
        ttk.Label(l_hdr, text="Activity log", font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(l_hdr, text="Clear log", command=self._clear_log).pack(side="right")

        l_wrap = ttk.Frame(frame)
        l_wrap.pack(fill="both", expand=True)
        l_sb = ttk.Scrollbar(l_wrap, orient="vertical")
        self.log_widget = tk.Text(
            l_wrap, wrap="word", state="disabled",
            bg="#0f151e", fg="#cbd5e1", insertbackground="#e6edf7",
            highlightthickness=1, highlightbackground="#303d50", relief="flat",
            font=("Consolas", 9), yscrollcommand=l_sb.set,
        )
        l_sb.configure(command=self.log_widget.yview)
        l_sb.pack(side="right", fill="y")
        self.log_widget.pack(side="left", fill="both", expand=True)

    def _append_log(self, msg):
        if not msg or self.log_widget is None:
            return
        ts = time.strftime("%H:%M:%S")
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", f"[{ts}] {msg}\n")
        line_count = int(self.log_widget.index("end-1c").split(".")[0])
        if line_count > 500:
            self.log_widget.delete("1.0", f"{line_count - 500}.0")
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")

    def _log_status(self):
        msg = (self.status.get() or "").strip()
        if not msg or msg == self._last_log or self.log_widget is None:
            return
        if msg.startswith("Thumbnails "):
            return
        self._last_log = msg
        self._append_log(msg)

    def _clear_log(self):
        if self.log_widget is None:
            return
        self.log_widget.configure(state="normal")
        self.log_widget.delete("1.0", "end")
        self.log_widget.configure(state="disabled")
        self._last_log = ""

    def _btn(self, frame, text, cmd, accent=False):
        ttk.Button(frame, text=text, command=cmd, style="Accent.TButton" if accent else "TButton").pack(side="left", padx=(0, 5))

    def emit(self, *args):
        self.events.put(args)

    def background(self, fn, *args):
        def run():
            try:
                fn(*args)
            except Exception as exc:
                self.emit("error", str(exc))
            finally:
                self.emit("task_done", fn.__name__, args)
        threading.Thread(target=run, daemon=True).start()

    def _active_tab_name(self):
        current = self.tabs.select()
        for name, frame in self.frames.items():
            if str(frame) == current:
                return name
        return "Albums"

    def _change_page(self, name, delta):
        total = self._page_totals.get(name, 0)
        max_page = max(0, (total - 1) // PAGE_SIZE)
        cur = self._page.get(name, 0)
        nxt = max(0, min(max_page, cur + delta))
        if nxt != cur:
            self._page[name] = nxt
            self.refresh()

    def _reset_page_and_refresh(self, name=None):
        if name:
            self._page[name] = 0
        else:
            for k in self._page:
                self._page[k] = 0
        self.refresh()

    def rescan_folder_async(self):
        self.status.set("Scanning photos folder in background…")
        def work():
            found, updated = self.store.scan_photos_folder()
            self.emit("note", f"Folder scan complete: {found} file(s) found, {updated} DB record(s) updated")
            self.emit("refresh")
        threading.Thread(target=work, daemon=True).start()

    def _advance_albums(self, ids, name="Albums"):
        # Invalidate any in-flight background refresh so removed/approved items never flash back
        self._refresh_token += 1
        tree = self.trees[name][0]
        children = list(tree.get_children())
        removed = set(ids)
        index = min((n for n, ident in enumerate(children) if ident in removed), default=0)
        for ident in ids:
            if tree.exists(ident):
                tree.delete(ident)
            self._shown.get(name, {}).pop(ident, None)
            self._page_albums.get(name, {}).pop(ident, None)
        remaining = [ident for ident in children if ident not in removed]
        self._order[name] = remaining
        total = max(0, self._page_totals.get(name, len(remaining)) - len(removed))
        self._page_totals[name] = total
        max_page = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        cur_page = min(self._page.get(name, 0), max_page - 1)
        self._page[name] = cur_page
        self.tabs.tab(self.frames[name], text=f"{name} ({total})")
        if name in self._page_labels:
            self._page_labels[name].set(f"Page {cur_page + 1} / {max_page}  ({total} items)")
        if remaining:
            nxt = remaining[min(index, len(remaining) - 1)]
            tree.selection_set(nxt)
            tree.focus(nxt)
            tree.see(nxt)
            if name in self.grids:
                self.grids[name].anchor = nxt
            self.inspect(name)
        else:
            if name in self.grids:
                self.grids[name].anchor = None
            _t, label, pic = self.trees[name]
            label.configure(text="Selection")
            pic.configure(image="", text="No preview")
            # Automatically load next page / remaining items if this page is now empty
            if total > 0:
                self.refresh()
        if name in self.grids:
            self.grids[name].follow = True
            self.grids[name].draw()

    def _album_enter_next(self):
        self.approve_selected("Albums")
        return "break"

    def approve_selected(self, tab):
        ids = self.selected(tab)
        if tab == "Albums":
            ids = [i for i in ids if not self.archive.get(i)]
        if not ids:
            self.status.set("Nothing selected")
            return
        self.archive.update(dict.fromkeys(ids, True))
        self.store.set_albums_archived(ids, True)
        self.save_archive()
        self.processing.update(ids)
        if tab == "Albums":
            self._advance_albums(ids, "Albums")
        self.status.set(f"Reading {len(ids)} album(s) & starting downloads…")
        self.background(self.engine.download_albums, ids)

    def choose_chapters(self, tab):
        ids = self.selected(tab)
        if not ids:
            self.status.set("Select a comic first")
            return
        ident = ids[0]
        album = self.store.get_album(ident)
        if not album:
            return
        self.status.set(f"Loading chapters for {album['title']}…")
        self.background(self._load_chapters_for_dialog, ident, album)

    def _load_chapters_for_dialog(self, ident, album):
        actual, soup = fetch_page(album["url"])
        chapters = album_chapters(actual, soup)
        if not chapters:
            self.emit("note", f"No chapter list in '{album['title']}' — appears to be a single chapter")
            return
        self.store.update_album_counts_meta(ident, chapter_count=len(chapters))
        self.emit("chapters_dialog", ident, album["title"], actual, chapters)

    def _open_chapters_dialog(self, ident, title, actual_url, chapters):
        win = tk.Toplevel(self.root)
        win.title(f"Chapters — {title}")
        win.configure(bg="#131922")
        win.geometry("460x480")
        win.transient(self.root)

        hdr = ttk.Frame(win, padding=10)
        hdr.pack(fill="x")
        ttk.Label(hdr, text=f"{title} ({len(chapters)} chapters)", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        ttk.Label(hdr, text="Click one chapter, or hold Ctrl/Shift to select multiple.").pack(anchor="w", pady=(2, 0))

        body = ttk.Frame(win, padding=(10, 0, 10, 8))
        body.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(body, orient="vertical")
        lb = tk.Listbox(
            body, selectmode="extended", activestyle="none",
            bg="#1b2431", fg="#e6edf7", selectbackground="#246c76", selectforeground="#ffffff",
            highlightthickness=1, highlightbackground="#303d50", relief="flat",
            font=("Segoe UI", 10), yscrollcommand=sb.set,
        )
        sb.configure(command=lb.yview)
        sb.pack(side="right", fill="y")
        lb.pack(side="left", fill="both", expand=True)
        for idx, ch in enumerate(chapters, 1):
            lb.insert("end", f"{idx:02d}. {ch['title']}")

        bar = ttk.Frame(win, padding=10)
        bar.pack(fill="x")
        ttk.Button(bar, text="Select all", command=lambda: lb.selection_set(0, "end")).pack(side="left")
        ttk.Button(bar, text="Clear", command=lambda: lb.selection_clear(0, "end")).pack(side="left", padx=6)

        def submit():
            sel = list(lb.curselection())
            if not sel:
                self.status.set("No chapter selected")
                return
            chosen = [(i + 1, chapters[i]) for i in sel]
            win.destroy()
            self.status.set(f"Reading {len(chosen)} chapter(s) from {title}…")
            self.background(self.engine.download_chapters, ident, chosen, actual_url)

        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(bar, text="Download selected", style="Accent.TButton", command=submit).pack(side="right", padx=6)
        lb.bind("<Double-1>", lambda _e: submit())
        lb.bind("<Return>", lambda _e: submit())
        self.status.set(f"Loaded {len(chapters)} chapters for {title}")

    def retry_failed_albums(self, all_items=False):
        failed_ids = self.store.get_failed_album_ids()
        ids = failed_ids if all_items else [i for i in self.selected("Failed") if i in failed_ids]
        if not ids:
            self.status.set("Nothing selected in Failed")
            return
        self.store.clear_album_failed(ids, archived=True)
        self.archive.update(dict.fromkeys(ids, True))
        self.save_archive()
        self.processing.update(ids)
        self.status.set(f"Retrying {len(ids)} failed album(s)…")
        self.emit("refresh")
        self.background(self.engine.download_albums, ids)

    def failed_to_albums(self):
        ids = self.selected("Failed")
        if not ids:
            return
        self.store.clear_album_failed(ids, archived=False)
        for i in ids:
            self.archive.pop(i, None)
            self.processing.discard(i)
        self.save_archive()
        self.emit("refresh")

    def failed_to_archive(self):
        ids = self.selected("Failed")
        if not ids:
            return
        self.store.clear_album_failed(ids, archived=True)
        self.archive.update(dict.fromkeys(ids, True))
        self.save_archive()
        self.emit("refresh")

    def open_in_browser(self, tab="Failed"):
        ids = self.selected(tab)
        if not ids:
            self.status.set("Select an album first")
            return
        alb = self._page_albums.get(tab, {}).get(ids[0]) or self.store.get_album(ids[0])
        url = (alb or {}).get("url") or ""
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)
            self.status.set(f"Opened in browser: {alb.get('title', ids[0])}")
        else:
            self.status.set("No valid URL for selected item")

    def delete_and_block_failed(self):
        ids = self.selected("Failed")
        if not ids:
            self.status.set("Select an album in Failed first")
            return
        if not messagebox.askyesno(
            "Delete & block",
            f"Permanently delete & block {len(ids)} failed album(s) so they never show up or download again?",
        ):
            return
        for aid in ids:
            self.store.delete_and_block_group(aid, "")
            self.archive[aid] = True
            self.hidden.add(aid)
            self.processing.discard(aid)
        self._optimistic_removed.update(ids)
        self._advance_albums(ids, "Failed")
        self._optimistic_removed.difference_update(ids)
        self.save_archive()
        self.hidden_file.parent.mkdir(parents=True, exist_ok=True)
        self.hidden_file.write_text(json.dumps(sorted(self.hidden)), encoding="utf-8")
        self.status.set(f"Blocked {len(ids)} failed album(s) permanently")

    def save_archive(self):
        self.album_actions.submit(self._write_archive, dict(self.archive))

    def _write_archive(self, archive):
        try:
            self.archive_file.parent.mkdir(parents=True, exist_ok=True)
            temp = self.archive_file.with_suffix(".tmp")
            temp.write_text(json.dumps(archive), encoding="utf-8")
            temp.replace(self.archive_file)
        except OSError as exc:
            self.emit("error", str(exc))

    def add_archive(self):
        ids = self.selected("Albums")
        if not ids:
            return
        self.archive.update(dict.fromkeys(ids, True))
        self._optimistic_removed.update(ids)
        self.store.set_albums_archived(ids, True)
        self._optimistic_removed.difference_update(ids)
        self._advance_albums(ids, "Albums")
        self.save_archive()

    def restore(self):
        ids = self.selected("Archive")
        if not ids:
            return
        for ident in ids:
            self.archive[ident] = False
        self.store.set_albums_archived(ids, False)
        self.save_archive()
        self.refresh()

    def retry_failed(self):
        count = self.engine.retry_failed()
        self.status.set(f"Retrying {count} failed photo(s)…" if count else "No failed items to retry.")

    def reorder_download(self, mode):
        sel = self.selected("Downloads")
        if not sel:
            self.status.set("Select a download row first")
            return
        grp = self._download_groups.get(sel[0])
        if not grp:
            return
        target = (grp["album"], grp["chapter"])
        if self.engine.move_group_priority(target, mode):
            label = f"{grp['chapter']}" if grp["chapter"] else grp["album"]
            self.status.set(f"Queue updated ({mode}): {label}")
            self.refresh()

    def complete_missing(self):
        ids = [g["album"] for g in map(self._completed_groups.get, self.selected("Completed photos")) if g]
        ids = [i for i in ids if self.store.album_exists(i)]
        if not ids:
            self.status.set("Select a comic first (it must still be in the library)")
            return
        cancelled = self.store.get_cancelled_media_for_albums(ids)
        if cancelled and messagebox.askyesno("Complete", f"Also download {len(cancelled)} cancelled page(s)?"):
            self.store.unskip_media(cancelled)
        self.status.set(f"Reading chapters of {len(ids)} comic(s), download starts after that…")
        self.background(self.engine.download_albums, ids)

    def mark_finished(self, tab):
        sel = self.selected(tab)
        if tab == "Failed":
            ids = list(sel)
        else:
            groups = self._download_groups if tab == "Downloads" else self._completed_groups
            ids = list(dict.fromkeys(groups[s]["album"] for s in sel if s in groups))
        if not ids:
            self.status.set("Select a comic first")
            return
        if not messagebox.askyesno(
            "Mark as finished",
            f"Mark {len(ids)} comic(s) as finished?\nMissing pages will be skipped. Downloaded files are kept.",
        ):
            return
        keys = [k for aid in ids for k in self.store.get_job_keys_for_album(aid)]
        if keys:
            self.engine.cancel(keys)
        if tab == "Failed":
            self.store.clear_album_failed(ids, archived=True)
            self.archive.update(dict.fromkeys(ids, True))
            self.save_archive()
        self.processing.difference_update(ids)
        self.store.set_finished(ids)
        self.status.set(f"Marked {len(ids)} comic(s) as finished")
        self.emit("refresh")

    def cancel_jobs(self):
        sel = self.selected("Downloads")
        keys = []
        for s in sel:
            grp = self._download_groups.get(s)
            if grp:
                keys.extend(self.store.get_job_keys_for_group(grp["album"], grp["chapter"]))
            else:
                keys.append(s)
        if keys and messagebox.askyesno("Cancel", f"Cancel {len(keys)} selected download(s)?"):
            self.engine.cancel(keys)

    def delete_and_block_downloads(self):
        sel = self.selected("Downloads")
        if not sel:
            self.status.set("Select a download item first")
            return
        groups = []
        keys = []
        for s in sel:
            grp = self._download_groups.get(s)
            if grp:
                groups.append((grp["album"], grp["chapter"]))
                keys.extend(self.store.get_job_keys_for_group(grp["album"], grp["chapter"]))
        if not groups:
            return
        if not messagebox.askyesno(
            "Delete & block",
            f"Delete local files and permanently block {len(groups)} selected download(s) so they never download again?",
        ):
            return
        if keys:
            self.engine.cancel(keys)
        total_items = 0
        total_files = 0
        for aid, ch in groups:
            n_items, n_files = self.store.delete_and_block_group(aid, ch)
            total_items += n_items
            total_files += n_files
            if not ch:
                self.archive[aid] = True
        self.save_archive()
        self.status.set(f"Deleted {total_files} file(s) & blocked {total_items} item(s) permanently")
        self.refresh()

    def delete_and_block_completed(self):
        sel = self.selected("Completed photos")
        if not sel:
            self.status.set("Select a comic in Completed photos first")
            return
        album_ids = []
        for s in sel:
            grp = self._completed_groups.get(s)
            if grp:
                album_ids.append(grp["album"])
            elif s.startswith("grp:"):
                album_ids.append(s.split(":", 2)[1])
            else:
                album_ids.append(s)
        album_ids = list(dict.fromkeys(i for i in album_ids if i))
        if not album_ids:
            return
        if not messagebox.askyesno(
            "Delete & block",
            f"Permanently delete all downloaded files for {len(album_ids)} comic(s) and block them from ever downloading again?",
        ):
            return
        # Cancel any still-queued/running jobs for these albums
        keys = []
        for aid in album_ids:
            keys.extend(self.store.get_job_keys_for_album(aid))
        if keys:
            self.engine.cancel(keys)
        total_items = 0
        total_files = 0
        for aid in album_ids:
            n_items, n_files = self.store.delete_and_block_group(aid, "")
            total_items += n_items
            total_files += n_files
            self.archive[aid] = True
            self.hidden.add(aid)
        self._optimistic_removed.update(album_ids)
        self._advance_albums(sel, "Completed photos")
        self._optimistic_removed.difference_update(album_ids)
        self.save_archive()
        self.hidden_file.parent.mkdir(parents=True, exist_ok=True)
        self.hidden_file.write_text(json.dumps(sorted(self.hidden)), encoding="utf-8")
        self.status.set(f"Deleted {total_files} file(s) & blocked {len(album_ids)} comic(s) ({total_items} items)")

    def _remove_albums(self, ids):
        try:
            media = self.store.remove_albums_soft(ids)
            empty = []
            for m in media:
                self.store.delete_item_artifacts(m)
                if not self.store.photo_path(m).exists():
                    empty.append(m["id"])
            if empty:
                self.store.delete_unused_media(empty)
        except Exception as exc:
            self.emit("error", str(exc))
        finally:
            self._optimistic_removed.difference_update(ids)

    def remove(self, name, everything=False, delete=False):
        if everything:
            self.select_all(name)
        ids = self.selected(name)
        if not ids:
            return
        if name == "Downloads":
            self.cancel_jobs()
            return
        if name.startswith("Completed") and not delete:
            alb_ids = []
            for i in ids:
                grp = self._completed_groups.get(i)
                alb_ids.append(grp["album"] if grp else i)
            self.hidden.update(alb_ids)
            self.store.add_hidden_ids(alb_ids)
            self.save_hidden()
            return
        if delete:
            if name.startswith("Completed"):
                self.delete_and_block_completed()
                return
            if not messagebox.askyesno("Confirm", f"Permanently delete {len(ids)} photo file(s)?"):
                return
            for ident in ids:
                m = self.store.get_media(ident)
                if m:
                    self.store.mark_skipped(ident)
                    self.store.delete_item_artifacts(m)
                    p = self.store.photo_path(m)
                    p.unlink(missing_ok=True)
                    self.store.mark_media_file(ident, None, "deleted")
            self.refresh()
            return
        if name in ("Albums", "Archive"):
            self.archive.update(dict.fromkeys(ids, True))
            self._optimistic_removed.update(ids)
            self._advance_albums(ids, name)
            self.album_actions.submit(self._remove_albums, list(ids))
            self.save_archive()

    def save_hidden(self):
        self.hidden_file.parent.mkdir(parents=True, exist_ok=True)
        self.hidden_file.write_text(json.dumps(sorted(self.hidden)), encoding="utf-8")
        self.refresh()

    def show_hidden(self):
        self.store.clear_hidden_ids()
        self.hidden.clear()
        self.save_hidden()

    def restore_removed(self):
        if not messagebox.askyesno("Restore", "Allow removed albums and items to download again?"):
            return
        skipped_albs = self.store.restore_all_removed()
        for ident in skipped_albs:
            self.archive.pop(ident, None)
        self.save_archive()
        self.status.set("Restored • collect pages again to see removed albums")

    def queue_thumbs(self, urls):
        new = [u for u in dict.fromkeys(urls) if u and u not in self.thumbs_seen]
        if not new:
            return
        self.thumbs_seen.update(new)
        todo = [u for u in new if not self.store.thumb_file(u).exists()]
        if not todo:
            return
        with self.thumb_lock:
            self.thumb_total += len(todo)
        for u in todo:
            self.thumb_q.put(u)
        if not self.thumb_started:
            self.thumb_started = True
            for _ in range(3):
                threading.Thread(target=self._thumb_worker, daemon=True).start()

    def _queue_counts(self, albums):
        new = [a for a in albums if a["id"] not in self.count_seen and "e-hentai.org" not in (a.get("url") or "")]
        if not new:
            return
        for a in new[:60]:
            self.count_seen.add(a["id"])
            self.count_q.put((a["id"], a["url"]))
        if not self.count_started:
            self.count_started = True
            threading.Thread(target=self._count_worker, daemon=True).start()

    def _count_worker(self):
        while True:
            ident, url = self.count_q.get()
            try:
                actual, soup = fetch_page(url)
                cnt = album_page_count(actual, soup, ident)
                if "allporncomic.com" in actual:
                    self.store.update_album_counts_meta(ident, chapter_count=cnt)
                else:
                    self.store.update_album_counts_meta(ident, page_count=cnt)
                if self.count_q.qsize() % 5 == 0:
                    self.emit("refresh")
            except Exception:
                pass
            time.sleep(0.5)

    def _thumb_worker(self):
        while True:
            url = self.thumb_q.get()
            while getattr(self, "saving", False):
                time.sleep(2)
            ok = True
            try:
                data = fetch_bytes(url, timeout=20)
                with Image.open(io.BytesIO(data)) as chk:
                    chk.verify()
                dest = self.store.thumb_file(url)
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_name(dest.name + ".tmp")
                tmp.write_bytes(data)
                tmp.replace(dest)
            except Exception:
                ok = False
            with self.thumb_lock:
                self.thumb_done += 1
                self.thumb_failed += not ok
                done, total, failed = self.thumb_done, self.thumb_total, self.thumb_failed
                if done >= total:
                    self.thumb_done = self.thumb_total = self.thumb_failed = 0
            if done % 80 == 0 or done >= total:
                self.emit("note", f"Thumbnails {done}/{total}" + (f" • {failed} failed" if failed else ""))

    # ------------------------------------------------------------------
    # Active-tab-only, paginated, background-threaded refresh!
    # ------------------------------------------------------------------
    def _build_refresh_payload(self, active_tab, chosen_source, search_text, site_filter, sort_spec, page, exclude_ids):
        """Runs on a background thread (or directly in sync tests)."""
        t0 = time.monotonic()
        n_albums, n_media = self.store.get_totals()
        tab_counts = self.store.get_tab_counts()
        active_labels, empty_labels = self.store.get_link_labels()
        sites = self.store.get_download_sites() if active_tab == "Downloads" else None

        entries = []
        total = 0
        page_albums = {}
        dl_groups = {}
        completed_groups = {}
        sort_col, sort_desc = sort_spec if sort_spec else (None, False)

        if active_tab in ("Albums", "Archive", "Failed"):
            rows, total = self.store.query_albums_page(
                tab=active_tab,
                source=chosen_source if active_tab in ("Albums", "Archive") else None,
                search=search_text,
                sort_col=sort_col,
                sort_desc=sort_desc,
                exclude_ids=exclude_ids if active_tab == "Albums" else None,
                page=page,
                page_size=PAGE_SIZE,
            )
            for a in rows:
                aid = a["id"]
                page_albums[aid] = a
                sn = site_name(a.get("url", ""))
                if active_tab == "Failed":
                    ferr = str(a.get("failed_error") or "")
                    fdet = f"[{sn}] {ferr[:90]}" if sn else ferr[:100]
                    entries.append((aid, (a["title"], fdet, "Failed", a["number"], a["added"]), ("failed",)))
                else:
                    detail = a.get("author") or aid
                    pc = a.get("page_count")
                    cc = a.get("chapter_count")
                    if isinstance(pc, int) and pc > 0:
                        detail += f" • {pc} photos"
                    elif isinstance(cc, int) and cc > 0:
                        detail += f" • {cc} ch"
                    if sn:
                        detail = f"[{sn}] {detail}" if detail else f"[{sn}]"
                    if a.get("tags"):
                        detail += f" • {a['tags']}"
                    entries.append((aid, (a["title"], detail, "Album", a["number"], a["added"]), ()))

        elif active_tab == "Completed photos":
            rows, total = self.store.query_completed_page(
                search=search_text,
                sort_col=sort_col,
                sort_desc=sort_desc,
                page=page,
                page_size=PAGE_SIZE,
            )
            for a in rows:
                aid = a["id"]
                gk = f"grp:{aid}:"
                have = a.get("chapters_done") or 0
                total_ch = max(a.get("chapter_count") or 0, have)
                st_code = a.get("comic_status") or "ready"
                if st_code == "downloading":
                    status, tag = "Downloading", ()
                elif st_code == "incomplete":
                    status, tag = "Incomplete", ("failed",)
                else:
                    status, tag = "Completed", ("done",)
                detail = f"{a.get('done_count') or 0} photos"
                ch_map = {}
                if have:
                    try:
                        ch_map = json.loads(a.get("chapters_json") or "{}")
                    except ValueError:
                        ch_map = {}
                    per = ", ".join(f"{c}: {n}" for c, n in sorted(ch_map.items()))
                    detail = f"{have}/{total_ch} chapters • {detail}" + (f" • {per}" if per else "")
                folder = self.store.photos_dir / _album_folder_name(aid, a.get("author"), a.get("title"))
                completed_groups[gk] = {
                    "album": aid,
                    "chapter": "",
                    "count": a.get("done_count") or 0,
                    "chapters": ch_map,
                    "cover": a.get("cover") or "",
                    "folder": folder,
                    "title": a.get("title") or aid,
                }
                entries.append((gk, (a.get("title") or aid, detail, status, a["number"], a["added"]), tag))

        elif active_tab == "Downloads":
            rows, total = self.store.query_downloads_page(
                site=site_filter,
                search=search_text,
                sort_col=sort_col,
                sort_desc=sort_desc,
                page=page,
                page_size=PAGE_SIZE,
            )
            for r in rows:
                aid = r["album_id"]
                ch = r["chapter"] or ""
                host = r["site"] or "unknown"
                gk = f"dl:{aid}:{ch}"
                counts = {
                    "running": r["running_cnt"] or 0,
                    "queued": r["queued_cnt"] or 0,
                    "paused": r["paused_cnt"] or 0,
                    "failed": r["failed_cnt"] or 0,
                }
                err = (r["last_error"] or "")[:70]
                dl_groups[gk] = {
                    "album": aid,
                    "chapter": ch,
                    "counts": counts,
                    "error": err,
                    "cover": r["cover"] or "",
                    "title": r["alb_title"] or aid,
                }
                title = f"{r['alb_title']} — {ch}" if ch else r["alb_title"]
                parts = []
                if counts["running"]:
                    parts.append(f"{counts['running']} active")
                if counts["queued"]:
                    parts.append(f"{counts['queued']} queued")
                if counts["paused"]:
                    parts.append(f"{counts['paused']} paused")
                if counts["failed"]:
                    parts.append(f"{counts['failed']} failed")
                detail = " • ".join(parts)
                if err:
                    detail += f" ({err})"
                if counts["running"]:
                    status, tag = "Running", ()
                elif counts["queued"]:
                    status, tag = "Queued", ()
                elif counts["paused"]:
                    status, tag = "Paused", ()
                else:
                    status, tag = "Failed", ("failed",)
                entries.append((gk, (f"[{host}] {title}", detail, status, r["alb_num"], r["alb_added"]), tag))

        return {
            "tab": active_tab,
            "page": page,
            "total": total,
            "entries": entries,
            "page_albums": page_albums,
            "dl_groups": dl_groups,
            "completed_groups": completed_groups,
            "n_albums": n_albums,
            "n_media": n_media,
            "tab_counts": tab_counts,
            "active_labels": active_labels,
            "empty_labels": empty_labels,
            "sites": sites,
            "cost": time.monotonic() - t0,
        }

    def _apply_refresh_payload(self, payload):
        self.last_refresh = time.monotonic()
        self._cost = payload["cost"]

        now_m = time.monotonic()
        if now_m - self._disk_at > 60.0:
            self._disk_at = now_m
            try:
                free_gb = shutil.disk_usage(self.store.root).free / (1024 ** 3)
                self._disk_free_txt = f" • {free_gb:.1f} GB free"
            except OSError:
                self._disk_free_txt = ""
        self.totals.set(f"{payload['n_albums']} albums • {payload['n_media']} photos{self._disk_free_txt}")

        active_labels = payload["active_labels"]
        empty_labels = payload["empty_labels"]
        prev_empty = self.empty_link_map.get(self.empty_link_var.get())
        self.empty_link_header = f"Empty links ({len(empty_labels)})"
        self.link_map = {"All links": None, **active_labels}
        self.link_box["values"] = list(self.link_map)
        if self.link_var.get() not in self.link_map:
            self.link_var.set("All links")
        self.empty_link_map = {self.empty_link_header: None, **empty_labels}
        self.empty_link_box["values"] = list(self.empty_link_map)
        if prev_empty is not None and prev_empty in empty_labels.values():
            self.empty_link_var.set(next(k for k, v in empty_labels.items() if v == prev_empty))
        else:
            self.empty_link_var.set(self.empty_link_header)

        if payload["sites"] is not None:
            self.site_box["values"] = ["All sites", *payload["sites"]]

        for name, cnt in payload["tab_counts"].items():
            if name in self.frames:
                self.tabs.tab(self.frames[name], text=f"{name} ({cnt})")

        tab = payload["tab"]
        if tab in self.trees:
            total = payload["total"]
            self._page_totals[tab] = total
            max_page = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            cur_page = min(payload["page"], max_page - 1)
            self._page[tab] = cur_page
            if tab in self._page_labels:
                self._page_labels[tab].set(f"Page {cur_page + 1} / {max_page}  ({total} items)")

            if tab in ("Albums", "Archive", "Failed"):
                self._page_albums[tab] = payload["page_albums"]
            elif tab == "Downloads":
                self._download_groups = payload["dl_groups"]
            elif tab == "Completed photos":
                self._completed_groups = payload["completed_groups"]

            self._apply_rows(tab, payload["entries"])
            if tab in self.grids:
                self.grids[tab].schedule()
            if tab == "Albums":
                vis_albs = list(payload["page_albums"].values())[:300]
                self.queue_thumbs([a.get("cover") for a in vis_albs])
                self._queue_counts([
                    a for a in vis_albs[:30]
                    if a.get("author") != "Category" and a.get("chapter_count") is None and a.get("page_count") is None
                ])

    def refresh(self):
        """Schedule an active-tab-only SQL query on a background thread (UI never blocks)."""
        active_tab = self._active_tab_name()
        if active_tab == "Activity":
            return
        self._refresh_token += 1
        token = self._refresh_token
        chosen = self.empty_link_map.get(self.empty_link_var.get()) or self.link_map.get(self.link_var.get())
        search_text = self.search.get()
        site_filter = self.site_var.get()
        sort_spec = self.sort.get(active_tab)
        page = self._page.get(active_tab, 0)
        exclude_ids = tuple(self.processing | self._optimistic_removed) if active_tab == "Albums" else tuple(self._optimistic_removed) if active_tab == "Archive" else ()

        def worker():
            try:
                payload = self._build_refresh_payload(
                    active_tab, chosen, search_text, site_filter, sort_spec, page, exclude_ids
                )
                self.emit("page_ready", token, payload)
            except Exception as exc:
                self.emit("error", str(exc))

        self.db_worker.submit(worker)

    def _on_active_link_selected(self):
        if self.link_map.get(self.link_var.get()) is not None:
            self.empty_link_var.set(self.empty_link_header)
        self._reset_page_and_refresh()

    def _on_empty_link_selected(self):
        if self.empty_link_map.get(self.empty_link_var.get()) is not None:
            self.link_var.set("All links")
        self._reset_page_and_refresh()

    def show_current_tab(self):
        self.refresh()

    def _apply_rows(self, name, entries):
        tree = self.trees[name][0]
        shown = self._shown.setdefault(name, {})
        order = [i for i, _, _ in entries]
        if self._order.get(name) == order and all(shown.get(i) == (v, t) for i, v, t in entries):
            return
        if len(entries) > 150 or len(shown) > 150:
            old_sel = list(tree.selection())
            old_children = list(tree.get_children())
            old_idx = old_children.index(old_sel[0]) if (old_sel and old_sel[0] in old_children) else 0
            existing = tree.get_children()
            if existing:
                tree.delete(*existing)
            shown.clear()
            for ident, vals, tags in entries:
                tree.insert("", "end", iid=ident, values=vals, tags=tags)
                shown[ident] = (vals, tags)
            self._order[name] = order
            if order:
                keep = [i for i in old_sel if i in shown]
                if keep:
                    tree.selection_set(keep)
                    tree.focus(keep[0])
                elif old_sel:
                    nxt = order[min(old_idx, len(order) - 1)]
                    tree.selection_set(nxt)
                    tree.focus(nxt)
                    tree.see(nxt)
                    if name in self.grids:
                        self.grids[name].anchor = nxt
            return
        wanted = set(order)
        for old in [i for i in shown if i not in wanted]:
            tree.delete(old)
            del shown[old]
        for ident, vals, tags in entries:
            if ident not in shown:
                tree.insert("", "end", iid=ident, values=vals, tags=tags)
            elif shown[ident] != (vals, tags):
                tree.item(ident, values=vals, tags=tags)
            shown[ident] = (vals, tags)
        if self._order.get(name) != order:
            for index, ident in enumerate(order):
                tree.move(ident, "", index)
            self._order[name] = order

    def inspect(self, name):
        ids = self.selected(name)
        if not ids:
            return
        _tree, label, pic = self.trees[name]
        ident = ids[0]
        local = None
        url = ""
        info_txt = ident
        if name in ("Albums", "Archive", "Failed"):
            obj = self._page_albums.get(name, {}).get(ident) or self.store.get_album(ident)
            if obj:
                pc = obj.get("page_count")
                cc = obj.get("chapter_count")
                pc_line = f"\nPhotos: {pc}" if (isinstance(pc, int) and pc > 0) else (f"\nChapters: {cc}" if (isinstance(cc, int) and cc > 0) else "")
                info_txt = (
                    obj.get("title", "") + "\n" + (obj.get("author") or "") + pc_line +
                    (f"\nTags: {obj['tags']}" if obj.get("tags") else "") +
                    (f"\nCharacters: {obj['characters']}" if obj.get("characters") else "")
                )
                url = obj.get("cover") or ""
        elif name == "Downloads":
            grp = self._download_groups.get(ident)
            if grp:
                c = grp["counts"]
                ch_line = f"\nChapter: {grp['chapter']}" if grp["chapter"] else ""
                err_line = f"\nLast error: {grp['error']}" if grp["error"] else ""
                info_txt = (
                    f"{grp['title']}{ch_line}\n"
                    f"Active: {c['running']} • Queued: {c['queued']} • Paused: {c['paused']} • Failed: {c['failed']}"
                    f"{err_line}"
                )
                url = grp.get("cover") or ""
        else:
            grp = self._completed_groups.get(ident)
            if grp:
                ch_line = f"\nChapter: {grp['chapter']}" if grp["chapter"] else ""
                info_txt = f"{grp['title']}{ch_line}\nDownloaded: {grp['count']} photos\nFolder: {grp['folder'].name}"
                url = grp.get("cover") or ""
                sample = self.store.get_sample_media_for_album(grp["album"])
                if sample:
                    local = self.store.photo_path(sample)
            else:
                obj = self.store.get_media(ident)
                info_txt = (obj or {}).get("title", ident)
                local = self.store.photo_path(obj) if obj else None

        label.configure(text=info_txt.strip())
        pic.configure(image="", text="Loading…")
        self.image_token += 1
        token = self.image_token
        if local and local.exists():
            try:
                self._show_image(name, token, local.read_bytes())
                return
            except OSError:
                pass
        if not url:
            pic.configure(image="", text="No preview")
            return
        if url in self.images:
            self._show_image(name, token, self.images[url])
            return
        tf = self.store.thumb_file(url)
        if tf.is_file():
            try:
                data = tf.read_bytes()
                with Image.open(io.BytesIO(data)) as chk:
                    chk.verify()
                self.images[url] = data
                self._show_image(name, token, data)
                return
            except Exception:
                tf.unlink(missing_ok=True)

        def fetch():
            try:
                data = fetch_bytes(url, timeout=15)
                with Image.open(io.BytesIO(data)) as chk:
                    chk.verify()
                tf.parent.mkdir(parents=True, exist_ok=True)
                tf.write_bytes(data)
                self.emit("image", name, token, url, data)
            except Exception as exc:
                self.emit("image", name, token, url, str(exc)[:60].encode("utf-8"))

        threading.Thread(target=fetch, daemon=True).start()

    def _show_image(self, name, token, data):
        if token != self.image_token:
            return
        pic = self.trees[name][2]
        try:
            im = Image.open(io.BytesIO(data))
            im.load()
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            im.thumbnail((275, 360))
            photo = ImageTk.PhotoImage(im)
            pic.configure(image=photo, text="")
            pic.image = photo
        except Exception:
            pic.configure(image="", text="Image unavailable")

    def open_local(self, name, folder=False):
        ids = self.selected(name)
        for ident in ids[:1]:
            grp = self._completed_groups.get(ident)
            if grp:
                target = grp["folder"]
                if target.exists():
                    os.startfile(target)
                continue
            m = self.store.get_media(ident)
            if m:
                path = self.store.photo_path(m)
                if path.exists():
                    os.startfile(path.parent if folder else path)

    def context(self, event, name):
        tree = self.trees[name][0]
        row = tree.identify_row(event.y) if event.widget is tree else ""
        if row and row not in tree.selection():
            tree.selection_set(row)
        menu = tk.Menu(self.root, tearoff=False)
        if name == "Albums":
            menu.add_command(label="Download album photos", command=lambda: self.approve_selected("Albums"))
            menu.add_command(label="Choose chapters…", command=lambda: self.choose_chapters("Albums"))
            menu.add_command(label="Add to archive", command=self.add_archive)
            menu.add_command(label="Remove from list", command=lambda: self.remove("Albums"))
        elif name == "Archive":
            menu.add_command(label="Download photos", command=lambda: self.approve_selected("Archive"))
            menu.add_command(label="Choose chapters…", command=lambda: self.choose_chapters("Archive"))
            menu.add_command(label="Restore to Albums", command=self.restore)
            menu.add_command(label="Remove from list", command=lambda: self.remove("Archive"))
        elif name == "Failed":
            menu.add_command(label="Retry selected", command=lambda: self.retry_failed_albums(False))
            menu.add_command(label="Retry all", command=lambda: self.retry_failed_albums(True))
            menu.add_command(label="Move to Albums", command=self.failed_to_albums)
            menu.add_command(label="Mark as finished", command=lambda: self.mark_finished("Failed"))
            menu.add_command(label="Add to archive", command=self.failed_to_archive)
            menu.add_command(label="Open in browser", command=lambda: self.open_in_browser("Failed"))
            menu.add_command(label="Delete & never download", command=self.delete_and_block_failed)
        elif name == "Downloads":
            menu.add_command(label="Retry failed", command=self.retry_failed)
            menu.add_command(label="Mark as finished", command=lambda: self.mark_finished("Downloads"))
            menu.add_command(label="Download first", command=lambda: self.reorder_download("top"))
            menu.add_command(label="Move up", command=lambda: self.reorder_download("up"))
            menu.add_command(label="Move down", command=lambda: self.reorder_download("down"))
            menu.add_command(label="Cancel selected", command=self.cancel_jobs)
            menu.add_command(label="Delete & never download", command=self.delete_and_block_downloads)
        else:
            menu.add_command(label="Open file", command=lambda: self.open_local(name))
            if name == "Completed photos":
                menu.add_command(label="Mark as finished", command=lambda: self.mark_finished(name))
            menu.add_command(label="Open folder", command=lambda: self.open_local(name, True))
            menu.add_command(label="Hide from list", command=lambda: self.remove(name))
            menu.add_command(label="Delete & never download", command=self.delete_and_block_completed)
        menu.add_separator()
        menu.add_command(label="Select all", command=lambda: self.select_all(name))
        menu.add_command(label="Copy name", command=lambda: self.copy_names(name))
        menu.tk_popup(event.x_root, event.y_root)

    def search_later(self):
        if self.search_job:
            self.root.after_cancel(self.search_job)
        self.search_job = self.root.after(250, self._reset_page_and_refresh)

    def sort_by(self, name, col):
        old = self.sort.get(name)
        self.sort[name] = (col, bool(old and old[0] == col and not old[1]))
        self._page[name] = 0
        self.refresh()

    def selected(self, name):
        return list(self.trees[name][0].selection())

    def select_all(self, name):
        tree = self.trees[name][0]
        tree.selection_set(tree.get_children())

    def copy_names(self, name):
        tree = self.trees[name][0]
        names = [str(tree.item(i, "values")[0]) for i in tree.selection()]
        if names:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(names))

    def export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            rows = self.store.get_all_albums_for_export()
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                out = csv.writer(f)
                out.writerow(["Number", "Title", "Author", "Tags", "Characters", "Added", "Archived", "URL"])
                for a in rows:
                    out.writerow([
                        a["number"], a["title"], a["author"],
                        a["tags"], a["characters"],
                        a["added"], bool(a["archived"]), a["url"],
                    ])
            self.status.set("CSV exported")
        except OSError as exc:
            messagebox.showerror("Export", str(exc))

    def change_library(self):
        if self.collections or self.engine.active:
            messagebox.showinfo("Library", "Stop collection and pause downloads first.")
            return
        path = filedialog.askdirectory(title="Choose download folder", initialdir=str(self.store.root))
        if path and Path(path).resolve() != self.store.root:
            dst = Path(path)
            dst.mkdir(parents=True, exist_ok=True)
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            CONFIG.write_text(str(dst), encoding="utf-8")
            self.close()
            subprocess.Popen([sys.executable, str(Path(__file__).resolve())])

    def poll(self):
        self.root.after(200, self.poll)
        refresh = False
        try:
            while True:
                e = self.events.get_nowait()
                if e[0] == "page_ready":
                    _, token, payload = e
                    if token == self._refresh_token:
                        self._apply_refresh_payload(payload)
                elif e[0] == "refresh":
                    refresh = True
                elif e[0] == "note":
                    self.status.set(e[1])
                    if e[1].startswith("Thumbnails"):
                        cur = self._active_tab_name()
                        if cur in self.grids:
                            self.grids[cur].schedule()
                elif e[0] == "collect":
                    q_txt = f" • {len(self.collect_queue)} link(s) waiting" if self.collect_queue else ""
                    new_n = e[3] if len(e) > 3 else e[2]
                    self.status.set(f"Collected {e[1]} pages • +{new_n} new ({e[2]} on page){q_txt}")
                    refresh = True
                elif e[0] == "chapters_dialog":
                    self._open_chapters_dialog(e[1], e[2], e[3], e[4])
                elif e[0] == "download_failed":
                    _, f_id, f_title, f_err = e
                    self.archive.pop(f_id, None)
                    self.processing.discard(f_id)
                    self.save_archive()
                    self.store.set_album_failed(f_id, f_err)
                    self._append_log(f"Moved to Failed tab: {f_title} — {f_err[:120]}")
                    refresh = True
                elif e[0] == "photos_queued":
                    self.status.set(f"Queued {e[1]} photo(s) ({self.parallel_var.get()}x parallel)")
                    refresh = True
                elif e[0] == "error":
                    self.errors.append(e[1])
                elif e[0] == "task_done":
                    if e[1] == "collect":
                        finished = e[2][0]
                        self.collections.pop(finished, None)
                        if self.collect_current == finished:
                            self.collect_current = None
                        refresh = True
                        if self.collect_paused:
                            rec = self.store.get_collection(finished)
                            has_pending = bool(rec and rec.get("pending"))
                            if has_pending and finished not in self.collect_queue:
                                self.collect_queue.insert(0, finished)
                            self.status.set(f"Paused • {len(self.collect_queue)} link(s) queued")
                        elif self.collect_queue and not self.collections:
                            nxt = self.collect_queue.pop(0)
                            self.start_collection(nxt)
                        self._refresh_queue_view()
                    elif e[1] == "download_albums":
                        self.processing.difference_update(e[2][0])
                        refresh = True
                elif e[0] == "image":
                    _, name, token, url, data = e
                    if data and len(data) >= 100:
                        if len(self.images) > 80:
                            self.images.clear()
                        self.images[url] = data
                        self._show_image(name, token, data)
                    elif token == self.image_token:
                        msg = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else ""
                        self.trees[name][2].configure(image="", text=f"Unavailable ({msg})" if msg else "Unavailable")
        except queue.Empty:
            pass
        if self.errors and not self.error_open:
            batch, self.errors = self.errors, []
            self.status.set(batch[-1][:160])
            self.error_open = True
            try:
                messagebox.showerror("Comics Studio", "\n".join(batch[:5]))
            finally:
                self.error_open = False
        if refresh:
            self.pending_refresh = True
        if self.pending_refresh and time.monotonic() - self.last_refresh > (60.0 if getattr(self, "saving", False) else max(2.0, 10 * getattr(self, "_cost", 0))):
            self.pending_refresh = False
            self.refresh()

    def close(self):
        for cancel in self.collections.values():
            cancel.set()
        self.album_actions.shutdown(wait=True)
        self.db_worker.shutdown(wait=False, cancel_futures=True)
        self.engine.close()
        self.store.close()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()