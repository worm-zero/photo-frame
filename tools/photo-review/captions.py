"""Event names for the photo frame, from folder names.

A folder name often says what the photos are of ("Skiing in Flaine - March 2014"), which the
frame can show above the date. This suggests a caption for every folder by leaving out what
adds nothing:

- the Pictures folder, libraries ("Andy's Photos") and year folders ("2014")
- generic names: Phone, Camera Roll, DCIM, 100CANON, date-code folders such as 201403_a
- dates in the name ("- March 2014", "2006 - 2007", "6th Dec 2014"): the frame shows the date

and keeping up to three meaningful levels, e.g. "Dunorlan Farm · Rennovation 2 · bed 3".
Folders left with nothing useful get no caption.

You can change or clear any caption on the Tidy up page; those choices are kept in
data/captions.json, by folder path (a folder that's moved or renamed gets a fresh
suggestion). The captions go to the frame with "Send choices to the frame", as the file
Photo Frame/captions.txt: one line per caption, "caption<TAB>id,id,id...".
"""

import hashlib
import json
import os
import re

import framedates

FILE = "frame-captions.txt"       # in the data folder, sent to OneDrive as Photo Frame/captions.txt
EDITS = "captions.json"           # your changes, by folder path ("" = no caption)
FRAME_FOLDER = framedates.FRAME_FOLDER
FRAME_FILE = "captions.txt"
MAX_LEVELS = 3
MAX_LEN = 80

LIBRARY = re.compile(r"['’]s (photos|pictures)$", re.I)
YEARISH = re.compile(r"^\s*(?:19|20)[0-9]{2}(?:\s*[-–/]\s*(?:(?:19|20)?[0-9]{2}))?\s*$")
DATE_CODE = re.compile(r"^\s*(?:(?:19|20)[0-9]{2}[-_ .]?[0-9]{2}(?:[-_ .]?[0-9]{2})?(?:[_ -]?[a-z0-9]{1,3})?|[0-9]{6,8}(?:[_ -]?[a-z0-9]{1,3})?)\s*$", re.I)
CAMERA_FOLDER = re.compile(r"^\d{3}[A-Z_][A-Z0-9_]{3,4}$", re.I)     # 100CANON, 101NCD90, 100APPLE
GENERIC = {
    "pictures", "photos", "photo", "pics", "images", "image", "phone", "phones", "mobile", "camera",
    "camera roll", "camera uploads", "mobile uploads", "dcim", "misc", "miscellaneous", "other",
    "others", "various", "unsorted", "sort", "to sort", "new folder", "untitled", "export", "exports",
    "exported", "edited", "edits", "originals", "original", "raw", "jpeg", "jpg", "nef", "heic",
    "upload", "uploads", "from phone", "screenshots", "whatsapp images", "whatsapp", "saved pictures",
    "downloads", "backup", "backups", "old", "new", "temp", "tmp", "best", "selected", "selection",
    "favourites", "favorites", "shared", "shared pictures", "shared photos",
}
# Dates inside a name, removed before anything else (most specific first)
YEAR_RANGE = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}\s*(?:[-–/]|to)\s*(?:(?:19|20)[0-9]{2}|[0-9]{2})(?![0-9])", re.I)
DATE_PATTERNS = [framedates.NAME_DATE, framedates.EIGHT, YEAR_RANGE, framedates.DAY_MONTH_YEAR,
                 framedates.YEAR_MONTH, framedates.MONTH_YEAR, framedates.MONTH_YY, framedates.YEAR]
# Left-over joining words and punctuation at either end, e.g. "Skiing in Flaine -"
DANGLING = re.compile(r"^(?:[\s\-–—_,.;:&+/|]|\b(?:and|in|of|at|on|from|to)\b)+|(?:[\s\-–—_,.;:&+/|(]|\b(?:and|in|of|at|on|from|to)\b)+$", re.I)
EMPTY_BRACKETS = re.compile(r"[(\[]\s*[)\]]")


