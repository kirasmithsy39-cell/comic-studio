"""Window showing which comics finished downloading (uses precomputed SQL counters)."""
import tkinter as tk
import threading
from tkinter import messagebox

from storage import _album_folder_name


def classify_from_store(store):
    rows = store.get_comic_status_rows()
    ready, busy, missing = [], [], []
    for r in rows:
        name = _album_folder_name(r["id"], r.get("author"), r.get("title"))
        done = r.get("done_count") or 0
        total_pages = r.get("media_total") or 0
        have_ch = r.get("chapters_done") or 0
        total_ch = r.get("chapter_count") or 0
        info = f"{name}   ({done}/{total_pages} pages, {have_ch}/{max(total_ch, have_ch)} chapters)"
        st = r.get("comic_status")
        if st == "downloading":
            busy.append(info)
        elif st == "incomplete":
            missing.append(info)
        elif st == "ready":
            ready.append(info)
    return ready, busy, missing


def show_status(app):
    win = tk.Toplevel(app.root)
    win.title("Comic status")
    win.geometry("700x550")
    box = tk.Text(win, wrap="word", font=("Segoe UI", 10))

    def render(ready, busy, missing):
        if not win.winfo_exists():
            return
        box.config(state="normal")
        box.delete("1.0", "end")
        for title, rows in (
            ("READY - safe to move", ready),
            ("STILL DOWNLOADING - leave", busy),
            ("INCOMPLETE - failed or missing", missing),
        ):
            box.insert("end", "\n".join([f"=== {title} ({len(rows)}) ===", *sorted(rows)]) + "\n\n")
        box.config(state="disabled")

    def refresh():
        def work():
            res = classify_from_store(app.store)
            win.after(0, lambda: render(*res))
        threading.Thread(target=work, daemon=True).start()

    tk.Button(win, text="Refresh", command=refresh).pack(anchor="w", padx=6, pady=6)
    box.pack(fill="both", expand=True)
    refresh()


def finished_folders(app):
    """Folders where every comic using that folder name is fully downloaded."""
    states = {}
    for r in app.store.get_comic_status_rows():
        name = _album_folder_name(r["id"], r.get("author"), r.get("title"))
        ok = r.get("comic_status") == "ready" and r["id"] not in app.processing
        states[name] = states.get(name, True) and ok
    out = []
    for name, ok in states.items():
        src = app.store.photos_dir / name
        if ok and name and src.is_dir() and not any(src.rglob("*.part")):
            out.append(src)
    return sorted(out)


def move_finished(app):
    target = app.store.root / "Finished"

    def ask(folders):
        if not folders:
            messagebox.showinfo("Move finished", "No finished comics to move.")
        elif messagebox.askyesno("Move finished", f"Move {len(folders)} finished comic(s) to\n{target}?"):
            threading.Thread(target=move, args=(folders,), daemon=True).start()

    def move(folders):
        target.mkdir(exist_ok=True)
        moved, skipped = 0, 0
        for src in folders:
            dest = target / src.name
            try:
                if dest.exists():
                    skipped += 1
                    continue
                src.rename(dest)
                moved += 1
            except OSError:
                skipped += 1
        app.root.after(0, done, moved, skipped)

    def done(moved, skipped):
        app.store.invalidate_file_index()
        app.rescan_folder_async()
        messagebox.showinfo("Move finished", f"Moved: {moved}\nSkipped (already there or in use): {skipped}\n{target}")

    def work():
        folders = finished_folders(app)
        app.root.after(0, ask, folders)

    threading.Thread(target=work, daemon=True).start()


def clear_archive_thumbs(app):
    """Delete thumbnails that only archived or deleted albums used."""
    if not messagebox.askyesno("Thumbnails", "Delete the thumbnails of archived and deleted albums?"):
        return

    def work():
        db = app.store._get_conn()
        keep = set()
        for sql in (
            "SELECT cover FROM albums WHERE skipped=0 AND (archived=0 OR done_count>0)",
            "SELECT poster FROM media WHERE skipped=0",
            "SELECT source FROM media WHERE skipped=0",
        ):
            keep.update(app.store.thumb_file(r[0]).name for r in db.execute(sql) if r[0])
        count, size = 0, 0
        for path in app.store.thumb_dir.glob("*.img"):
            if path.name in keep:
                continue
            try:
                bytes_ = path.stat().st_size
                path.unlink()
                count, size = count + 1, size + bytes_
            except OSError:
                pass
        text = f"Deleted {count} thumbnail(s), freed {size / 1048576:.1f} MB"
        app.root.after(0, messagebox.showinfo, "Thumbnails", text)

    threading.Thread(target=work, daemon=True).start()
