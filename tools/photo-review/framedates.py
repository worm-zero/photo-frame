"""Dates for the photo frame, for photos OneDrive hasn't dated.

The frame knows a photo's date (for "this month in past years" and the date on screen) only
from OneDrive's date taken. For photos without one, this works out the best date it can and
sends it to the frame in a small file next to the hidden list (OneDrive: Photo Frame/
dates.txt). Photos themselves aren't changed. In order of preference:

1. the date taken read from the file itself (see filedates.py): exact
2. a date in the file name, e.g. IMG_20220501_123456.jpg: exact
3. a month (and year) in the folder name, e.g. "Thailand August 2007", "Andy & Helen Wedding
   6th Dec 2014", "Planes Trains Ped and a Boat Sept17", "Christmas 2004 cottage": the photo
   was probably taken then. The frame shows these as "August 2007" (no made-up day), unless
   the folder name gives the day too. A year on its own ("Koh Lanta 2004") gives no month.

Lines are "id<TAB>yyyy-MM-dd" or "id<TAB>yyyy-MM".
"""

import hashlib
import os
import re
from datetime import date

FILE = "frame-dates.txt"          # in the data folder, sent to OneDrive as Photo Frame/dates.txt
FRAME_FOLDER = "Photo Frame"
FRAME_FILE = "dates.txt"

MONTHS = {m: i for i, names in enumerate([
    (), ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",),
    ("jun", "june"), ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"),
    ("oct", "october"), ("nov", "november"), ("dec", "december")]) for m in names}
MONTH_WORD = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
# "6th Dec 2014", "24 May 2013", "8 December 2014"
DAY_MONTH_YEAR = re.compile(r"(?<![0-9])([0-3]?[0-9])(?:st|nd|rd|th)?\s+" + MONTH_WORD + r"\.?\s+((?:19|20)[0-9]{2})(?![0-9])", re.I)
# "August 2007", "Feb 2015", "May 2007" (four-digit year)
MONTH_YEAR = re.compile(r"(?<![a-z])" + MONTH_WORD + r"\.?\s*((?:19|20)[0-9]{2})(?![0-9])", re.I)
# "Sept17", "Aug'09" (two-digit year joined to the month); only used if there's no four-digit year
MONTH_YY = re.compile(r"(?<![a-z])" + MONTH_WORD + r"(?:'|\.)?([0-9]{2})(?![0-9])", re.I)
# "2005 Jan", "Party 2010 May" (year before the month)
YEAR_MONTH = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})\s+" + MONTH_WORD + r"(?![a-z])", re.I)
# "02102016" (day, month, year) or "20161002" (year, month, day)
EIGHT = re.compile(r"(?<![0-9])([0-9]{8})(?![0-9])")
# "110409" (day, month, two-digit year): only trusted when it agrees with a year folder above
SIX = re.compile(r"(?<![0-9])([0-3][0-9])([01][0-9])([0-9]{2})(?![0-9])")
# Occasions that fix the month (not the day: photos often span a few days)
OCCASIONS = [(re.compile(r"new year'?s? ?day", re.I), 1), (re.compile(r"new year'?s? ?eve", re.I), 12),
             (re.compile(r"christmas|xmas|boxing day", re.I), 12), (re.compile(r"hallowe'?en", re.I), 10),
             (re.compile(r"bonfire night|guy fawkes", re.I), 11), (re.compile(r"valentine", re.I), 2)]
YEAR = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})(?![0-9])")
NAME_DATE = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12][0-9]|3[01])(?![0-9])")


def _month(word: str) -> int:
    w = word.lower()
    return MONTHS["sep"] if w.startswith("sep") else MONTHS[w[:3]]


def _ok(y: int, m: int, d: int | None = None) -> str | None:
    try:
        when = date(y, m, d or 1)
    except ValueError:
        return None
    if not (1900 <= y <= date.today().year) or when > date.today():
        return None
    return when.isoformat() if d else f"{y:04d}-{m:02d}"


def _year2(s: str) -> int:
    if len(s) == 4:
        return int(s)
    yy = int(s)
    return 2000 + yy if 2000 + yy <= date.today().year else 1900 + yy  # "Jun 98" is 1998


