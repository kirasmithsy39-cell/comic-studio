"""Optimized SQLite relational storage layer for allporncomic_studio.

Replaces the single legacy `kv(section, key, value)` JSON blob table with
normalized tables (`albums`, `media`, `jobs`, `collections`, `hashes`,
`tombstones`, `schema_meta`), targeted indexes, precomputed album counters,
tracked file paths/status (no periodic full-folder os.walk), and automatic
backup + verified migration.
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

SCHEMA_VERSION = "2"


def _clean_name(value, limit=60):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", str(value or "")).strip(" .")
    text = re.sub(r"\s+", " ", text)
    return text[:limit].strip(" .")


def _extract_host(url):
    return (urlsplit((url or "").strip()).netloc or "").removeprefix("www.").lower()


def _album_folder_name(album_id, author, title):
    a = _clean_name(author, 28)
    t = _clean_name(title, 60)
    if a and a.lower() != "category" and t:
        return f"{a} - {t}"
    return t or _clean_name(album_id, 48) or "album"


def _photo_ext(source_url):
    ext = Path((source_url or "").split("?", 1)[0]).suffix.lower()
    return ext if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif") else ".jpg"


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.thumb_dir = self.root / "thumbnails"
        self.photos_dir = self.root / "photos"
        self.file = self.root / "library.db"
        self.lock = threading.RLock()
        self._dirty = False
        self._last_save = 0.0
        self._file_idx = None
        self._file_idx_at = 0.0
        self._tagged = {}
        self.backup_path = None
        self.migration_report = None

        # Thread-local SQLite connections (WAL mode allows concurrent readers + serialized writer)
        self._local = threading.local()
        self._conns = []
        self._conns_lock = threading.Lock()

        self._init_db()
        self._startup_maintenance()

    # ------------------------------------------------------------------
    # Connection & schema management
    # ------------------------------------------------------------------
    def _get_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.file, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("PRAGMA cache_size=-32000")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
            with self._conns_lock:
                self._conns.append(conn)
        return conn

    def close(self):
        with self._conns_lock:
            for conn in self._conns:
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()
        self._local = threading.local()

    def _keep_damaged(self, path):
        path.replace(path.with_name(f"{path.stem}.corrupt-{int(time.time())}{path.suffix}"))

    def _create_schema(self, db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS schema_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS albums (
                id             TEXT PRIMARY KEY,
                url            TEXT NOT NULL DEFAULT '',
                site           TEXT NOT NULL DEFAULT '',
                title          TEXT NOT NULL DEFAULT '',
                author         TEXT NOT NULL DEFAULT '',
                cover          TEXT NOT NULL DEFAULT '',
                tags           TEXT NOT NULL DEFAULT '',
                characters     TEXT NOT NULL DEFAULT '',
                source         TEXT NOT NULL DEFAULT '',
                page_count     INTEGER,
                chapter_count  INTEGER,
                number         INTEGER NOT NULL DEFAULT 0,
                added          TEXT NOT NULL DEFAULT '',
                archived       INTEGER NOT NULL DEFAULT 0,
                skipped        INTEGER NOT NULL DEFAULT 0,
                failed_error   TEXT,
                media_total    INTEGER NOT NULL DEFAULT 0,
                done_count     INTEGER NOT NULL DEFAULT 0,
                queued_count   INTEGER NOT NULL DEFAULT 0,
                running_count  INTEGER NOT NULL DEFAULT 0,
                paused_count   INTEGER NOT NULL DEFAULT 0,
                failed_count   INTEGER NOT NULL DEFAULT 0,
                cancelled_count INTEGER NOT NULL DEFAULT 0,
                chapters_done  INTEGER NOT NULL DEFAULT 0,
                chapters_json  TEXT NOT NULL DEFAULT '{}',
                comic_status   TEXT NOT NULL DEFAULT 'idle',
                extra_json     TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_albums_tab_num
                ON albums(skipped, archived, failed_error, number DESC);
            CREATE INDEX IF NOT EXISTS idx_albums_source
                ON albums(source);
            CREATE INDEX IF NOT EXISTS idx_albums_title
                ON albums(title COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_albums_added
                ON albums(added);
            CREATE INDEX IF NOT EXISTS idx_albums_status
                ON albums(comic_status);
            CREATE INDEX IF NOT EXISTS idx_albums_site
                ON albums(site);

            CREATE TABLE IF NOT EXISTS media (
                id          TEXT PRIMARY KEY,
                album_id    TEXT NOT NULL,
                title       TEXT NOT NULL DEFAULT '',
                chapter     TEXT NOT NULL DEFAULT '',
                page        INTEGER NOT NULL DEFAULT 0,
                source      TEXT NOT NULL DEFAULT '',
                poster      TEXT NOT NULL DEFAULT '',
                resolve     INTEGER NOT NULL DEFAULT 0,
                skipped     INTEGER NOT NULL DEFAULT 0,
                got         INTEGER NOT NULL DEFAULT 0,
                local_path  TEXT,
                file_status TEXT NOT NULL DEFAULT 'unknown',
                extra_json  TEXT NOT NULL DEFAULT '{}'
            );

            CREATE INDEX IF NOT EXISTS idx_media_album
                ON media(album_id);
            CREATE INDEX IF NOT EXISTS idx_media_album_chapter
                ON media(album_id, chapter);
            CREATE INDEX IF NOT EXISTS idx_media_file_status
                ON media(file_status);
            CREATE INDEX IF NOT EXISTS idx_media_skipped_got
                ON media(skipped, got);

            CREATE TABLE IF NOT EXISTS jobs (
                key        TEXT PRIMARY KEY,
                media_id   TEXT NOT NULL,
                album_id   TEXT NOT NULL DEFAULT '',
                chapter    TEXT NOT NULL DEFAULT '',
                site       TEXT NOT NULL DEFAULT '',
                kind       TEXT NOT NULL DEFAULT 'photo',
                state      TEXT NOT NULL DEFAULT 'queued',
                done       INTEGER NOT NULL DEFAULT 0,
                total      INTEGER NOT NULL DEFAULT 0,
                error      TEXT NOT NULL DEFAULT '',
                priority   INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_state_prio
                ON jobs(state, priority);
            CREATE INDEX IF NOT EXISTS idx_jobs_media_id
                ON jobs(media_id);
            CREATE INDEX IF NOT EXISTS idx_jobs_group
                ON jobs(album_id, chapter);
            CREATE INDEX IF NOT EXISTS idx_jobs_site_state
                ON jobs(site, state);

            CREATE TABLE IF NOT EXISTS collections (
                url              TEXT PRIMARY KEY,
                pending_json     TEXT NOT NULL DEFAULT '[]',
                done_json        TEXT NOT NULL DEFAULT '[]',
                active           INTEGER NOT NULL DEFAULT 0,
                skip             INTEGER NOT NULL DEFAULT 0,
                last_checked     TEXT NOT NULL DEFAULT '',
                last_checked_ts  REAL NOT NULL DEFAULT 0,
                last_newest_id   TEXT NOT NULL DEFAULT '',
                last_newest_date TEXT NOT NULL DEFAULT '',
                extra_json       TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS hashes (
                source_key TEXT PRIMARY KEY,
                media_id   TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tombstones (
                kind    TEXT NOT NULL,
                item_id TEXT NOT NULL,
                PRIMARY KEY (kind, item_id)
            );
        """)

    def _init_db(self):
        try:
            db = self._get_conn()
            tables = {
                r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "schema_meta" in tables:
                row = db.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()
                if row and row[0] == SCHEMA_VERSION:
                    return
            self._create_schema(db)
            if "kv" in tables:
                self._migrate_from_kv(db)
            else:
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                        (SCHEMA_VERSION,),
                    )
        except sqlite3.OperationalError:
            raise
        except (sqlite3.DatabaseError, ValueError):
            self.close()
            if self.file.exists():
                self._keep_damaged(self.file)
            db = self._get_conn()
            self._create_schema(db)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                    (SCHEMA_VERSION,),
                )

    def _backup_db(self):
        if not self.file.exists():
            return None
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = self.file.with_name(f"{self.file.name}.backup-{ts}")
        # Ensure unique filename if called twice within the same second
        n = 1
        while backup.exists():
            backup = self.file.with_name(f"{self.file.name}.backup-{ts}-{n}")
            n += 1
        shutil.copy2(self.file, backup)
        return backup

    def _migrate_from_kv(self, db):
        """Migrate legacy `kv(section, key, value)` to normalized tables with backup & count verification."""
        self.backup_path = self._backup_db()

        # Load legacy data
        kv_counts = {}
        sections = {}
        for section, key, value in db.execute("SELECT section, key, value FROM kv ORDER BY rowid"):
            kv_counts[section] = kv_counts.get(section, 0) + 1
            sections.setdefault(section, {})[key] = json.loads(value)

        albums_kv = sections.get("albums", {})
        media_kv = sections.get("media", {})
        jobs_kv = sections.get("jobs", {})
        meta_kv = sections.get("meta", {})
        skipped_kv = sections.get("skipped", {})
        skipped_albums_kv = sections.get("skipped_albums", {})
        got_kv = sections.get("got", {})
        hashes_kv = sections.get("hashes", {})
        failed_albums_kv = sections.get("failed_albums", {})
        collections_kv = sections.get("collections", {})

        # Optional archive.json / hidden.json
        archive_map = {}
        arch_file = self.root / "archive.json"
        if arch_file.exists():
            try:
                archive_map = json.loads(arch_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                archive_map = {}
        hidden_set = set()
        hid_file = self.root / "hidden.json"
        if hid_file.exists():
            try:
                hidden_set = set(json.loads(hid_file.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                hidden_set = set()

        # Precompute legacy meta numbers
        max_num = max((x.get("number", 0) for x in meta_kv.values() if isinstance(x, dict)), default=0)
        today_iso = date.today().isoformat()

        known_alb_keys = {"id", "url", "title", "author", "cover", "tags", "characters", "source", "page_count", "chapter_count"}
        album_rows = []
        album_sites = {}
        for aid, a in albums_kv.items():
            if not isinstance(a, dict):
                continue
            m = meta_kv.get(aid) or {}
            num = m.get("number")
            if not num:
                max_num += 1
                num = max_num
            added = m.get("added") or today_iso
            url = a.get("url") or ""
            site = _extract_host(url)
            album_sites[aid] = site
            extra = {k: v for k, v in a.items() if k not in known_alb_keys}
            pc = a.get("page_count")
            cc = a.get("chapter_count")
            album_rows.append((
                aid,
                url,
                site,
                str(a.get("title") or aid),
                str(a.get("author") or ""),
                str(a.get("cover") or ""),
                str(a.get("tags") or ""),
                str(a.get("characters") or ""),
                str(a.get("source") or ""),
                int(pc) if isinstance(pc, int) else None,
                int(cc) if isinstance(cc, int) else None,
                int(num),
                str(added),
                1 if archive_map.get(aid) else 0,
                1 if skipped_albums_kv.get(aid) else 0,
                str(failed_albums_kv[aid])[:200] if aid in failed_albums_kv else None,
                json.dumps(extra, ensure_ascii=False, separators=(",", ":")) if extra else "{}",
            ))

        # Determine got/skipped sets (including legacy rules)
        got_ids = set(got_kv.keys())
        skipped_ids = set(skipped_kv.keys())
        for j in jobs_kv.values():
            if not isinstance(j, dict):
                continue
            st = j.get("state")
            jid = j.get("id", "")
            if st == "done" and jid:
                got_ids.add(jid)
            elif st == "cancelled" and jid:
                skipped_ids.add(jid)
        for mid in hashes_kv.values():
            if mid:
                got_ids.add(str(mid))

        known_media_keys = {"id", "album", "title", "chapter", "page", "source", "poster", "resolve"}
        media_rows = []
        media_info = {}
        for mid, m in media_kv.items():
            if not isinstance(m, dict):
                continue
            aid = m.get("album") or ""
            ch = (m.get("chapter") or "").strip()
            src = m.get("source") or ""
            media_info[mid] = (aid, ch)
            extra = {k: v for k, v in m.items() if k not in known_media_keys}
            media_rows.append((
                mid,
                aid,
                str(m.get("title") or ""),
                ch,
                int(m.get("page") or 0),
                src,
                str(m.get("poster") or ""),
                1 if m.get("resolve") else 0,
                1 if mid in skipped_ids else 0,
                1 if mid in got_ids else 0,
                None,
                "unknown",
                json.dumps(extra, ensure_ascii=False, separators=(",", ":")) if extra else "{}",
            ))

        job_rows = []
        now_ts = time.time()
        for prio, (jkey, j) in enumerate(jobs_kv.items()):
            if not isinstance(j, dict):
                continue
            mid = j.get("id") or ""
            st = j.get("state") or "queued"
            if st in ("running", "pausing"):
                st = "queued"
            aid, ch = media_info.get(mid, ("", ""))
            site = album_sites.get(aid, "")
            job_rows.append((
                jkey,
                mid,
                aid,
                ch,
                site,
                j.get("kind") or "photo",
                st,
                int(j.get("done") or 0),
                int(j.get("total") or 0),
                str(j.get("error") or ""),
                prio,
                now_ts,
            ))

        known_col_keys = {"pending", "done", "active", "skip", "last_checked", "last_checked_ts", "last_newest_id", "last_newest_date"}
        col_rows = []
        for curl, rec in collections_kv.items():
            if not isinstance(rec, dict):
                continue
            extra = {k: v for k, v in rec.items() if k not in known_col_keys}
            col_rows.append((
                curl,
                json.dumps(rec.get("pending") or [], ensure_ascii=False, separators=(",", ":")),
                json.dumps(rec.get("done") or [], ensure_ascii=False, separators=(",", ":")),
                0,  # clear stale active flag on startup
                1 if rec.get("skip") else 0,
                str(rec.get("last_checked") or ""),
                float(rec.get("last_checked_ts") or 0),
                str(rec.get("last_newest_id") or ""),
                str(rec.get("last_newest_date") or ""),
                json.dumps(extra, ensure_ascii=False, separators=(",", ":")) if extra else "{}",
            ))

        hash_rows = [(str(k), str(v)) for k, v in hashes_kv.items()]
        tomb_rows = (
            [("got", str(x)) for x in got_ids]
            + [("skipped", str(x)) for x in skipped_ids]
            + [("skipped_album", str(x)) for x in skipped_albums_kv.keys()]
            + [("hidden", str(x)) for x in hidden_set]
        )

        # Write everything in a single atomic transaction
        with db:
            db.execute("DELETE FROM albums")
            db.execute("DELETE FROM media")
            db.execute("DELETE FROM jobs")
            db.execute("DELETE FROM collections")
            db.execute("DELETE FROM hashes")
            db.execute("DELETE FROM tombstones")

            db.executemany(
                """INSERT INTO albums (
                    id, url, site, title, author, cover, tags, characters, source,
                    page_count, chapter_count, number, added, archived, skipped,
                    failed_error, extra_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                album_rows,
            )
            db.executemany(
                """INSERT INTO media (
                    id, album_id, title, chapter, page, source, poster, resolve,
                    skipped, got, local_path, file_status, extra_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                media_rows,
            )
            db.executemany(
                """INSERT INTO jobs (
                    key, media_id, album_id, chapter, site, kind, state, done,
                    total, error, priority, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                job_rows,
            )
            db.executemany(
                """INSERT INTO collections (
                    url, pending_json, done_json, active, skip, last_checked,
                    last_checked_ts, last_newest_id, last_newest_date, extra_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                col_rows,
            )
            db.executemany("INSERT OR REPLACE INTO hashes(source_key, media_id) VALUES (?,?)", hash_rows)
            db.executemany("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES (?,?)", tomb_rows)

            # Verify migrated counts match legacy kv counts
            new_counts = {
                "albums": db.execute("SELECT COUNT(*) FROM albums").fetchone()[0],
                "media": db.execute("SELECT COUNT(*) FROM media").fetchone()[0],
                "jobs": db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "collections": db.execute("SELECT COUNT(*) FROM collections").fetchone()[0],
                "hashes": db.execute("SELECT COUNT(*) FROM hashes").fetchone()[0],
            }
            for sec in ("albums", "media", "jobs", "collections", "hashes"):
                expected = kv_counts.get(sec, 0)
                actual = new_counts[sec]
                if actual != expected:
                    raise RuntimeError(
                        f"Migration count mismatch in '{sec}': expected {expected}, got {actual}. "
                        f"Backup preserved at {self.backup_path}"
                    )

            # Precompute all album counters inside the same transaction
            self._recompute_all_counters(db)

            # Rename legacy table so it's kept safely but never re-migrated
            db.execute("ALTER TABLE kv RENAME TO kv_legacy")
            db.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )

        self.migration_report = {
            "backup": str(self.backup_path) if self.backup_path else None,
            "before_counts": {k: kv_counts.get(k, 0) for k in ("albums", "media", "jobs", "collections", "hashes")},
            "after_counts": new_counts,
        }

    def _startup_maintenance(self):
        with self.lock:
            db = self._get_conn()
            # Reset interrupted running/pausing jobs back to queued
            cur = db.execute(
                "SELECT DISTINCT album_id FROM jobs WHERE state IN ('running', 'pausing') AND album_id != ''"
            )
            affected = [r[0] for r in cur.fetchall()]
            if affected:
                with db:
                    db.execute(
                        "UPDATE jobs SET state='queued', updated_at=? WHERE state IN ('running', 'pausing')",
                        (time.time(),),
                    )
                    self._recompute_counters_for(db, affected)
            # Clear stale active collection flags
            with db:
                db.execute("UPDATE collections SET active=0 WHERE active!=0")

    # ------------------------------------------------------------------
    # Precomputed comic counters
    # ------------------------------------------------------------------
    def _recompute_all_counters(self, db):
        db.execute("""
            UPDATE albums SET
                media_total=0, done_count=0, queued_count=0, running_count=0,
                paused_count=0, failed_count=0, cancelled_count=0,
                chapters_done=0, chapters_json='{}', comic_status='idle'
        """)
        rows = db.execute("""
            SELECT
                m.album_id,
                m.chapter,
                j.state,
                m.got,
                m.file_status,
                COUNT(*) AS cnt
            FROM media m
            LEFT JOIN jobs j ON j.media_id = m.id
            WHERE m.skipped = 0
            GROUP BY m.album_id, m.chapter, j.state, m.got, m.file_status
        """).fetchall()
        self._apply_counter_rows(db, rows, None)

    def _recompute_counters_for(self, db, album_ids):
        ids = [a for a in dict.fromkeys(album_ids) if a]
        if not ids:
            return
        # Process in chunks to respect SQLite variable limit
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            rows = db.execute(
                f"""
                SELECT
                    m.album_id,
                    m.chapter,
                    j.state,
                    m.got,
                    m.file_status,
                    COUNT(*) AS cnt
                FROM media m
                LEFT JOIN jobs j ON j.media_id = m.id
                WHERE m.album_id IN ({ph}) AND m.skipped = 0
                GROUP BY m.album_id, m.chapter, j.state, m.got, m.file_status
                """,
                chunk,
            ).fetchall()
            self._apply_counter_rows(db, rows, chunk)

    def _apply_counter_rows(self, db, rows, target_ids):
        agg = {}
        for alb_id, ch, st, got, fstat, cnt in rows:
            if not alb_id:
                continue
            c = agg.get(alb_id)
            if c is None:
                c = agg[alb_id] = {
                    "total": 0, "done": 0, "queued": 0, "running": 0,
                    "paused": 0, "failed": 0, "cancelled": 0,
                    "has_job": False, "chapters": {},
                }
            c["total"] += cnt
            if st is not None:
                c["has_job"] = True
            if st == "done":
                c["done"] += cnt
            elif st == "queued":
                c["queued"] += cnt
            elif st in ("running", "pausing"):
                c["running"] += cnt
            elif st == "paused":
                c["paused"] += cnt
            elif st == "failed":
                c["failed"] += cnt
            elif st == "cancelled":
                c["cancelled"] += cnt
            if ch and (st == "done" or got or fstat == "exists"):
                c["chapters"][ch] = c["chapters"].get(ch, 0) + cnt

        all_ids = list(agg.keys()) if target_ids is None else list(dict.fromkeys(target_ids))
        if not all_ids:
            return
        cc_map = {}
        for i in range(0, len(all_ids), 400):
            chunk = all_ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            for r in db.execute(f"SELECT id, chapter_count FROM albums WHERE id IN ({ph})", chunk):
                cc_map[r[0]] = r[1] or 0

        forced = {r[0] for r in db.execute("SELECT item_id FROM tombstones WHERE kind='finished'")}
        updates = []
        for aid in all_ids:
            c = agg.get(aid)
            if not c:
                updates.append((0, 0, 0, 0, 0, 0, 0, 0, "{}", "idle", aid))
                continue
            total_ch = cc_map.get(aid, 0)
            have_ch = len(c["chapters"])
            if not c["has_job"] and c["done"] == 0:
                status = "idle"
            elif c["queued"] or c["running"] or c["paused"]:
                status = "downloading"
            elif c["failed"] or c["done"] < c["total"] or have_ch < total_ch:
                status = "incomplete"
            else:
                status = "ready"
            if aid in forced and status != "downloading":
                status = "ready"
            ch_json = json.dumps(c["chapters"], ensure_ascii=False, separators=(",", ":")) if c["chapters"] else "{}"
            updates.append((
                c["total"], c["done"], c["queued"], c["running"],
                c["paused"], c["failed"], c["cancelled"],
                have_ch, ch_json, status, aid,
            ))

        db.executemany(
            """
            UPDATE albums SET
                media_total=?, done_count=?, queued_count=?, running_count=?,
                paused_count=?, failed_count=?, cancelled_count=?,
                chapters_done=?, chapters_json=?, comic_status=?
            WHERE id=?
            """,
            updates,
        )

    def recompute_album_counters(self, album_ids):
        with self.lock:
            db = self._get_conn()
            with db:
                self._recompute_counters_for(db, album_ids)

    # ------------------------------------------------------------------
    # Save / flush (instant: dirty rows are already written via SQL)
    # ------------------------------------------------------------------
    def save(self, force=True):
        with self.lock:
            now = time.monotonic()
            if not force and now - self._last_save < 30.0:
                self._dirty = True
                return
            db = self._get_conn()
            if self._dirty:
                with db:
                    db.commit()
            self._dirty = False
            self._last_save = now

    def flush(self):
        with self.lock:
            db = self._get_conn()
            try:
                db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
            self._dirty = False

    # ------------------------------------------------------------------
    # Totals & lightweight queries
    # ------------------------------------------------------------------
    def get_totals(self):
        db = self._get_conn()
        n_albums = db.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
        n_media = db.execute("SELECT COUNT(*) FROM media").fetchone()[0]
        return n_albums, n_media

    def get_tab_counts(self):
        db = self._get_conn()
        albums_n = db.execute(
            "SELECT COUNT(*) FROM albums WHERE skipped=0 AND archived=0 AND failed_error IS NULL"
        ).fetchone()[0]
        archive_n = db.execute(
            "SELECT COUNT(*) FROM albums WHERE skipped=0 AND archived=1 AND failed_error IS NULL"
        ).fetchone()[0]
        failed_n = db.execute(
            "SELECT COUNT(*) FROM albums WHERE failed_error IS NOT NULL"
        ).fetchone()[0]
        downloads_n = db.execute(
            "SELECT COUNT(DISTINCT album_id || '|' || chapter) FROM jobs WHERE state IN ('queued','running','paused','failed')"
        ).fetchone()[0]
        completed_n = db.execute(
            "SELECT COUNT(*) FROM albums WHERE skipped=0 AND done_count > 0 AND id NOT IN (SELECT item_id FROM tombstones WHERE kind='hidden') AND EXISTS (SELECT 1 FROM media m WHERE m.album_id=albums.id AND m.file_status='exists')"
        ).fetchone()[0]
        return {
            "Albums": albums_n,
            "Downloads": downloads_n,
            "Failed": failed_n,
            "Completed photos": completed_n,
            "Archive": archive_n,
        }

    def get_link_labels(self):
        db = self._get_conn()
        rows = db.execute("""
            SELECT source,
                   SUM(CASE WHEN skipped=0 AND archived=0 AND failed_error IS NULL THEN 1 ELSE 0 END) AS active_cnt
            FROM albums
            GROUP BY source
        """).fetchall()
        labels = {}
        active_sources = set()
        for src, act_cnt in rows:
            u = src or ""
            if act_cnt > 0:
                active_sources.add(u)
            if u not in labels:
                x = urlsplit(u)
                lbl = (x.path + ("?" + x.query if x.query else "")).strip("/")[:40] or x.netloc or "unknown"
                labels[u] = lbl if lbl not in labels.values() else f"{lbl} #{len(labels) + 1}"
        active_labels = {lbl: u for u, lbl in labels.items() if u in active_sources}
        empty_labels = {lbl: u for u, lbl in labels.items() if u not in active_sources}
        return active_labels, empty_labels

    def get_download_sites(self):
        db = self._get_conn()
        rows = db.execute(
            "SELECT DISTINCT site FROM jobs WHERE state IN ('queued','running','paused','failed') ORDER BY site"
        ).fetchall()
        return [r[0] or "unknown" for r in rows]

    # ------------------------------------------------------------------
    # Paginated tab queries (DB-side search, filter, sort, LIMIT/OFFSET)
    # ------------------------------------------------------------------
    def query_albums_page(self, tab="Albums", source=None, search="", sort_col=None, sort_desc=False,
                          exclude_ids=None, page=0, page_size=500):
        db = self._get_conn()
        where = []
        params = []
        if tab == "Failed":
            where.append("failed_error IS NOT NULL")
        elif tab == "Archive":
            where.append("skipped=0 AND archived=1 AND failed_error IS NULL")
        else:
            where.append("skipped=0 AND archived=0 AND failed_error IS NULL")
        if exclude_ids and tab in ("Albums", "Archive"):
            ex = list(exclude_ids)
            ph = ",".join("?" * len(ex))
            where.append(f"id NOT IN ({ph})")
            params.extend(ex)
        if source is not None:
            where.append("source=?")
            params.append(source)
        q = (search or "").strip()
        if q:
            like = f"%{q}%"
            where.append("(title LIKE ? OR author LIKE ? OR tags LIKE ? OR site LIKE ? OR CAST(number AS TEXT) LIKE ? OR added LIKE ?)")
            params.extend([like, like, like, like, like, like])

        where_sql = " WHERE " + " AND ".join(where) if where else ""
        total = db.execute(f"SELECT COUNT(*) FROM albums{where_sql}", params).fetchone()[0]

        col_map = {
            0: "title COLLATE NOCASE",
            1: "author COLLATE NOCASE",
            2: "comic_status",
            3: "number",
            4: "added",
        }
        if sort_col in col_map:
            direction = "DESC" if sort_desc else "ASC"
            order_sql = f"ORDER BY {col_map[sort_col]} {direction}"
        elif tab == "Albums":
            order_sql = "ORDER BY number DESC"
        else:
            order_sql = "ORDER BY number ASC"

        offset = max(0, int(page)) * max(1, int(page_size))
        rows = db.execute(
            f"""
            SELECT id, url, site, title, author, cover, tags, characters, source,
                   page_count, chapter_count, number, added, failed_error,
                   done_count, media_total, chapters_done, comic_status
            FROM albums{where_sql} {order_sql} LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()
        return [dict(r) for r in rows], total

    def query_completed_page(self, search="", sort_col=None, sort_desc=False, page=0, page_size=500):
        db = self._get_conn()
        where = [
            "skipped=0",
            "done_count > 0",
            # only comics that still have files in the photos folder
            "EXISTS (SELECT 1 FROM media m WHERE m.album_id=albums.id AND m.file_status='exists')",
            "id NOT IN (SELECT item_id FROM tombstones WHERE kind='hidden')",
        ]
        params = []
        q = (search or "").strip()
        if q:
            like = f"%{q}%"
            where.append("(title LIKE ? OR author LIKE ? OR comic_status LIKE ? OR CAST(number AS TEXT) LIKE ? OR added LIKE ?)")
            params.extend([like, like, like, like, like])
        where_sql = " WHERE " + " AND ".join(where)
        total = db.execute(f"SELECT COUNT(*) FROM albums{where_sql}", params).fetchone()[0]

        col_map = {
            0: "title COLLATE NOCASE",
            1: "done_count",
            2: "comic_status",
            3: "number",
            4: "added",
        }
        if sort_col in col_map:
            direction = "DESC" if sort_desc else "ASC"
            order_sql = f"ORDER BY {col_map[sort_col]} {direction}"
        else:
            order_sql = "ORDER BY number DESC"

        offset = max(0, int(page)) * max(1, int(page_size))
        rows = db.execute(
            f"""
            SELECT id, url, site, title, author, cover, number, added,
                   chapter_count, done_count, media_total, chapters_done,
                   chapters_json, comic_status
            FROM albums{where_sql} {order_sql} LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()
        return [dict(r) for r in rows], total

    def query_downloads_page(self, site="All sites", search="", sort_col=None, sort_desc=False,
                             page=0, page_size=500):
        db = self._get_conn()
        where = ["j.state IN ('queued','running','paused','failed')"]
        params = []
        if site and site != "All sites":
            where.append("j.site=?")
            params.append(site)
        q = (search or "").strip()
        if q:
            like = f"%{q}%"
            where.append("(a.title LIKE ? OR j.chapter LIKE ? OR j.site LIKE ? OR j.error LIKE ? OR CAST(a.number AS TEXT) LIKE ?)")
            params.extend([like, like, like, like, like])
        where_sql = " WHERE " + " AND ".join(where)

        total = db.execute(
            f"""
            SELECT COUNT(*) FROM (
                SELECT 1
                FROM jobs j
                LEFT JOIN albums a ON a.id = j.album_id
                {where_sql}
                GROUP BY j.album_id, j.chapter
            )
            """,
            params,
        ).fetchone()[0]

        col_map = {
            0: "alb_title COLLATE NOCASE",
            1: "total_cnt",
            2: "status_rank",
            3: "alb_num",
            4: "alb_added",
        }
        if sort_col in col_map:
            direction = "DESC" if sort_desc else "ASC"
            order_sql = f"ORDER BY {col_map[sort_col]} {direction}"
        else:
            order_sql = "ORDER BY min_prio ASC, alb_num ASC"

        offset = max(0, int(page)) * max(1, int(page_size))
        rows = db.execute(
            f"""
            SELECT
                j.album_id,
                j.chapter,
                j.site,
                COALESCE(a.title, j.album_id) AS alb_title,
                COALESCE(a.cover, '') AS cover,
                COALESCE(a.number, 0) AS alb_num,
                COALESCE(a.added, '') AS alb_added,
                SUM(CASE WHEN j.state='running' THEN 1 ELSE 0 END) AS running_cnt,
                SUM(CASE WHEN j.state='queued' THEN 1 ELSE 0 END) AS queued_cnt,
                SUM(CASE WHEN j.state='paused' THEN 1 ELSE 0 END) AS paused_cnt,
                SUM(CASE WHEN j.state='failed' THEN 1 ELSE 0 END) AS failed_cnt,
                COUNT(*) AS total_cnt,
                MIN(j.priority) AS min_prio,
                MAX(CASE WHEN j.state='failed' AND j.error!='' THEN j.error ELSE '' END) AS last_error,
                CASE
                    WHEN SUM(CASE WHEN j.state='running' THEN 1 ELSE 0 END) > 0 THEN 1
                    WHEN SUM(CASE WHEN j.state='queued' THEN 1 ELSE 0 END) > 0 THEN 2
                    WHEN SUM(CASE WHEN j.state='paused' THEN 1 ELSE 0 END) > 0 THEN 3
                    ELSE 4
                END AS status_rank
            FROM jobs j
            LEFT JOIN albums a ON a.id = j.album_id
            {where_sql}
            GROUP BY j.album_id, j.chapter
            {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()
        return [dict(r) for r in rows], total

    # ------------------------------------------------------------------
    # Status view (uses precomputed counters directly)
    # ------------------------------------------------------------------
    def get_comic_status_rows(self):
        db = self._get_conn()
        return [
            dict(r)
            for r in db.execute("""
                SELECT id, author, title, done_count, media_total, chapters_done, chapter_count, comic_status
                FROM albums
                WHERE comic_status != 'idle'
                ORDER BY title COLLATE NOCASE
            """)
        ]

    # ------------------------------------------------------------------
    # Albums CRUD
    # ------------------------------------------------------------------
    def get_album(self, album_id):
        db = self._get_conn()
        r = db.execute("SELECT * FROM albums WHERE id=?", (album_id,)).fetchone()
        return dict(r) if r else None

    def get_all_albums_for_export(self):
        db = self._get_conn()
        return [
            dict(r)
            for r in db.execute(
                "SELECT number, title, author, tags, characters, added, archived, url FROM albums ORDER BY number ASC"
            )
        ]

    def get_failed_album_ids(self):
        db = self._get_conn()
        return [r[0] for r in db.execute("SELECT id FROM albums WHERE failed_error IS NOT NULL")]

    def _next_album_number(self, db):
        row = db.execute("SELECT COALESCE(MAX(number), 0) FROM albums").fetchone()
        return int(row[0]) + 1

    def upsert_albums(self, albums, source_url="", respect_skipped=True):
        """Insert or update a batch of album dicts. Returns count of newly inserted albums."""
        if not albums:
            return 0
        with self.lock:
            db = self._get_conn()
            ids = [a["id"] for a in albums if a.get("id")]
            if not ids:
                return 0
            skipped_set = set()
            if respect_skipped:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    skipped_set.update(
                        r[0] for r in db.execute(
                            f"SELECT item_id FROM tombstones WHERE kind='skipped_album' AND item_id IN ({ph})",
                            chunk,
                        )
                    )
            existing = {}
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                ph = ",".join("?" * len(chunk))
                for r in db.execute(
                    f"SELECT id, source, page_count, chapter_count FROM albums WHERE id IN ({ph})",
                    chunk,
                ):
                    existing[r[0]] = dict(r)

            next_num = self._next_album_number(db)
            today_iso = date.today().isoformat()
            added_new = 0
            rows = []
            for a in albums:
                aid = a.get("id")
                if not aid or aid in skipped_set:
                    continue
                old = existing.get(aid)
                if old is None:
                    added_new += 1
                    num = next_num
                    next_num += 1
                    src = a.get("source") or source_url
                    pc = a.get("page_count")
                    cc = a.get("chapter_count")
                else:
                    num = None
                    src = old.get("source") or a.get("source") or source_url
                    pc = a["page_count"] if "page_count" in a else old.get("page_count")
                    cc = a["chapter_count"] if "chapter_count" in a else old.get("chapter_count")
                url = a.get("url") or ""
                rows.append((
                    aid, url, _extract_host(url),
                    str(a.get("title") or aid), str(a.get("author") or ""),
                    str(a.get("cover") or ""), str(a.get("tags") or ""),
                    str(a.get("characters") or ""), str(src or ""),
                    int(pc) if isinstance(pc, int) else None,
                    int(cc) if isinstance(cc, int) else None,
                    num, today_iso,
                ))
            if rows:
                with db:
                    for r in rows:
                        if r[11] is not None:
                            db.execute(
                                """INSERT INTO albums (
                                    id, url, site, title, author, cover, tags, characters,
                                    source, page_count, chapter_count, number, added
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                r,
                            )
                        else:
                            db.execute(
                                """UPDATE albums SET
                                    url=?, site=?, title=?, author=?, cover=?, tags=?,
                                    characters=?, source=?, page_count=?, chapter_count=?
                                WHERE id=?""",
                                (r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[0]),
                            )
            return added_new

    def set_albums_archived(self, album_ids, archived=True):
        ids = [i for i in dict.fromkeys(album_ids) if i]
        if not ids:
            return
        with self.lock:
            db = self._get_conn()
            val = 1 if archived else 0
            with db:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    db.execute(f"UPDATE albums SET archived=? WHERE id IN ({ph})", [val, *chunk])

    def set_album_failed(self, album_id, error_text):
        with self.lock:
            db = self._get_conn()
            with db:
                db.execute(
                    "UPDATE albums SET failed_error=?, archived=0 WHERE id=?",
                    (str(error_text)[:180], album_id),
                )

    def clear_album_failed(self, album_ids, archived=None):
        ids = [i for i in dict.fromkeys(album_ids) if i]
        if not ids:
            return
        with self.lock:
            db = self._get_conn()
            with db:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    if archived is None:
                        db.execute(f"UPDATE albums SET failed_error=NULL WHERE id IN ({ph})", chunk)
                    else:
                        db.execute(
                            f"UPDATE albums SET failed_error=NULL, archived=? WHERE id IN ({ph})",
                            [1 if archived else 0, *chunk],
                        )

    def update_album_counts_meta(self, album_id, page_count=None, chapter_count=None):
        with self.lock:
            db = self._get_conn()
            with db:
                if page_count is not None:
                    db.execute("UPDATE albums SET page_count=? WHERE id=?", (int(page_count), album_id))
                if chapter_count is not None:
                    db.execute("UPDATE albums SET chapter_count=? WHERE id=?", (int(chapter_count), album_id))
                    self._recompute_counters_for(db, [album_id])

    def skip_and_remove_album(self, album_id):
        with self.lock:
            db = self._get_conn()
            with db:
                db.execute("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped_album', ?)", (album_id,))
                db.execute("DELETE FROM albums WHERE id=?", (album_id,))

    def remove_albums_soft(self, album_ids):
        ids = [i for i in dict.fromkeys(album_ids) if i]
        if not ids:
            return []
        with self.lock:
            db = self._get_conn()
            media_rows = []
            with db:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    db.executemany(
                        "INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped_album', ?)",
                        [(a,) for a in chunk],
                    )
                    m_rows = db.execute(
                        f"SELECT id, album_id, poster, source, chapter, page, local_path, file_status FROM media WHERE album_id IN ({ph})",
                        chunk,
                    ).fetchall()
                    media_rows.extend(dict(r) for r in m_rows)
                    db.execute(f"UPDATE media SET skipped=1 WHERE album_id IN ({ph})", chunk)
                    db.executemany(
                        "INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped', ?)",
                        [(r["id"],) for r in m_rows],
                    )
                    db.execute(f"DELETE FROM albums WHERE id IN ({ph})", chunk)
            return media_rows

    def delete_unused_media(self, media_ids):
        ids = [i for i in dict.fromkeys(media_ids) if i]
        if not ids:
            return
        with self.lock:
            db = self._get_conn()
            with db:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    busy = {
                        r[0]
                        for r in db.execute(
                            f"SELECT media_id FROM jobs WHERE media_id IN ({ph}) AND state IN ('queued','running','paused','failed')",
                            chunk,
                        )
                    }
                    drop = [mid for mid in chunk if mid not in busy]
                    if drop:
                        dph = ",".join("?" * len(drop))
                        db.execute(f"DELETE FROM media WHERE id IN ({dph})", drop)

    def get_album_ids_by_source(self, source_url):
        db = self._get_conn()
        return {r[0] for r in db.execute("SELECT id FROM albums WHERE source=?", (source_url,))}

    def get_album_counts_by_source(self):
        db = self._get_conn()
        return {r[0] or "": r[1] for r in db.execute("SELECT source, COUNT(*) FROM albums GROUP BY source")}

    def get_newest_added_for_source(self, source_url):
        db = self._get_conn()
        r = db.execute("SELECT MAX(added) FROM albums WHERE source=?", (source_url,)).fetchone()
        return str(r[0] or "")[:10] if r else ""

    # ------------------------------------------------------------------
    # Media & tracked file paths (NO periodic full-folder os.walk)
    # ------------------------------------------------------------------
    def get_media(self, media_id):
        db = self._get_conn()
        r = db.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        return dict(r) if r else None

    def upsert_media_batch(self, items, respect_skipped=True):
        """Insert/update media items and return list of accepted media IDs."""
        if not items:
            return []
        with self.lock:
            db = self._get_conn()
            ids = [m["id"] for m in items if m.get("id")]
            if not ids:
                return []
            existing = set()
            skipped_set = set()
            got_set = set()
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                ph = ",".join("?" * len(chunk))
                existing.update(r[0] for r in db.execute(f"SELECT id FROM media WHERE id IN ({ph})", chunk))
                if respect_skipped:
                    skipped_set.update(
                        r[0] for r in db.execute(
                            f"SELECT item_id FROM tombstones WHERE kind='skipped' AND item_id IN ({ph})",
                            chunk,
                        )
                    )
                got_set.update(
                    r[0] for r in db.execute(
                        f"SELECT item_id FROM tombstones WHERE kind='got' AND item_id IN ({ph})",
                        chunk,
                    )
                )

            accepted = []
            affected_albums = set()
            to_upsert = []
            for m in items:
                mid = m.get("id")
                if not mid:
                    continue
                if respect_skipped and mid not in existing and mid in skipped_set:
                    continue
                aid = m.get("album") or m.get("album_id") or ""
                affected_albums.add(aid)
                accepted.append(mid)
                to_upsert.append((
                    mid, aid, str(m.get("title") or ""),
                    (m.get("chapter") or "").strip(),
                    int(m.get("page") or 0),
                    m.get("source") or "",
                    m.get("poster") or "",
                    1 if m.get("resolve") else 0,
                    1 if mid in skipped_set else 0,
                    1 if mid in got_set else 0,
                ))
            if to_upsert:
                with db:
                    db.executemany(
                        """INSERT INTO media (id, album_id, title, chapter, page, source, poster, resolve, skipped, got)
                           VALUES (?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(id) DO UPDATE SET
                               album_id=excluded.album_id,
                               title=excluded.title,
                               chapter=excluded.chapter,
                               page=excluded.page,
                               source=excluded.source,
                               poster=excluded.poster,
                               resolve=excluded.resolve""",
                        to_upsert,
                    )
                    self._recompute_counters_for(db, affected_albums)
            return accepted

    def get_sample_media_for_album(self, album_id):
        db = self._get_conn()
        r = db.execute(
            """SELECT * FROM media
               WHERE album_id=? AND (file_status='exists' OR got=1)
               ORDER BY page ASC LIMIT 1""",
            (album_id,),
        ).fetchone()
        return dict(r) if r else None

    def get_cancelled_media_for_albums(self, album_ids):
        if not album_ids:
            return []
        db = self._get_conn()
        ph = ",".join("?" * len(album_ids))
        return [
            r[0]
            for r in db.execute(
                f"SELECT id FROM media WHERE album_id IN ({ph}) AND skipped=1 AND got=0",
                list(album_ids),
            )
        ]

    def unskip_media(self, media_ids):
        ids = [i for i in dict.fromkeys(media_ids) if i]
        if not ids:
            return
        with self.lock:
            db = self._get_conn()
            with db:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    db.execute(f"UPDATE media SET skipped=0 WHERE id IN ({ph})", chunk)
                    db.execute(
                        f"DELETE FROM tombstones WHERE kind='skipped' AND item_id IN ({ph})",
                        chunk,
                    )

    def mark_media_file(self, media_id, path, status="exists"):
        with self.lock:
            db = self._get_conn()
            with db:
                db.execute(
                    "UPDATE media SET local_path=?, file_status=? WHERE id=?",
                    (str(path) if path else None, status, media_id),
                )

    def register_file(self, path, item_id, ext=None):
        self.mark_media_file(item_id, str(path), "exists")

    def invalidate_file_index(self):
        self._file_idx = None

    def default_photo_path(self, item, album=None, create_dirs=False):
        if album is None:
            album = self.get_album(item.get("album_id") or item.get("album") or "") or {}
        ext = _photo_ext(item.get("source") or "")
        folder_name = _album_folder_name(
            item.get("album_id") or item.get("album") or "",
            album.get("author"),
            album.get("title"),
        )
        folder = self.photos_dir / folder_name
        chapter = _clean_name(item.get("chapter"), 24)
        if chapter:
            folder = folder / chapter
        page = f"{int(item.get('page') or 0):03d}" if item.get("page") else ""
        filename = f"{page} [{item['id']}]{ext}" if page else f"{item['id']}{ext}"
        if create_dirs:
            folder.mkdir(parents=True, exist_ok=True)
        return folder / filename

    def photo_path(self, item, create_dirs=False, files=None, album=None):
        """Return the tracked local path if present, otherwise the default path. No os.walk!"""
        saved = item.get("local_path")
        if saved and item.get("file_status") == "exists":
            p = Path(saved)
            if p.exists():
                return p
            # File was moved/deleted externally; update DB status
            self.mark_media_file(item["id"], None, "missing")
        default = self.default_photo_path(item, album=album, create_dirs=False)
        if default.exists():
            self.mark_media_file(item["id"], str(default), "exists")
            return default
        if create_dirs:
            default.parent.mkdir(parents=True, exist_ok=True)
        return default

    def file_index(self, force=False):
        """Fast DB-backed index returning known existing local paths (NO os.walk on hot path).

        To explicitly reconcile the filesystem after moving files manually, call
        `scan_photos_folder()`.
        """
        db = self._get_conn()
        rows = db.execute("SELECT local_path FROM media WHERE file_status='exists' AND local_path IS NOT NULL").fetchall()
        return {r[0] for r in rows}

    def scan_photos_folder(self):
        """Explicit background scan: reconcile files on disk with `media.local_path` and `file_status`."""
        found_by_tag = {}
        found_paths = set()
        if self.photos_dir.is_dir():
            for d, _dirs, names in os.walk(self.photos_dir):
                for n in names:
                    full = os.path.join(d, n)
                    found_paths.add(full)
                    if "[" in n:
                        found_by_tag[n[n.rindex("["):]] = full

        db = self._get_conn()
        rows = db.execute("SELECT id, album_id, chapter, page, source, local_path, file_status FROM media").fetchall()
        albums = {r["id"]: dict(r) for r in db.execute("SELECT id, author, title FROM albums")}
        updates = []
        affected = set()
        for r in rows:
            mid = r["id"]
            saved = r["local_path"]
            if saved and saved in found_paths:
                if r["file_status"] != "exists":
                    updates.append((saved, "exists", mid))
                    affected.add(r["album_id"])
                continue
            ext = _photo_ext(r["source"])
            tag = f"[{mid}]{ext}"
            matched = found_by_tag.get(tag)
            if not matched:
                alb = albums.get(r["album_id"], {})
                default = str(self.default_photo_path(dict(r), album=alb, create_dirs=False))
                if default in found_paths:
                    matched = default
            if matched:
                if r["local_path"] != matched or r["file_status"] != "exists":
                    updates.append((matched, "exists", mid))
                    affected.add(r["album_id"])
            elif r["file_status"] == "exists":
                updates.append((None, "missing", mid))
                affected.add(r["album_id"])

        if updates:
            with self.lock, db:
                db.executemany("UPDATE media SET local_path=?, file_status=? WHERE id=?", updates)
                self._recompute_counters_for(db, affected)
        return len(found_paths), len(updates)

    def source_key(self, item):
        return (item.get("source") or "").split("?", 1)[0].strip().lower()

    def is_duplicate_source(self, item):
        sk = self.source_key(item)
        if not sk:
            return False
        db = self._get_conn()
        row = db.execute("SELECT media_id FROM hashes WHERE source_key=?", (sk,)).fetchone()
        if not row or row[0] == item["id"]:
            return False
        other = self.get_media(row[0])
        if other and self.photo_path(other).exists():
            return True
        return False

    def mark_downloaded(self, item, dest_path=None):
        sk = self.source_key(item)
        mid = item["id"]
        aid = item.get("album_id") or item.get("album") or ""
        with self.lock:
            db = self._get_conn()
            with db:
                if sk:
                    db.execute("INSERT OR REPLACE INTO hashes(source_key, media_id) VALUES (?,?)", (sk, mid))
                db.execute("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('got', ?)", (mid,))
                if dest_path is not None:
                    db.execute(
                        "UPDATE media SET got=1, local_path=?, file_status='exists' WHERE id=?",
                        (str(dest_path), mid),
                    )
                else:
                    db.execute("UPDATE media SET got=1 WHERE id=?", (mid,))

    # ------------------------------------------------------------------
    # Jobs & dispatcher (ONLY reads pending jobs!)
    # ------------------------------------------------------------------
    def queue_media_jobs(self, media_ids):
        ids = [i for i in dict.fromkeys(media_ids) if i]
        if not ids:
            return 0
        added = 0
        affected_albums = set()
        now_ts = time.time()
        with self.lock:
            db = self._get_conn()
            max_prio = db.execute("SELECT COALESCE(MAX(priority), 0) FROM jobs").fetchone()[0]
            with db:
                for i in range(0, len(ids), 400):
                    chunk = ids[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    media_rows = db.execute(
                        f"""SELECT m.id, m.album_id, m.chapter, m.skipped, m.got, m.local_path, m.file_status,
                                   COALESCE(a.site, '') AS site
                            FROM media m
                            LEFT JOIN albums a ON a.id = m.album_id
                            WHERE m.id IN ({ph})""",
                        chunk,
                    ).fetchall()
                    existing_jobs = {
                        r[0]: r[1]
                        for r in db.execute(
                            f"SELECT key, state FROM jobs WHERE media_id IN ({ph})", chunk
                        )
                    }
                    to_upsert = []
                    for r in media_rows:
                        mid = r["id"]
                        if r["skipped"] or r["got"] or r["file_status"] == "exists":
                            continue
                        key = "photo:" + mid
                        if existing_jobs.get(key) in ("queued", "running"):
                            continue
                        max_prio += 1
                        to_upsert.append((
                            key, mid, r["album_id"], r["chapter"], r["site"],
                            "photo", "queued", 0, 0, "", max_prio, now_ts,
                        ))
                        affected_albums.add(r["album_id"])
                    if to_upsert:
                        db.executemany(
                            """INSERT INTO jobs (key, media_id, album_id, chapter, site, kind, state, done, total, error, priority, updated_at)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(key) DO UPDATE SET
                                   state='queued', done=0, total=0, error='', priority=excluded.priority, updated_at=excluded.updated_at""",
                            to_upsert,
                        )
                        added += len(to_upsert)
                if affected_albums:
                    self._recompute_counters_for(db, affected_albums)
        return added

    smallest_first = True

    def get_dispatch_candidates(self, active_keys=None, max_per_site=2, per_site_limits=None):
        """Query ONLY queued/running jobs (indexed) and enforce 1 chapter/site & max 2 images/site."""
        active_set = set(active_keys or ())
        db = self._get_conn()
        rows = db.execute(
            """
            SELECT key, media_id, album_id, chapter, site, state, priority
            FROM jobs
            WHERE state IN ('queued', 'running')
            ORDER BY priority ASC, rowid ASC
            """
        ).fetchall()

        targets = {}
        busy = {}
        queued = []
        for r in rows:
            key = r["key"]
            host = r["site"] or "unknown"
            grp = (r["album_id"], r["chapter"])
            if key in active_set:
                targets.setdefault(host, grp)
                busy[host] = busy.get(host, 0) + 1
            elif r["state"] == "queued":
                queued.append((r, host, grp))

        if self.smallest_first:
            # comics with the fewest remaining pages go first (stable: chapter order kept)
            left = {}
            for r, _, _ in queued:
                left[r["album_id"]] = left.get(r["album_id"], 0) + 1
            queued.sort(key=lambda item: (left[item[0]["album_id"]], item[0]["album_id"]))

        for _, host, grp in queued:
            targets.setdefault(host, grp)

        candidates = []
        for host, grp in targets.items():
            limit = (per_site_limits or {}).get(host, max_per_site)
            free = max(0, limit - busy.get(host, 0))
            if free <= 0:
                continue
            picked = 0
            for r, q_host, q_grp in queued:
                if q_grp == grp:
                    candidates.append((
                        r["key"],
                        {
                            "id": r["media_id"],
                            "album_id": r["album_id"],
                            "chapter": r["chapter"],
                            "site": q_host,
                            "state": r["state"],
                        },
                    ))
                    picked += 1
                    if picked >= free:
                        break
        target = tuple(sorted(targets.values()))
        return candidates, target

    def update_job(self, key, **values):
        if not values:
            return None
        with self.lock:
            db = self._get_conn()
            row = db.execute("SELECT media_id, album_id FROM jobs WHERE key=?", (key,)).fetchone()
            if not row:
                return None
            mid, aid = row["media_id"], row["album_id"]
            sets = []
            params = []
            for col in ("state", "done", "total", "error"):
                if col in values:
                    sets.append(f"{col}=?")
                    params.append(values[col])
            sets.append("updated_at=?")
            params.append(time.time())
            params.append(key)
            with db:
                db.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE key=?", params)
                if values.get("state") == "done":
                    db.execute("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('got', ?)", (mid,))
                    db.execute("UPDATE media SET got=1 WHERE id=?", (mid,))
                if aid and "state" in values:
                    self._recompute_counters_for(db, [aid])
            return aid

    def delete_job_and_skip(self, key, media_id):
        with self.lock:
            db = self._get_conn()
            row = db.execute("SELECT album_id FROM jobs WHERE key=?", (key,)).fetchone()
            aid = row["album_id"] if row else None
            with db:
                db.execute("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped', ?)", (media_id,))
                db.execute("UPDATE media SET skipped=1 WHERE id=?", (media_id,))
                db.execute("DELETE FROM jobs WHERE key=?", (key,))
                if aid:
                    self._recompute_counters_for(db, [aid])

    def pause_all_queued(self):
        with self.lock:
            db = self._get_conn()
            affected = [r[0] for r in db.execute("SELECT DISTINCT album_id FROM jobs WHERE state='queued'")]
            with db:
                db.execute("UPDATE jobs SET state='paused', updated_at=? WHERE state='queued'", (time.time(),))
                self._recompute_counters_for(db, affected)

    def resume_paused_and_failed(self):
        with self.lock:
            db = self._get_conn()
            affected = [r[0] for r in db.execute("SELECT DISTINCT album_id FROM jobs WHERE state IN ('paused','failed')")]
            with db:
                db.execute(
                    "UPDATE jobs SET state='queued', error='', updated_at=? WHERE state IN ('paused','failed')",
                    (time.time(),),
                )
                self._recompute_counters_for(db, affected)

    def pause_site_jobs(self, site, current_key, error):
        """Pause the current job and every queued job of one site."""
        where = "key=? OR (state='queued' AND site=?)"
        with self.lock:
            db = self._get_conn()
            albums = [r[0] for r in db.execute(f"SELECT DISTINCT album_id FROM jobs WHERE {where}", (current_key, site))]
            with db:
                db.execute(f"UPDATE jobs SET state='paused', error=? WHERE {where}", (error, current_key, site))
        self.recompute_album_counters(albums)

    def retry_failed_jobs(self):
        with self.lock:
            db = self._get_conn()
            affected = [r[0] for r in db.execute("SELECT DISTINCT album_id FROM jobs WHERE state='failed'")]
            with db:
                cur = db.execute(
                    "UPDATE jobs SET state='queued', error='', updated_at=? WHERE state='failed'",
                    (time.time(),),
                )
                count = cur.rowcount
                if count:
                    self._recompute_counters_for(db, affected)
            return count

    def get_jobs_for_cancel(self, keys):
        if not keys:
            return []
        db = self._get_conn()
        res = []
        for i in range(0, len(keys), 400):
            chunk = list(keys[i:i + 400])
            ph = ",".join("?" * len(chunk))
            res.extend(
                dict(r)
                for r in db.execute(f"SELECT key, media_id, album_id, state FROM jobs WHERE key IN ({ph})", chunk)
            )
        return res

    def get_job_keys_for_group(self, album_id, chapter):
        db = self._get_conn()
        return [
            r[0]
            for r in db.execute(
                "SELECT key FROM jobs WHERE album_id=? AND chapter=? AND state IN ('queued','running','paused','failed')",
                (album_id, chapter),
            )
        ]

    def get_job_keys_for_album(self, album_id):
        db = self._get_conn()
        return [
            r[0]
            for r in db.execute(
                "SELECT key FROM jobs WHERE album_id=? AND state IN ('queued','running','paused','failed')",
                (album_id,),
            )
        ]

    def has_pending_in_group(self, album_id, chapter):
        db = self._get_conn()
        row = db.execute(
            "SELECT 1 FROM jobs WHERE album_id=? AND chapter=? AND state IN ('queued','running') LIMIT 1",
            (album_id, chapter),
        ).fetchone()
        return row is not None

    def move_group_priority(self, target_group, mode="top"):
        """Reorder pending (album_id, chapter) groups via integer `priority` without rebuilding 60k dict."""
        with self.lock:
            db = self._get_conn()
            rows = db.execute(
                """
                SELECT album_id, chapter, MIN(priority) AS min_p
                FROM jobs
                WHERE state IN ('queued', 'running', 'paused')
                GROUP BY album_id, chapter
                ORDER BY min_p ASC
                """
            ).fetchall()
            group_order = [(r["album_id"], r["chapter"]) for r in rows]
            if target_group not in group_order:
                return False
            idx = group_order.index(target_group)
            if mode == "top":
                group_order.insert(0, group_order.pop(idx))
            elif mode == "up" and idx > 0:
                group_order[idx - 1], group_order[idx] = group_order[idx], group_order[idx - 1]
            elif mode == "down" and idx < len(group_order) - 1:
                group_order[idx + 1], group_order[idx] = group_order[idx], group_order[idx + 1]
            else:
                return False
            with db:
                for pos, (aid, ch) in enumerate(group_order):
                    db.execute(
                        "UPDATE jobs SET priority=? WHERE album_id=? AND chapter=? AND state IN ('queued','running','paused')",
                        (pos * 10000, aid, ch),
                    )
            return True

    def get_job(self, key):
        db = self._get_conn()
        r = db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None

    # ------------------------------------------------------------------
    # Collections CRUD
    # ------------------------------------------------------------------
    def _col_row_to_dict(self, r):
        extra = {}
        try:
            extra = json.loads(r["extra_json"] or "{}")
        except ValueError:
            pass
        rec = dict(extra)
        rec.update({
            "pending": json.loads(r["pending_json"] or "[]"),
            "done": json.loads(r["done_json"] or "[]"),
            "active": bool(r["active"]),
            "skip": bool(r["skip"]),
            "last_checked": r["last_checked"],
            "last_checked_ts": r["last_checked_ts"],
            "last_newest_id": r["last_newest_id"],
            "last_newest_date": r["last_newest_date"],
        })
        return rec

    def get_collection(self, url):
        db = self._get_conn()
        r = db.execute("SELECT * FROM collections WHERE url=?", (url,)).fetchone()
        return self._col_row_to_dict(r) if r else None

    def get_all_collections(self):
        db = self._get_conn()
        return {r["url"]: self._col_row_to_dict(r) for r in db.execute("SELECT * FROM collections")}

    def list_collection_urls(self):
        db = self._get_conn()
        return [r[0] for r in db.execute("SELECT url FROM collections ORDER BY url")]

    def has_collections(self):
        db = self._get_conn()
        return db.execute("SELECT 1 FROM collections LIMIT 1").fetchone() is not None

    def upsert_collection(self, url, rec):
        known = {"pending", "done", "active", "skip", "last_checked", "last_checked_ts", "last_newest_id", "last_newest_date"}
        extra = {k: v for k, v in rec.items() if k not in known}
        with self.lock:
            db = self._get_conn()
            with db:
                db.execute(
                    """INSERT INTO collections (
                        url, pending_json, done_json, active, skip, last_checked,
                        last_checked_ts, last_newest_id, last_newest_date, extra_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(url) DO UPDATE SET
                        pending_json=excluded.pending_json,
                        done_json=excluded.done_json,
                        active=excluded.active,
                        skip=excluded.skip,
                        last_checked=excluded.last_checked,
                        last_checked_ts=excluded.last_checked_ts,
                        last_newest_id=excluded.last_newest_id,
                        last_newest_date=excluded.last_newest_date,
                        extra_json=excluded.extra_json""",
                    (
                        url,
                        json.dumps(rec.get("pending") or [], ensure_ascii=False, separators=(",", ":")),
                        json.dumps(rec.get("done") or [], ensure_ascii=False, separators=(",", ":")),
                        1 if rec.get("active") else 0,
                        1 if rec.get("skip") else 0,
                        str(rec.get("last_checked") or ""),
                        float(rec.get("last_checked_ts") or 0),
                        str(rec.get("last_newest_id") or ""),
                        str(rec.get("last_newest_date") or ""),
                        json.dumps(extra, ensure_ascii=False, separators=(",", ":")) if extra else "{}",
                    ),
                )

    def delete_collection(self, url):
        with self.lock:
            db = self._get_conn()
            with db:
                db.execute("DELETE FROM collections WHERE url=?", (url,))

    def mark_collections_skip(self, urls, skip=True):
        if not urls:
            return
        with self.lock:
            db = self._get_conn()
            with db:
                db.executemany(
                    "UPDATE collections SET skip=? WHERE url=?",
                    [(1 if skip else 0, u) for u in urls],
                )

    def clear_collections_active(self, urls=None):
        with self.lock:
            db = self._get_conn()
            with db:
                if urls is None:
                    db.execute("UPDATE collections SET active=0")
                else:
                    db.executemany("UPDATE collections SET active=0 WHERE url=?", [(u,) for u in urls])

    # ------------------------------------------------------------------
    # Hidden / Skipped / Restore helpers
    # ------------------------------------------------------------------
    def get_hidden_ids(self):
        db = self._get_conn()
        return {r[0] for r in db.execute("SELECT item_id FROM tombstones WHERE kind='hidden'")}

    def add_hidden_ids(self, ids):
        items = [i for i in dict.fromkeys(ids) if i]
        if not items:
            return
        with self.lock:
            db = self._get_conn()
            with db:
                db.executemany("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('hidden', ?)", [(i,) for i in items])
                db.executemany("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped', ?)", [(i,) for i in items])
                for i in range(0, len(items), 400):
                    chunk = items[i:i + 400]
                    ph = ",".join("?" * len(chunk))
                    db.execute(f"UPDATE media SET skipped=1 WHERE id IN ({ph})", chunk)

    def clear_hidden_ids(self):
        with self.lock:
            db = self._get_conn()
            with db:
                hidden = [r[0] for r in db.execute("SELECT item_id FROM tombstones WHERE kind='hidden'")]
                if hidden:
                    for i in range(0, len(hidden), 400):
                        chunk = hidden[i:i + 400]
                        ph = ",".join("?" * len(chunk))
                        db.execute(f"UPDATE media SET skipped=0 WHERE id IN ({ph})", chunk)
                        db.execute(f"DELETE FROM tombstones WHERE kind='skipped' AND item_id IN ({ph})", chunk)
                db.execute("DELETE FROM tombstones WHERE kind='hidden'")

    def restore_all_removed(self):
        with self.lock:
            db = self._get_conn()
            with db:
                skipped_albs = [r[0] for r in db.execute("SELECT item_id FROM tombstones WHERE kind='skipped_album'")]
                db.execute("DELETE FROM tombstones WHERE kind IN ('skipped', 'skipped_album')")
                db.execute("UPDATE media SET skipped=0 WHERE skipped!=0")
                db.execute("UPDATE albums SET skipped=0 WHERE skipped!=0")
                return skipped_albs

    def set_finished(self, album_ids, finished=True):
        """User override: treat these albums as complete."""
        sql = ("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('finished', ?)" if finished
               else "DELETE FROM tombstones WHERE kind='finished' AND item_id=?")
        with self.lock:
            db = self._get_conn()
            with db:
                db.executemany(sql, [(a,) for a in album_ids])
        self.recompute_album_counters(album_ids)

    def mark_skipped(self, media_id):
        with self.lock:
            db = self._get_conn()
            with db:
                db.execute("INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped', ?)", (media_id,))
                db.execute("UPDATE media SET skipped=1 WHERE id=?", (media_id,))

    def is_album_skipped(self, album_id):
        db = self._get_conn()
        return db.execute(
            "SELECT 1 FROM tombstones WHERE kind='skipped_album' AND item_id=?", (album_id,)
        ).fetchone() is not None

    def album_exists(self, album_id):
        db = self._get_conn()
        return db.execute("SELECT 1 FROM albums WHERE id=?", (album_id,)).fetchone() is not None

    # ------------------------------------------------------------------
    # Thumbnails & helpers
    # ------------------------------------------------------------------
    def thumb_file(self, url):
        return self.thumb_dir / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".img")

    def delete_item_artifacts(self, item):
        """Delete item thumbnail files only. NEVER touches completed full photos."""
        for key in ("poster", "source"):
            url = (item.get(key) or "").strip()
            if url:
                try:
                    self.thumb_file(url).unlink(missing_ok=True)
                except OSError:
                    pass


    def delete_and_block_group(self, album_id, chapter=""):
        """Delete files on disk (including .part), remove/cancel jobs, and permanently skip this group (and album if whole comic)."""
        ch = (chapter or "").strip()
        deleted_files = 0
        with self.lock:
            db = self._get_conn()
            if ch:
                media_rows = [
                    dict(r)
                    for r in db.execute(
                        "SELECT id, album_id, poster, source, chapter, page, local_path, file_status FROM media WHERE album_id=? AND chapter=?",
                        (album_id, ch),
                    )
                ]
            else:
                media_rows = [
                    dict(r)
                    for r in db.execute(
                        "SELECT id, album_id, poster, source, chapter, page, local_path, file_status FROM media WHERE album_id=?",
                        (album_id,),
                    )
                ]

        for m in media_rows:
            self.delete_item_artifacts(m)
            # Delete full photo if already downloaded + any .part file
            for candidate in (m.get("local_path"), str(self.default_photo_path(m))):
                if not candidate:
                    continue
                fp = Path(candidate)
                for target in (fp, Path(str(fp) + ".part")):
                    try:
                        if target.exists():
                            target.unlink(missing_ok=True)
                            deleted_files += 1
                    except OSError:
                        pass

        with self.lock:
            db = self._get_conn()
            with db:
                if media_rows:
                    mids = [m["id"] for m in media_rows]
                    for i in range(0, len(mids), 400):
                        chunk = mids[i:i + 400]
                        ph = ",".join("?" * len(chunk))
                        db.executemany(
                            "INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped', ?)",
                            [(x,) for x in chunk],
                        )
                        db.execute(
                            f"UPDATE media SET skipped=1, local_path=NULL, file_status='deleted' WHERE id IN ({ph})",
                            chunk,
                        )
                        db.execute(
                            f"UPDATE jobs SET state='cancelled', updated_at=? WHERE media_id IN ({ph}) AND state != 'done'",
                            [time.time(), *chunk],
                        )
                # If whole album (no chapter) OR no active/done media remain in this album, permanently block the album too
                remaining = db.execute(
                    "SELECT COUNT(*) FROM media WHERE album_id=? AND skipped=0",
                    (album_id,),
                ).fetchone()[0]
                if not ch or remaining == 0:
                    db.execute(
                        "INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('skipped_album', ?)",
                        (album_id,),
                    )
                    db.execute(
                        "INSERT OR IGNORE INTO tombstones(kind, item_id) VALUES ('hidden', ?)",
                        (album_id,),
                    )
                    db.execute(
                        "UPDATE albums SET skipped=1, archived=1, failed_error=NULL WHERE id=?",
                        (album_id,),
                    )
                self._recompute_counters_for(db, [album_id])
        return len(media_rows), deleted_files

    def album_folder(self, item):
        album = self.get_album(item.get("album_id") or item.get("album") or "") or {}
        return _album_folder_name(
            item.get("album_id") or item.get("album") or "",
            album.get("author"),
            album.get("title"),
        )
