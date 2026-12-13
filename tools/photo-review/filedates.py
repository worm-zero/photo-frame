"""Dates taken read from the photos themselves, for photos OneDrive hasn't given a date.

OneDrive reads a photo's date taken from its camera details, but misses some: scans and
edited pictures often keep the date elsewhere (XMP or IPTC, which Windows reads), scanned
TIFFs keep their details at the end of the file, and newly uploaded photos can take a while
to be processed. For those, this reads the parts of each file that hold the details and
looks for a date taken. The file's modified date is never used (it's often just when the
file was copied).

Which date wins, when a photo has several: the moment the picture was taken (EXIF
DateTimeOriginal), then the date the content was created as recorded by the person or
software (IPTC Date Created, XMP photoshop:DateCreated, XMP exif:DateTimeOriginal), and only
then the date the file was made (XMP CreateDate, EXIF DateTimeDigitized, PNG Creation Time).
That differs slightly from Windows, which prefers xmp:CreateDate over the XMP content dates:
for a scanned print whose real date was added later (in Lightroom, say), this uses the real
date where Explorer would show the scan date. A scan with only scan-time dates gets the
scan date, as in Explorer. Dates from 1900 on are accepted, except the values cameras with
an unset clock record (1 January 1970 or 1980).

Results are remembered in data/file-dates.json (by photo and version), so each photo is
read once; a photo that's changed is read again.
"""

import io
import json
import os
import re
import struct
import threading
import time
from datetime import date

import requests

from duplicates import parallel
from onedrive import NotSignedIn, OneDrive, q

CACHE = "file-dates-v2.json"  # v2: dates keep their precision ("2007", "2007-08", "2007-08-14")
FIRST = 256 * 1024       # bytes read from the start of each file
BLOCK = 64 * 1024        # size of any further reads
MAX_EXTRA_READS = 6      # per file, for details further into it (TIFF scans, long JPEG headers)
_lock = threading.Lock()

# Kinds of date, best first (see the module notes).
ORDER = ["exif_original", "iptc_created", "xmp_ps_created", "xmp_exif_original",
         "xmp_create", "exif_digitized", "png_creation"]
RESET_DATES = {"1970-01-01", "1980-01-01"}  # what cameras with an unset clock record
XMP_PROPS = {
    "xmp_exif_original": rb"exif:DateTimeOriginal",
    "xmp_ps_created": rb"photoshop:DateCreated",
    "xmp_create": rb"(?:xmp|xap):CreateDate",
}
DATE_TEXT = re.compile(r"((?:19|20)[0-9][0-9])(?:[:\-/.]([0-9][0-9])(?:[:\-/.]([0-9][0-9]))?)?")


def key(item: dict) -> str:
    """A photo and its version: the content tag if known, otherwise its size."""
    return f"{item['id']}|{item.get('ctag') or item.get('cTag') or item.get('size')}"


def lookup(cache: dict, item: dict) -> str:
    """The date read from this photo's file (YYYY-MM-DD), or "" if none or not read yet."""
    return cache.get(key(item)) or ""


def _valid(y, m=None, d=None) -> str | None:
    """"YYYY-MM-DD", "YYYY-MM" or "YYYY" (as precise as the date given), or None. A month or day
    of "00" (date known only roughly) counts as missing."""
    m = None if m in (None, "", "00", 0) else m
    d = None if (m is None or d in (None, "", "00", 0)) else d
    try:
        when = date(int(y), int(m or 1), int(d or 1))
    except (ValueError, TypeError):
        return None
    if not (1900 <= when.year <= date.today().year) or (d and when.isoformat() in RESET_DATES):
        return None
    return when.isoformat() if d else (f"{when.year:04d}-{when.month:02d}" if m else f"{when.year:04d}")


def _parse(text) -> str | None:
    if isinstance(text, bytes):
        text = text.decode("ascii", "ignore")
    m = DATE_TEXT.match(str(text or "").strip().strip("\x00"))
    return _valid(*m.groups()) if m else None


# ---- Reading the file ----

class Reader:
    """The first part of a file, with further pieces fetched on demand (a few at most)."""

    def __init__(self, data: bytes, fetch=None, whole=False):
        self.blocks = {0: data}
        self.fetch = None if whole else fetch   # the whole file is already here
        self.extra = 0
        self.end = len(data) if (whole or len(data) < FIRST) else None  # where the file ends, once known

    def get(self, off: int, n: int) -> bytes:
        if off < 0 or n <= 0:
            return b""
        out = bytearray()
        while n > 0:
            if self.end is not None and off >= self.end:
                break
            piece = None
            for start, data in self.blocks.items():
                if start <= off < start + len(data):
                    piece = data[off - start:off - start + n]
                    break
            if piece is None:
                if not self.fetch or self.extra >= MAX_EXTRA_READS:
                    break
                self.extra += 1
                start = off - off % BLOCK
                data = self.fetch(start, BLOCK)
                if len(data) < BLOCK:
                    self.end = start + len(data)  # the file ends here
                if len(data) <= off - start:
                    break
                self.blocks[start] = data
                continue
            out += piece
            off += len(piece)
            n -= len(piece)
        return bytes(out)