def from_folder_name(name: str, year_hint: int | None = None) -> str | None:
    """A date (yyyy-MM-dd or yyyy-MM) from one folder's name, or None."""
    m = DAY_MONTH_YEAR.search(name)
    if m:
        return _ok(int(m.group(3)), _month(m.group(2)), int(m.group(1)))
    for d8 in EIGHT.findall(name):
        a, b = int(d8[:4]), int(d8[4:])
        if 1900 <= a <= date.today().year and _ok(a, int(d8[4:6]), int(d8[6:])):
            return _ok(a, int(d8[4:6]), int(d8[6:]))
        if 1900 <= b <= date.today().year and _ok(b, int(d8[2:4]), int(d8[:2])):
            return _ok(b, int(d8[2:4]), int(d8[:2]))
    if year_hint:
        for dd, mm, yy in SIX.findall(name):
            if 2000 + int(yy) == year_hint or 1900 + int(yy) == year_hint:
                d = _ok(year_hint, int(mm), int(dd))
                if d:
                    return d
    m = MONTH_YEAR.search(name)
    if m:
        return _ok(int(m.group(2)), _month(m.group(1)))
    m = YEAR_MONTH.search(name)
    if m:
        return _ok(int(m.group(1)), _month(m.group(2)))
    if not YEAR.search(name):
        m = MONTH_YY.search(name)
        if m:
            return _ok(_year2(m.group(2)), _month(m.group(1)))
    for pattern, month in OCCASIONS:
        if pattern.search(name):
            y = YEAR.search(name)
            year = int(y.group(1)) if y else year_hint
            if year:
                return _ok(year, month)
    return None


RESET_DATES = {"1970-01-01", "1980-01-01"}


def from_file_name(name: str) -> str | None:
    m = NAME_DATE.search(name)
    if m:
        d = _ok(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d and d not in RESET_DATES:
            return d
    return None


def from_folders(folder_path: str) -> str | None:
    """A date from the photo's folders, nearest first. Ignored if a folder nearer the photo
    names a different year (e.g. "Christmas 2004/2005 return trip")."""
    parts = [p for p in folder_path.split("/") if p]
    for i in range(len(parts) - 1, 0, -1):
        hint = None
        for above in reversed(parts[:i + 1]):
            y = YEAR.search(above)
            if y:
                hint = int(y.group(1))
                break
        d = from_folder_name(parts[i], hint)
        if d:
            nearer_years = {int(y) for p in parts[i + 1:] for y in YEAR.findall(p)}
            if nearer_years and nearer_years != {int(d[:4])}:
                return None
            return d
    return None


def best_date(file_date: str | None, folder_path: str, name: str) -> tuple[str | None, str]:
    """(date for the frame, where it came from). The photo's own date (from the file, or its
    file name) wins when it has a month and agrees with the folder's year; the folder's date
    is used when the photo's own date is missing, only a year, or from a different year (a scan
    of a 1972 print made in 2012 carries the 2012 scan date)."""
    own, source = None, ""
    if file_date and len(file_date) >= 7:
        own, source = file_date, "file"
    else:
        n = from_file_name(name)
        if n:
            own, source = n, "file name"
    folder = from_folders(folder_path)
    if folder and (own is None or own[:4] != folder[:4]):
        return folder, "folder name"
    if own:
        return own, source
    return None, ""


def for_photo(folder_path: str, name: str) -> tuple[str | None, str]:
    return best_date(None, folder_path, name)


def build(photos: list, onedrive_undated: set, data_dir: str) -> dict:
    """Works out dates for the photos OneDrive hasn't dated and saves them for sending to the
    frame. photos: the photo list (after dates read from files were filled in). Returns counts."""
    lines, counts = [], {"file": 0, "file name": 0, "folder name": 0, "none": 0}
    for p in photos:
        if p["id"] not in onedrive_undated:
            continue
        d, source = best_date(p.get("taken"), p.get("folder") or "", p.get("name") or "")
        if d:
            lines.append(f"{p['id']}\t{d}")
            counts[source] += 1
        else:
            counts["none"] += 1
    text = "\n".join(sorted(lines)) + ("\n" if lines else "")
    path = os.path.join(data_dir, FILE)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    counts["fingerprint"] = fingerprint(text)
    return counts


def fingerprint(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


def current(data_dir: str) -> str:
    try:
        with open(os.path.join(data_dir, FILE), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def send(od, store, data_dir: str, progress=None) -> int | None:
    """Sends the dates to the frame (Photo Frame/dates.txt). Returns how many, or None if there's
    nothing worked out yet (Update the photo list first): the frame's dates are left as they are."""
    if not os.path.exists(os.path.join(data_dir, FILE)):
        return None
    text = current(data_dir)
    if progress:
        progress("Sending dates to the frame…")
    od.write_text(FRAME_FOLDER, FRAME_FILE, text)
    store.set_meta("dates_sent", fingerprint(text))
    return sum(1 for line in text.splitlines() if line.strip())
