"""Events in phone photos: trips and busy days, suggested for naming and filing.

Since about 2014 most photos have gone straight into <year>/Phone rather than an event folder.
This looks through photos in folders without an event name (see captions.py) and suggests:

- trips: photos taken away from home. Home is where that library's photos were taken on the
  most different days in the three months either side (OneDrive keeps each photo's location,
  if the phone recorded one), so a house move is followed. Days with no photos don't end a trip,
  up to MAX_GAP_DAYS in a row; a day with two or more photos taken at home does. Days whose
  photos have no location join a trip only if it carries on within MAX_GAP_DAYS of the last day
  away. Trips over a month long are flagged for checking.
- busy days: a day (or a run of days) with at least BUSY_DAY photos at home or with no location,
  e.g. a party or Christmas.
- in years where hardly any photos have a location: runs of days with photos close together.

Nothing is moved unless you name an event, tick it and confirm. A filed event goes into its own
folder in the year it started: <library>/<year>/<name> - <Month year>, like the older folders,
so it gets its event name on the frame too. Videos in the same folders from the same days go
with it (if OneDrive has a date for them).

Place names (optional) come from OpenStreetMap: one look-up per trip, at most one a second,
remembered in data/places.json.
"""

import json
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import date, timedelta

import requests

import captions
import filedates
import framedates
from duplicates import PERSON_RE

AWAY_KM = 40           # further than this from home counts as away
MAX_GAP_DAYS = 4       # days in a row with no photos at all that a trip can have
MIN_TRIP_PHOTOS = 8    # fewer than this isn't suggested
BUSY_DAY = 20          # photos in a day at home for it to count as an event
DATES_ONLY_MIN = 25    # photos for a run of days to count, in years without locations
DATES_ONLY_DAYS = 10   # ...and at most this many days long
DATES_ONLY_PER_DAY = 4 # ...with at least this many photos a day on average
LONG_TRIP_DAYS = 30    # longer "trips" are flagged for checking
HOME_WINDOW_DAYS = 90  # home is worked out from the photos within this many days either side
LOCATED_ENOUGH = 0.2   # a year needs this share of photos with a location to use locations
CELL = 0.05            # degrees (about 5 km) when finding home
PLACES = "places.json"
NOMINATIM = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = "photo-review-tool/1.0 (personal photo tidying; contact: none)"
OCCASIONS = {(12, 25): "Christmas", (12, 24): "Christmas Eve", (12, 26): "Boxing Day",
             (12, 31): "New Year's Eve", (1, 1): "New Year's Day", (11, 5): "Bonfire Night",
             (10, 31): "Halloween"}
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December"]   # not strftime: that follows the computer's language
BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\t\r\n]')
_places_lock = threading.Lock()


def km(a, b) -> float:
    """Distance between two (lat, lon) points."""
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(min(1, math.sqrt(h)))


def _day(text) -> date | None:
    try:
        d = date.fromisoformat((text or "")[:10])
    except ValueError:
        return None
    return d if 1990 <= d.year <= date.today().year else None


def _location(it):
    loc = it.get("location") or {}
    lat, lon = loc.get("latitude"), loc.get("longitude")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None
    if abs(lat) < 0.01 and abs(lon) < 0.01:   # "0, 0": no real location
        return None
    return (float(lat), float(lon))