def _clean(part: str) -> str:
    """One folder name with dates and left-over punctuation taken out."""
    s = part.replace("\t", " ").strip()
    for pattern in DATE_PATTERNS:
        s = pattern.sub(" ", s)
    s = EMPTY_BRACKETS.sub(" ", s)
    prev = None
    while prev != s:
        prev = s
        s = DANGLING.sub("", s).strip()
        s = EMPTY_BRACKETS.sub(" ", s).strip()
    s = re.sub(r"\s{2,}", " ", s)
    if s.count("(") != s.count(")"):
        s = s.replace("(", "").replace(")", "").strip()
    return s


def _useful(part: str) -> bool:
    low = part.lower().strip()
    if not low or low in GENERIC:
        return False
    if LIBRARY.search(low) or YEARISH.match(low) or DATE_CODE.match(low) or CAMERA_FOLDER.match(part.strip()):
        return False
    return True


def suggest(folder_path: str) -> str:
    """A caption for photos in this folder ("Pictures/Andy's Photos/2014/Skiing in Flaine - March
    2014" -> "Skiing in Flaine"), or "" if its name says nothing useful."""
    parts = [p for p in (folder_path or "").split("/")][1:]   # the first is the Pictures folder
    kept = []
    for part in parts:
        if not _useful(part):
            continue
        c = _clean(part)
        if _useful(c) and not c.isdigit() and re.search(r"[A-Za-z]", c):
            kept.append(c)
    return tidy(" · ".join(kept[-MAX_LEVELS:]))


def tidy(caption: str) -> str:
    """A caption as the frame gets it: one line, no tabs, not too long."""
    s = re.sub(r"\s+", " ", (caption or "").replace("\t", " ")).strip()
    return s if len(s) <= MAX_LEN else s[:MAX_LEN - 1].rstrip() + "…"


def load_edits(data_dir: str) -> dict:
    try:
        with open(os.path.join(data_dir, EDITS), encoding="utf-8") as f:
            data = json.load(f)
        return {str(k): tidy(str(v)) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_edits(data_dir: str, edits: dict) -> None:
    path = os.path.join(data_dir, EDITS)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(edits, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def folders(store, data_dir: str) -> list:
    """Every folder with photos: how many, the suggested caption and the one that will be sent."""
    edits = load_edits(data_dir)
    rows = store.query("SELECT folder, COUNT(*) AS n FROM photos GROUP BY folder")
    out = []
    for r in rows:
        s = suggest(r["folder"])
        edited = r["folder"] in edits
        out.append({"folder": r["folder"], "photos": r["n"], "suggested": s,
                    "caption": edits[r["folder"]] if edited else s, "edited": edited})
    out.sort(key=lambda f: (-f["photos"], f["folder"].lower()))
    return out


def build(store, data_dir: str) -> dict:
    """Works out every photo's caption and saves the file for sending to the frame."""
    edits = load_edits(data_dir)
    cache, groups = {}, {}
    for r in store.query("SELECT id, folder FROM photos"):
        folder = r["folder"]
        if folder not in cache:
            cache[folder] = edits[folder] if folder in edits else suggest(folder)
        caption = cache[folder]
        if caption:
            groups.setdefault(caption, []).append(r["id"])
    lines = [f"{c}\t{','.join(sorted(ids))}" for c, ids in sorted(groups.items())]
    text = "\n".join(lines) + ("\n" if lines else "")
    path = os.path.join(data_dir, FILE)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    fp = hashlib.sha1(text.encode()).hexdigest()
    store.set_meta("captions_fp", fp)
    return {"photos": sum(len(v) for v in groups.values()), "captions": len(groups), "fingerprint": fp}


def send(od, store, data_dir: str, progress=None) -> int | None:
    """Sends the captions to the frame (Photo Frame/captions.txt). Returns how many photos have
    one, or None if nothing's been worked out yet (the frame's captions are left as they are)."""
    path = os.path.join(data_dir, FILE)
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if progress:
        progress("Sending event names to the frame…")
    od.write_text(FRAME_FOLDER, FRAME_FILE, text)
    store.set_meta("captions_sent", hashlib.sha1(text.encode()).hexdigest())
    return sum(len(line.split("\t", 1)[1].split(",")) for line in text.splitlines() if "\t" in line)
