"""Dates taken read from the photos themselves, for photos OneDrive hasn't given a date.

OneDrive reads a photo's date taken from its camera details, but misses some: scans and
edited pictures often keep the date somewhere else (in XMP, which Windows reads), and newly
uploaded photos can take a while to be processed. For those, this reads the start of each
file and looks for the date taken in the same places Windows does. Only the date taken is
used, never the file's created or modified date (that's often just when it was copied).

Results are remembered in data/file-dates.json (by photo and size), so each photo is read
once; a photo that's changed is read again.
"""

import io
import json
import os
import re
import threading
import time
from datetime import date

import requests

from duplicates import parallel
from onedrive import OneDrive, q

CACHE = "file-dates.json"
HEAD = "bytes=0-262143"
_lock = threading.Lock()

# XMP dates (as attributes or elements): exif:DateTimeOriginal, photoshop:DateCreated, xmp:CreateDate
XMP_DATE = re.compile(
    rb"(?:exif:DateTimeOriginal|photoshop:DateCreated|xmp:CreateDate)"
    rb"(?:\s*=\s*[\"']|>)\s*((?:19|20)\d\d)-(\d\d)(?:-(\d\d))?"
)
EXIF_DATE = re.compile(r"^((?:19|20)\d\d)[:\-/](\d\d)[:\-/](\d\d)")


def _key(photo: dict) -> str:
    return f"{photo['id']}|{photo.get('size')}"


def _valid(y: str, m: str, d: str = "01") -> str | None:
    try:
        when = date(int(y), int(m), int(d or "01"))
    except ValueError:
        return None
    if not (1900 <= when.year <= date.today().year):
        return None
    return when.isoformat()


def date_from_bytes(data: bytes) -> str | None:
    """The date taken (YYYY-MM-DD) in the start of a photo file, or None."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        exif = img.getexif()
        sub = exif.get_ifd(0x8769)  # the camera-details part
        for tag in (36867, 36868):  # DateTimeOriginal, DateTimeDigitized
            v = sub.get(tag)
            if isinstance(v, bytes):
                v = v.decode("ascii", "ignore")
            m = EXIF_DATE.match(str(v or "").strip())
            if m:
                found = _valid(*m.groups())
                if found:
                    return found
    except Exception:  # noqa: BLE001 - not a picture PIL can read from its start: try XMP
        pass
    m = XMP_DATE.search(data)
    if m:
        return _valid(m.group(1).decode(), m.group(2).decode(), (m.group(3) or b"01").decode())
    return None


def _jpeg_header_complete(data: bytes) -> bool:
    pos, n = 2, len(data)
    while pos + 4 <= n and data[pos] == 0xFF:
        if data[pos + 1] == 0xDA:
            return True
        pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    return False


def _read_start(od: OneDrive, item_id: str) -> bytes:
    """The first 256 KB of a file; for a JPEG whose details run past that, up to 4 MB."""
    url = f"/me/drive/items/{q(item_id)}/content"
    r = od.request("GET", url, headers={"Range": HEAD}, allow_redirects=True)
    if r.status_code not in (200, 206):
        r.raise_for_status()
    data = r.content
    if data[:2] == b"\xff\xd8" and r.status_code == 206 and not _jpeg_header_complete(data):
        r = od.request("GET", url, headers={"Range": "bytes=0-4194303"}, allow_redirects=True)
        if r.status_code in (200, 206):
            data = r.content
    return data


def load(data_dir: str) -> dict:
    try:
        with open(os.path.join(data_dir, CACHE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(data_dir: str, cache: dict):
    path = os.path.join(data_dir, CACHE)
    tmp = path + ".part"
    for attempt in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cache, f)
            os.replace(tmp, path)
            return
        except OSError:
            time.sleep(0.5 * (attempt + 1))


def fill(od: OneDrive, photos: list, data_dir: str, progress=None) -> int:
    """For photos without a date taken, reads the date from the file itself and fills in
    'taken' and 'year'. Returns how many photos got a date this way."""
    report = progress or (lambda *a: None)
    with _lock:
        cache = load(data_dir)
        undated = [p for p in photos if not p.get("taken")]
        todo = [p for p in undated if _key(p) not in cache]
        if todo:
            done = 0
            changed = False
            for p, found, err in parallel(todo, lambda p: date_from_bytes(_read_start(od, p["id"]))):
                if p is None:  # stopped: lost the connection
                    break
                done += 1
                if err is None:
                    cache[_key(p)] = found or ""
                    changed = True
                elif isinstance(err, requests.HTTPError) and err.response is not None and err.response.status_code == 404:
                    cache[_key(p)] = ""  # gone since the listing
                    changed = True
                report(f"Reading dates from photos OneDrive hasn't dated… {done:,} of {len(todo):,}", done, len(todo))
                if changed and done % 200 == 0:
                    _save(data_dir, cache)
            if changed:
                _save(data_dir, cache)
        dated = 0
        for p in undated:
            found = cache.get(_key(p))
            if found:
                p["taken"] = found
                p["year"] = found[:4]
                dated += 1
        return dated