def _median_point(points):
    lats = sorted(p[0] for p in points)
    lons = sorted(p[1] for p in points)
    return (lats[len(lats) // 2], lons[len(lons) // 2])


def candidates(root_id, folders, items, data_dir):
    """Photos (and videos) in people's libraries, in folders without an event name.
    Returns {library path: [photo dicts]} and counts."""
    edits = captions.load_edits(data_dir)
    file_dates = filedates.load(data_dir)
    path_cache, caption_cache = {}, {}

    def path_of(fid):
        if fid in path_cache:
            return path_cache[fid]
        out, cur, guard = [], fid, 0
        while cur is not None and cur in folders and cur != root_id and guard < 64:
            out.append(folders[cur][0])
            cur, guard = folders[cur][1], guard + 1
        path_cache[fid] = "/".join(reversed(out))
        return path_cache[fid]

    libraries = defaultdict(list)
    counts = Counter()
    # Existing event folders in each library (for adding photos you missed to one of them)
    targets = defaultdict(list)
    for fid in folders:
        path = path_of(fid)
        parts = path.split("/")
        if len(parts) < 3 or not PERSON_RE.search(parts[1]):
            continue
        if path not in caption_cache:
            caption_cache[path] = edits[path] if path in edits else captions.suggest(path)
        if caption_cache[path]:
            targets["/".join(parts[:2])].append("/".join(parts[2:]))
    for t in targets.values():
        t.sort(key=lambda p: (p.split("/")[0] if re.fullmatch(r"(19|20)\d\d", p.split("/")[0]) else "0000", p.lower()),
               reverse=True)
    for it in items:
        if "file" not in it or "deleted" in it:
            continue
        is_video = "video" in it
        mime = (it.get("file") or {}).get("mimeType") or ""
        if not is_video and not (mime.startswith("image/") or "image" in it or "photo" in it):
            continue
        parent = (it.get("parentReference") or {}).get("id")
        path = path_of(parent)
        parts = path.split("/")
        if len(parts) < 2 or not PERSON_RE.search(parts[1]):
            continue
        if path not in caption_cache:
            caption_cache[path] = edits[path] if path in edits else captions.suggest(path)
        if caption_cache[path]:
            continue                                   # already in a named event folder
        taken = ((it.get("photo") or {}).get("takenDateTime") or "")
        d = _day(taken)
        if d is None and not is_video:
            ft = filedates.lookup(file_dates, it)
            d = _day(ft) if len(ft) >= 10 else None
        if d is None and is_video:
            # A date in the name (VID_20190812_...), else the file's modified date, but only if it
            # fits the year folder it's in (a copied video's modified date is when it was copied).
            m = framedates.NAME_DATE.search(it.get("name") or "")
            d = _day(f"{m.group(1)}-{m.group(2)}-{m.group(3)}") if m else None
            if d is None:
                lm = _day(((it.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or ""))
                folder_year = next((p for p in parts[2:3] if re.fullmatch(r"(19|20)\d\d", p)), None)
                d = lm if lm and folder_year and str(lm.year) == folder_year else None
        lib = "/".join(parts[:2])
        if d is None:
            counts["undated"] += not is_video
            continue
        loc = None if is_video else _location(it)
        libraries[lib].append({"id": it["id"], "name": it.get("name", ""), "folder": path, "parent": parent,
                               "day": d, "loc": loc, "video": is_video})
        if not is_video:
            counts["photos"] += 1
            counts["located"] += loc is not None
        else:
            counts["videos"] += 1
    return libraries, counts, targets


def _homes(photos):
    """Where home was at any date: the ~5 km square with photos on the most different days
    within HOME_WINDOW_DAYS either side (so a busy holiday can't outweigh everyday life, and a
    house move is followed). Worked out once per month; falls back to the whole library."""
    cell_days = defaultdict(set)                      # month (year, month) -> {(day, cell)}
    every = Counter()
    seen = set()
    for p in photos:
        if p["loc"]:
            cell = (round(p["loc"][0] / CELL), round(p["loc"][1] / CELL))
            if (p["day"], cell) not in seen:
                seen.add((p["day"], cell))
                cell_days[(p["day"].year, p["day"].month)].add((p["day"], cell))
                every[cell] += 1
    if not every:
        return lambda d: None
    fallback = every.most_common(1)[0][0]
    cache = {}

    def home(d):
        k = (d.year, d.month)
        if k not in cache:
            mid = date(d.year, d.month, 15)
            counts = Counter()
            for dy in range(-4, 5):                   # months either side, filtered by days below
                y, m = divmod(d.year * 12 + d.month - 1 + dy, 12)
                for day, cell in cell_days.get((y, m + 1), ()):
                    if abs((day - mid).days) <= HOME_WINDOW_DAYS:
                        counts[cell] += 1
            cell = counts.most_common(1)[0][0] if sum(counts.values()) >= 10 else fallback
            cache[k] = (cell[0] * CELL, cell[1] * CELL)
        return cache[k]
    return home


def _event(kind, days, lib):
    photos = [p for d in days for p in d["photos"]]
    start, end = min(d["day"] for d in days), max(d["day"] for d in days)
    away = [p["loc"] for p in photos if p["loc"] and p.get("away")]
    located = [p["loc"] for p in photos if p["loc"]]
    centre = _median_point(away or located) if (away or located) else None
    stills = [p for p in photos if not p["video"]]
    step = max(1, len(stills) // 6)
    return {"key": f"{lib}|{start.isoformat()}|{kind}", "kind": kind, "library": lib,
            "start": start.isoformat(), "end": end.isoformat(), "days": (end - start).days + 1,
            "photos": len(stills), "videos": len(photos) - len(stills),
            "ids": [p["id"] for p in photos], "folders": [p["folder"] for p in photos],
            "items": [[p["id"], p["day"].isoformat(), 1 if p["video"] else 0, p["name"]] for p in photos], "samples": [p["id"] for p in stills[::step][:6]],
            "centre": centre, "located": len(located), "place": "",
            "long": kind == "trip" and (end - start).days + 1 > LONG_TRIP_DAYS,
            "suggested": OCCASIONS.get((start.month, start.day), "") if kind == "day" else ""}


def find(libraries) -> list:
    """Suggested events, newest first."""
    out = []
    for lib, photos in libraries.items():
        home = _homes(photos)
        days = defaultdict(list)
        for p in photos:
            days[p["day"]].append(p)
        located_share = defaultdict(lambda: [0, 0])
        for p in photos:
            if not p["video"]:
                s = located_share[p["day"].year]
                s[0] += 1
                s[1] += p["loc"] is not None
        uses_location = {y: (s[1] / s[0] if s[0] else 0) >= LOCATED_ENOUGH for y, s in located_share.items()}

        # Each day: away, home or unknown (no located photos, or a year without locations)
        info = []
        for d in sorted(days):
            ps = days[d]
            h = home(d)
            state = "unknown"
            if uses_location.get(d.year) and h:
                located = [p for p in ps if p["loc"]]
                for p in located:
                    p["away"] = km(p["loc"], h) > AWAY_KM
                away = sum(p["away"] for p in located)
                if located and away * 2 > len(located):
                    state = "away"
                elif len(located) - away >= 2:      # one stray home-located photo isn't enough
                    state = "home"
            info.append({"day": d, "state": state, "photos": ps, "uses_location": uses_location.get(d.year, False)})

        used = set()
        # Trips: away days, with up to MAX_GAP_DAYS empty days between; a home day ends one.
        trips, trip, pending = [], [], []

        def close():
            if trip:
                trips.append(list(trip))

        for di in info:
            # Measured from the last day actually away, so days without a location can't
            # chain separate trips together.
            last = trip[-1]["day"] if trip else None
            near = last is not None and (di["day"] - last).days <= MAX_GAP_DAYS + 1
            if di["state"] == "away":
                if near:
                    trip.extend(pending)
                    trip.append(di)
                else:
                    close()
                    trip = [di]
                pending = []
            elif di["state"] == "unknown" and near:
                pending.append(di)          # joins only if the trip carries on after it
            else:
                close()
                trip, pending = [], []
        close()
        for t in trips:
            e = _event("trip", t, lib)
            if e["photos"] >= MIN_TRIP_PHOTOS:
                out.append(e)
                used.update(id(x) for x in t)

        # Busy days at home (or with no location), joined when on consecutive days
        run = []
        for di in info:
            if id(di) in used:
                continue
            stills = sum(not p["video"] for p in di["photos"])
            busy = stills >= BUSY_DAY
            if busy and run and (di["day"] - run[-1]["day"]).days == 1:
                run.append(di)
            else:
                if run:
                    out.append(_event("day", run, lib))
                    used.update(id(x) for x in run)
                run = [di] if busy else []
        if run:
            out.append(_event("day", run, lib))
            used.update(id(x) for x in run)

        # Years with hardly any locations: runs of days with photos close together
        run = []
        for di in info:
            if id(di) in used or di["uses_location"]:
                if run:
                    _dates_only(run, lib, out)
                run = []
                continue
            if run and ((di["day"] - run[-1]["day"]).days > 2 or (di["day"] - run[0]["day"]).days >= DATES_ONLY_DAYS):
                _dates_only(run, lib, out)
                run = []
            run.append(di)
        if run:
            _dates_only(run, lib, out)
    out.sort(key=lambda e: (e["start"], e["library"]), reverse=True)
    return out


def _dates_only(run, lib, out):
    stills = sum(not p["video"] for d in run for p in d["photos"])
    span = (run[-1]["day"] - run[0]["day"]).days + 1
    if len(run) >= 2 and stills >= DATES_ONLY_MIN and stills >= DATES_ONLY_PER_DAY * span:
        out.append(_event("dates", run, lib))


# ---- Place names (optional) ----

def _load_places(data_dir):
    try:
        with open(os.path.join(data_dir, PLACES), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_places(data_dir, places):
    path = os.path.join(data_dir, PLACES)
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(places, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _place_name(address: dict) -> str:
    for k in ("village", "town", "city", "hamlet", "suburb", "municipality", "county", "state", "country"):
        if address.get(k):
            return str(address[k])
    return ""


def add_places(events, data_dir, progress=None, stop=lambda: False):
    """Fills in a suggested place name for each trip, from OpenStreetMap (remembered)."""
    with _places_lock:
        places = _load_places(data_dir)
        trips = [e for e in events if e["kind"] == "trip" and e["centre"]]
        asked = failed = 0
        last = 0.0
        for i, e in enumerate(trips, 1):
            k = f"{e['centre'][0]:.2f},{e['centre'][1]:.2f}"
            if k not in places:
                if stop() or failed >= 3:
                    continue
                wait = 1.1 - (time.time() - last)
                if wait > 0:
                    time.sleep(wait)
                last = time.time()
                try:
                    r = requests.get(NOMINATIM, params={"format": "jsonv2", "lat": e["centre"][0], "lon": e["centre"][1],
                                                        "zoom": 12, "accept-language": "en-GB"},
                                     headers={"User-Agent": USER_AGENT}, timeout=20)
                    if r.status_code == 200:
                        places[k] = _place_name(r.json().get("address") or {})
                        asked += 1
                    else:
                        failed += 1
                except (requests.RequestException, ValueError):
                    failed += 1
                if progress:
                    progress(f"Looking up place names… {i:,} of {len(trips):,}", i, len(trips))
            e["place"] = places.get(k, "")
            if e["place"] and not e["suggested"]:
                e["suggested"] = e["place"]
        if asked:
            _save_places(data_dir, places)
        return {"asked": asked, "failed": failed}


# ---- Filing ----

def folder_name(name: str, start: str) -> str:
    """The folder for an event: "Cornwall - August 2019", like the older folders (no date added
    if the name already has a year)."""
    clean = BAD_NAME_CHARS.sub(" ", name)
    clean = re.sub(r"\s+", " ", clean).strip().rstrip(". ")
    if not clean:
        return ""
    if re.search(r"(?<![0-9])(19|20)[0-9]{2}(?![0-9])", clean):
        return clean[:120].rstrip(". ")
    d = date.fromisoformat(start)
    return f"{clean[:100].rstrip('. ')} - {MONTH_NAMES[d.month - 1]} {d.year}"


def plan_moves(root_id, folders, items, chosen):
    """File moves for the events you named and ticked. chosen: [{"event": merged event, "name": ...,
    "target": an existing folder inside the library, or None for a new folder}]. Only photos still
    where they were when suggested are moved. Returns (moves, skipped, missing target folders)."""
    by_id = {it["id"]: it for it in items if "file" in it}
    path_cache = {}

    def path_of(fid):
        if fid in path_cache:
            return path_cache[fid]
        out, cur, guard = [], fid, 0
        while cur is not None and cur in folders and cur != root_id and guard < 64:
            out.append(folders[cur][0])
            cur, guard = folders[cur][1], guard + 1
        path_cache[fid] = "/".join(reversed(out))
        return path_cache[fid]

    # Names already in each destination folder (if it exists)
    existing = defaultdict(set)
    for it in items:
        parent = (it.get("parentReference") or {}).get("id")
        existing[path_of(parent).lower()].add((it.get("name") or "").lower())
    for fid, (name, parent) in folders.items():
        existing[path_of(parent).lower()].add(name.lower())

    existing_folders = {path_of(f).lower() for f in folders}
    moves, skipped, missing = [], 0, []
    for c in chosen:
        e = c["event"]
        if c.get("target"):
            # Into a folder you chose, which must still be there (it isn't made again).
            dest = f"{e['library']}/{c['target']}"
            if dest.lower() not in existing_folders:
                missing.append(c["target"])
                skipped += len(e["ids"])
                continue
        else:
            dest = f"{e['library']}/{e['start'][:4]}/{folder_name(c['name'], e['start'])}"
        for pid, was in zip(e["ids"], e["folders"]):
            it = by_id.get(pid)
            if not it:
                skipped += 1
                continue
            now = path_of((it.get("parentReference") or {}).get("id"))
            if now != was:
                skipped += 1
                continue
            moves.append({"id": pid, "name": it.get("name", ""), "from": now, "to": dest,
                          "why": f"event: {c.get('target') or c['name']}", "size": it.get("size") or 0})
    for m in sorted(moves, key=lambda m: (m["to"].lower(), m["name"].lower())):
        taken = existing[m["to"].lower()]
        stem, ext = os.path.splitext(m["name"])
        new, n = m["name"], 2
        while new.lower() in taken:
            new, n = f"{stem} ({n}){ext}", n + 1
        taken.add(new.lower())
        m["new_name"] = new
    return moves, skipped, missing
