"""The review tool's saved state: every photo, the AI's suggestions and your decisions."""

import sqlite3
import threading

# A suggestion is used only when the AI is at least this sure.
ROTATE_CONFIDENCE = 0.80
HIDE_CONFIDENCE = 0.60

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    folder      TEXT NOT NULL,
    taken       TEXT,          -- yyyy-mm-dd, or NULL if undated
    year        TEXT NOT NULL, -- '2010' or 'Undated'
    size        INTEGER,
    tag         INTEGER,       -- the EXIF rotation tag OneDrive reported (1, 3, 6, 8...)
    seen        INTEGER NOT NULL DEFAULT 1,
    thumb       INTEGER NOT NULL DEFAULT 0, -- 1 = downloaded, -1 = OneDrive had none
    ai_rot      INTEGER,       -- suggested extra turn, degrees clockwise
    ai_rot_conf REAL,
    ai_doc      REAL,          -- how sure the AI is that it's a document, whiteboard etc.
    ai_doc_label TEXT,
    user_rot    INTEGER,       -- your choice (NULL = no action)
    user_hide   INTEGER,       -- your choice (NULL = no action)
    applied_rot INTEGER NOT NULL DEFAULT 0, -- turn already written to OneDrive
    apply_note  TEXT,
    base_tag    INTEGER        -- the rotation tag the preview (and so the AI and you) saw
);
CREATE INDEX IF NOT EXISTS photos_year ON photos(year);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

# What you see in the gallery, and what Apply will write.
EFFECTIVE = f"""
    COALESCE(user_rot, CASE WHEN ai_rot_conf >= {ROTATE_CONFIDENCE} THEN ai_rot ELSE 0 END) AS rot,
    COALESCE(user_hide, CASE WHEN ai_doc >= {HIDE_CONFIDENCE} THEN 1 ELSE 0 END) AS hide
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            # Faster, still safe: commits don't wait for the disk every time.
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(photos)")}
            if "base_tag" not in cols:  # databases made by an earlier version
                self.db.execute("ALTER TABLE photos ADD COLUMN base_tag INTEGER")
            self.db.commit()

    def execute(self, sql: str, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur

    def executemany(self, sql: str, rows):
        """Many updates in one go (one commit), which is far quicker than one at a time."""
        with self.lock:
            self.db.executemany(sql, rows)
            self.db.commit()

    def query(self, sql: str, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def get_meta(self, key: str, default=None):
        rows = self.query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value: str):
        self.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))

    # ---- Scanning ----

    def mark_all_unseen(self):
        self.execute("UPDATE photos SET seen = 0")

    def upsert(self, p: dict):
        """Adds or updates a photo, keeping the AI's suggestions and your decisions."""
        self.execute(
            """
            INSERT INTO photos (id, name, folder, taken, year, size, tag, seen)
            VALUES (:id, :name, :folder, :taken, :year, :size, :tag, 1)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name, folder = excluded.folder, taken = excluded.taken,
                year = excluded.year, size = excluded.size, tag = excluded.tag, seen = 1
            """,
            p,
        )

    def upsert_many(self, photos: list):
        """Adds or updates many photos in one go (one commit)."""
        self.executemany(
            """
            INSERT INTO photos (id, name, folder, taken, year, size, tag, seen)
            VALUES (:id, :name, :folder, :taken, :year, :size, :tag, 1)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name, folder = excluded.folder, taken = excluded.taken,
                year = excluded.year, size = excluded.size, tag = excluded.tag, seen = 1
            """,
            photos,
        )

    def drop_unseen(self) -> int:
        return self.execute("DELETE FROM photos WHERE seen = 0").rowcount

    # ---- Gallery ----

    def years(self):
        return self.query(
            f"""
            SELECT year, COUNT(*) AS count,
                   SUM(CASE WHEN rot != applied_rot AND (lower(name) LIKE '%.jpg' OR lower(name) LIKE '%.jpeg')
                            THEN 1 ELSE 0 END) AS to_rotate,
                   SUM(hide) AS hidden
            FROM (SELECT year, name, applied_rot, {EFFECTIVE} FROM photos)
            GROUP BY year ORDER BY (year = 'Undated'), year
            """
        )

    def photos_for_year(self, year: str):
        return self.query(
            f"""
            SELECT id, name, folder, taken, thumb, ai_rot, ai_rot_conf, ai_doc, ai_doc_label,
                   user_rot, user_hide, applied_rot, apply_note, {EFFECTIVE}
            FROM photos WHERE year = ? ORDER BY taken, folder, name
            """,
            (year,),
        )

    def decide(self, photo_id: str, rot=None, hide=None, reset=False):
        if reset:
            self.execute("UPDATE photos SET user_rot = 0 WHERE id = ?", (photo_id,))
            return
        if rot is not None:
            self.execute("UPDATE photos SET user_rot = ? WHERE id = ?", (int(rot) % 360, photo_id))
        if hide is not None:
            self.execute("UPDATE photos SET user_hide = ? WHERE id = ?", (1 if hide else 0, photo_id))

    # ---- Applying ----

    def pending_rotations(self, year=None):
        """Photos still to turn (only JPEGs can be), optionally for one year."""
        return self.query(
            f"""
            SELECT * FROM (SELECT id, name, folder, year, size, applied_rot, apply_note, base_tag, {EFFECTIVE} FROM photos)
            WHERE (rot != applied_rot OR apply_note LIKE 'Uploading:%')
              AND (lower(name) LIKE '%.jpg' OR lower(name) LIKE '%.jpeg')
              AND (? IS NULL OR year = ?)
            ORDER BY folder, name
            """,
            (year, year),
        )

    def hidden_ids(self):
        return [r["id"] for r in self.query(f"SELECT id FROM (SELECT id, {EFFECTIVE} FROM photos) WHERE hide = 1")]

    def mark_applied(self, photo_id: str, rot: int, note: str):
        self.execute("UPDATE photos SET applied_rot = ?, apply_note = ? WHERE id = ?", (rot, note, photo_id))

    def reset_for_review(self, photo_id: str, note: str):
        """Forgets the suggestion and choices for a photo (its preview has just been
        remade) so the AI looks at it again on the next scan."""
        self.execute(
            "UPDATE photos SET thumb = 1, ai_rot = NULL, ai_rot_conf = NULL, user_rot = NULL, "
            "applied_rot = 0, base_tag = 1, apply_note = ? WHERE id = ?",
            (note, photo_id),
        )

    def changed_elsewhere(self, photo_id: str, note: str):
        """The photo was turned or changed outside this tool after you reviewed it: forget
        the preview, suggestion and your choice, so it's looked at afresh next time."""
        self.execute(
            "UPDATE photos SET thumb = 0, ai_rot = NULL, ai_rot_conf = NULL, user_rot = NULL, "
            "applied_rot = 0, base_tag = NULL, apply_note = ? WHERE id = ?",
            (note, photo_id),
        )

    def mark_failed(self, photo_id: str, note: str):
        self.execute("UPDATE photos SET apply_note = ? WHERE id = ?", (note, photo_id))
