import tkinter as tk
from tkinter import ttk
from PIL import Image, ImageTk


class AlbumGrid(tk.Canvas):
    def __init__(self, parent, app, name, tree):
        super().__init__(parent, bg="#18212f", highlightthickness=0, takefocus=1)
        self.app, self.name, self.tree = app, name, tree
        self.photos, self.job, self.anchor, self.follow = {}, None, None, False
        self.cols, self.cw, self.ch = 3, 260, 320
        bar = ttk.Scrollbar(parent, orient="vertical", command=self.scroll)
        bar.pack(side="right", fill="y")
        self.pack(side="left", fill="both", expand=True)
        self.configure(yscrollcommand=bar.set, yscrollincrement=40)
        self.bind("<Configure>", lambda e: self.schedule())
        self.bind("<Button-1>", self.click)
        self.bind("<Control-Button-1>", lambda e: self.click(e, "toggle"))
        self.bind("<Shift-Button-1>", lambda e: self.click(e, "range"))
        self.bind("<Double-1>", lambda e: self.index_at(e) is not None and app.approve_selected(name))
        self.bind("<Button-3>", self.menu)
        self.bind("<MouseWheel>", lambda e: self.scroll("scroll", -3 if e.delta > 0 else 3, "units"))
        self.bind("<Button-4>", lambda e: self.scroll("scroll", -3, "units"))
        self.bind("<Button-5>", lambda e: self.scroll("scroll", 3, "units"))
        self.bind("<Delete>", lambda e: app.remove(name))
        self.bind("<Control-a>", lambda e: app.select_all(name))
        if name == "Albums":
            for key in ("<Return>", "<KP_Enter>"):
                self.bind(key, self.enter)
        tree.bind("<<TreeviewSelect>>", lambda e: self.schedule(), add="+")

    def enter(self, _event):
        self.follow = True
        return self.app._album_enter_next()

    def scroll(self, *args):
        self.yview(*args)
        self.schedule()

    def schedule(self):
        if not self.job:
            self.job = self.after(15, self.draw)

    def draw(self):
        self.job = None
        width, height = max(self.winfo_width(), 200), max(self.winfo_height(), 200)
        ids = self.tree.get_children()
        self.cols = max(1, min(4, width // 240))
        self.cw = width // self.cols
        self.ch = int(self.cw * 1.18) + 46
        rows = (len(ids) + self.cols - 1) // self.cols
        total = max(rows * self.ch, height)
        top = max(0, self.canvasy(0))
        self.configure(scrollregion=(0, 0, width, total))
        sel_tuple = self.tree.selection()
        selected = set(sel_tuple)
        if self.follow and sel_tuple and sel_tuple[0] in ids:
            y = ids.index(sel_tuple[0]) // self.cols * self.ch
            if y < top:
                top = y
            elif y + self.ch > top + height:
                top = y + self.ch - height
        self.follow = False
        self.delete("all")
        self.yview_moveto(min(top, max(0, total - height)) / total)
        row_meta = self.app._page_albums.get(self.name, {})
        first = max(0, int(self.canvasy(0)) // self.ch)
        last = int(self.canvasy(0) + height) // self.ch + 1
        iw, ih = self.cw - 16, self.ch - 54
        shown = {}
        for i in range(first * self.cols, min(len(ids), last * self.cols)):
            iid = ids[i]
            x, y = i % self.cols * self.cw, i // self.cols * self.ch
            chosen = iid in selected
            self.create_rectangle(
                x + 3, y + 3, x + self.cw - 3, y + self.ch - 3, width=2,
                fill="#246c76" if chosen else "#202938",
                outline="#5eead4" if chosen else "#303d50",
            )
            alb_obj = row_meta.get(iid, {})
            url = alb_obj.get("cover")
            photo = self.photo(url, iw, ih, shown) if url else None
            if photo:
                self.create_image(x + self.cw // 2, y + 8 + ih // 2, image=photo)
            else:
                self.create_text(x + self.cw // 2, y + 8 + ih // 2, text="No image", fill="#94a3b8")
            title = str(alb_obj.get("title") or iid)
            pc = alb_obj.get("page_count")
            cc = alb_obj.get("chapter_count")
            if isinstance(pc, int) and pc > 0:
                title = f"{title} ({pc})"
            elif isinstance(cc, int) and cc > 0:
                title = f"{title} ({cc} ch)"
            limit = max(12, iw // 8)
            if len(title) > limit:
                title = title[:limit - 1] + "…"
            self.create_text(x + self.cw // 2, y + ih + 26, text=title, fill="#e6edf7")
        for key, value in shown.items():
            self.photos.pop(key, None)
            self.photos[key] = value
        while len(self.photos) > 160:
            del self.photos[next(iter(self.photos))]

    def photo(self, url, w, h, shown):
        key = (url, w, h)
        photo = self.photos.get(key)
        if not photo:
            path = self.app.store.thumb_file(url)
            if not path.is_file():
                return None
            try:
                with Image.open(path) as im:
                    im.draft("RGB", (w, h))
                    im_rgb = im.convert("RGB")
                    im_rgb.thumbnail((w, h), Image.Resampling.BILINEAR)
                    photo = ImageTk.PhotoImage(im_rgb)
            except Exception:
                return None
        shown[key] = photo
        return photo

    def index_at(self, event):
        col = event.x // self.cw
        i = int(self.canvasy(event.y)) // self.ch * self.cols + col
        return i if col < self.cols and 0 <= i < len(self.tree.get_children()) else None

    def click(self, event, mode="one"):
        self.focus_set()
        i = self.index_at(event)
        if i is None:
            return
        ids = self.tree.get_children()
        if mode == "toggle":
            self.tree.selection_toggle(ids[i])
        elif mode == "range" and self.anchor in ids:
            a = ids.index(self.anchor)
            self.tree.selection_set(ids[min(a, i):max(a, i) + 1])
            return
        else:
            self.tree.selection_set(ids[i])
        self.anchor = ids[i]

    def menu(self, event):
        self.focus_set()
        i = self.index_at(event)
        if i is not None:
            iid = self.tree.get_children()[i]
            if iid not in self.tree.selection():
                self.tree.selection_set(iid)
        self.app.context(event, self.name)