def _read_file(od: OneDrive, item_id: str) -> Reader:
    url = f"/me/drive/items/{q(item_id)}/content"

    def get(start, n):
        r = od.request("GET", url, headers={"Range": f"bytes={start}-{start + n - 1}"}, allow_redirects=True)
        if r.status_code == 416:
            return r, b""
        if r.status_code not in (200, 206):
            r.raise_for_status()
        return r, r.content

    r, first = get(0, FIRST)
    if r.status_code == 200:
        return Reader(first, whole=True)  # the server sent the whole file: nothing more to fetch
    return Reader(first, lambda start, n: get(start, n)[1])


# ---- Finding the dates ----

def _from_exif_block(block: bytes, found: dict):
    """Dates from an EXIF block (a TIFF structure, with or without the "Exif\\0\\0" prefix)."""
    try:
        import warnings
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # damaged details are common in old files: just skip them
            exif = Image.Exif()
            exif.load(block)
            sub = exif.get_ifd(0x8769)
        for tag, kind in ((36867, "exif_original"), (36868, "exif_digitized")):
            if kind not in found:
                d = _parse(sub.get(tag))
                if d:
                    found[kind] = d
    except Exception:  # noqa: BLE001 - damaged or cut-off details: use what else there is
        pass


def _from_xmp(data: bytes, found: dict):
    for kind, prop in XMP_PROPS.items():
        if kind in found:
            continue
        m = re.search(prop + rb"""(?:\s*=\s*["']|>)\s*([0-9][0-9:\-T./ ]{3,25})""", data)
        if m:
            d = _parse(m.group(1))
            if d:
                found[kind] = d


def _from_iptc(data: bytes, found: dict):
    # IPTC record 2, dataset 55 (Date Created): 0x1C 0x02 0x37, 2-byte length, "YYYYMMDD".
    if "iptc_created" in found:
        return
    m = re.search(rb"\x1c\x02\x37\x00\x08((?:19|20)\d{6})", data)
    if m:
        v = m.group(1).decode()
        d = _valid(v[:4], v[4:6] if v[4:6] != "00" else None, v[6:8] if v[6:8] != "00" else None)
        if d:
            found["iptc_created"] = d


def _jpeg(r: Reader, found: dict):
    """Walks the JPEG's header segments (the details), reading only those that matter."""
    pos = 2
    for _ in range(64):
        head = r.get(pos, 4)
        if len(head) < 4 or head[0] != 0xFF:
            return
        if head[1] == 0xFF:  # fill byte before a marker
            pos += 1
            continue
        if head[1] == 0x01 or 0xD0 <= head[1] <= 0xD7:  # markers with no length
            pos += 2
            continue
        marker, length = head[1], struct.unpack(">H", head[2:4])[0]
        if marker in (0xDA, 0xD9):  # start of the picture itself: no more details
            return
        if marker in (0xE1, 0xED) and length > 2:  # APP1 (EXIF or XMP), APP13 (IPTC)
            seg = r.get(pos + 4, length - 2)
            if seg.startswith(b"Exif\x00\x00"):
                _from_exif_block(seg, found)
            elif b"<x:xmpmeta" in seg[:200] or seg.startswith(b"http://ns.adobe.com/xap/"):
                _from_xmp(seg, found)
            elif marker == 0xED:
                _from_iptc(seg, found)
        pos += 2 + length


def _tiff(r: Reader, found: dict):
    """TIFF-based files (scans, Nikon NEF and other raws): follows the directory, wherever it is."""
    hdr = r.get(0, 8)
    if len(hdr) < 8:
        return
    end = "<" if hdr[:2] == b"II" else ">"
    u16 = lambda b: struct.unpack(end + "H", b)[0]  # noqa: E731
    u32 = lambda b: struct.unpack(end + "I", b)[0]  # noqa: E731

    def entries(off):
        count_b = r.get(off, 2)
        if len(count_b) < 2:
            return {}
        count = min(u16(count_b), 500)
        raw = r.get(off + 2, count * 12)
        out = {}
        for i in range(len(raw) // 12):
            e = raw[i * 12:(i + 1) * 12]
            tag, typ, n = u16(e[0:2]), u16(e[2:4]), u32(e[4:8])
            out[tag] = (typ, n, e[8:12])
        return out

    def value(entry, limit=1 << 20):
        typ, n, val = entry
        size = n * {1: 1, 2: 1, 3: 2, 4: 4, 7: 1}.get(typ, 1)
        if size <= 4:
            return val[:size]
        return r.get(u32(val), min(size, limit))

    ifd0 = entries(u32(hdr[4:8]))
    if 0x8769 in ifd0:  # the camera-details directory
        sub = entries(u32(ifd0[0x8769][2]))
        for tag, kind in ((0x9003, "exif_original"), (0x9004, "exif_digitized")):
            if tag in sub and kind not in found:
                d = _parse(value(sub[tag], 64))
                if d:
                    found[kind] = d
    if 700 in ifd0:      # XMP
        _from_xmp(value(ifd0[700], 256 * 1024), found)
    if 33723 in ifd0:    # IPTC
        _from_iptc(value(ifd0[33723], 64 * 1024), found)


def _png(data: bytes, found: dict):
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        if kind in (b"tEXt", b"iTXt") and body.startswith(b"Creation Time\x00") and "png_creation" not in found:
            text = body.split(b"\x00")[-1].decode("latin-1", "ignore").strip()
            d = _parse(text)
            if not d:
                from email.utils import parsedate
                t = parsedate(text)
                d = _valid(t[0], t[1], t[2]) if t else None
            if d:
                found["png_creation"] = d
        elif kind == b"eXIf":
            _from_exif_block(body, found)
        elif kind == b"iTXt" and body.startswith(b"XML:com.adobe.xmp"):
            _from_xmp(body, found)
        if kind == b"IEND":
            break
        pos += 12 + length


def dates_in(r: Reader) -> dict:
    """Every kind of date found in the file, e.g. {"exif_original": "2002-07-14"}."""
    found: dict = {}
    start = r.get(0, 16)
    if start[:2] == b"\xff\xd8":
        _jpeg(r, found)
    elif start[:4] in (b"II*\x00", b"MM\x00*"):
        _tiff(r, found)
    elif start[:8] == b"\x89PNG\r\n\x1a\n":
        _png(r.blocks[0], found)
    first = r.blocks[0]
    # Anything else (HEIC and other formats), or details in an unexpected place: look for an
    # EXIF block, XMP and IPTC anywhere in what's been read.
    if not found.get("exif_original"):
        m = re.search(rb"Exif\x00\x00(?:MM\x00\*|II\*\x00)", first)
        if m:
            _from_exif_block(first[m.start():], found)
    _from_xmp(first, found)
    _from_iptc(first, found)
    return found


def best(found: dict) -> str | None:
    for kind in ORDER:
        if found.get(kind):
            return found[kind]
    return None


def date_from_bytes(data: bytes) -> str | None:
    """The best date taken in the start of a file (no further reads)."""
    return best(dates_in(Reader(data)))


# ---- Remembering and filling in ----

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


def fill(od: OneDrive, photos: list, data_dir: str, progress=None) -> dict:
    """For photos without a date taken, reads the date from the file itself and fills in
    'taken' and 'year'. Returns {"dated": n, "unread": n} (unread: couldn't be read this time)."""
    report = progress or (lambda *a: None)
    with _lock:
        cache = load(data_dir)
        undated = [p for p in photos if not p.get("taken")]
        todo = [p for p in undated if key(p) not in cache]
        unread = 0
        if todo:
            done = 0
            try:
                def work(p):
                    r = _read_file(od, p["id"])
                    try:
                        return best(dates_in(r))
                    except Exception:  # noqa: BLE001 - a damaged file: no date (read again if it changes)
                        return None

                for p, found, err in parallel(todo, work):
                    if p is None:  # lost the connection: the rest are read next time
                        break
                    done += 1
                    if err is None:
                        cache[key(p)] = found or ""
                    elif isinstance(err, requests.HTTPError) and err.response is not None \
                            and err.response.status_code in (403, 404, 410, 416):
                        cache[key(p)] = ""  # gone since the listing, not readable, or an empty file
                    else:
                        unread += 1
                    report(f"Reading dates from photos OneDrive hasn't dated… {done:,} of {len(todo):,}", done, len(todo))
                    if done % 200 == 0:
                        _save(data_dir, cache)
            finally:
                _save(data_dir, cache)  # keep what was read, even if signed out part-way
            unread += len(todo) - done
        dated = 0
        for p in undated:
            found = cache.get(key(p))
            if found:
                p["taken"] = found
                p["year"] = found[:4]
                dated += 1
        return {"dated": dated, "unread": unread}


__all__ = ["fill", "load", "lookup", "key", "date_from_bytes", "dates_in", "best", "Reader", "NotSignedIn"]
