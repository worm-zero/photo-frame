"""Organises a person's library (e.g. Pictures/Helen's Photos) into year folders:

  - a named folder you tick ("Thailand August 2007") moves whole into its year:
        Helen's Photos/2007/Thailand August 2007
    Folders with a year in their name are ticked for you. For the others (no year in the
    name: an event like "Sri Lanka", or a subject like "Cats") the year the photos suggest
    is shown and you decide; anything unticked stays where it is.
  - a folder named only with a date code (202205_a, 2022-05, 20220501) and photos loose in
    the library itself go, photo by photo, into the Phone folder of their year:
        Helen's Photos/2022/Phone
    The year comes from the date taken, a date in the file name, the folder's date code,
    or the file's own date. Folders emptied this way are moved to the recycle bin.

It's for a library that isn't organised by year yet, and only once its upload has finished;
new phone photos later go into its year folders with the sort step. Moving doesn't change
a file. Run it from the Tidy up page.
"""

import csv
import html
import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

from duplicates import CLEAN, CONNECTION_ERRORS, PERSON_RE, Refusal, is_junk, parallel
from onedrive import q
from rehome import FolderMaker, _why, move_files
from sort_by_year import DEFAULT_SOURCES, NAME_DATE

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REPORT = os.path.join(DATA, "organise.html")
PLAN_CSV = os.path.join(DATA, "organise-plan.csv")
STARTED = "organised.json"  # libraries this step has already started organising
PROTECTED = ("andy",)  # owners whose library is never offered, whatever its layout (config.json can add more)
DEFAULT_LIBRARY = "Pictures/Helen's Photos"
PHONE = "Phone"

YEAR_FOLDER = re.compile(r"(19|20)[0-9][0-9]")
# Names that are only a date code: 202205_a, 2022-05, 20220501, 2022_05_01 b …
DATE_CODE = re.compile(r"((19|20)\d\d)[-_. ]?(0[1-9]|1[0-2])([-_. ]?(0[1-9]|[12]\d|3[01]))?([-_ ]?[a-z])?", re.I)
YEAR_IN_NAME = re.compile(r"(?<!\d)(19\d\d|20[0-4]\d)(?!\d)")
EIGHT_DIGITS = re.compile(r"(?<!\d)(\d{8})(?!\d)")
MONTH_YY = re.compile(r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*'?(\d{2})$", re.I)
ONE_YEAR_SHARE = 0.75  # a folder without a year in its name goes by its photos' year if this many agree
MIN_DATED = 5          # ...and at least this many are dated (or all of them, in a smaller folder)
SETTLE = 60 * 60       # refuse if anything in the library arrived in the last hour (still uploading?)


def _plausible(y: int, earliest: int = 1900) -> bool:
    return earliest <= y <= date.today().year


def _photo_year_ok(y: str) -> bool:
    # Cameras with an unset clock say 1980: a date taken before 1981 isn't trusted.
    return y.isdigit() and _plausible(int(y), 1981)


def year_from_name(name: str):
    """(year, strong) from a folder's name, or (None, False). A four-digit year standing on
    its own ("Thailand August 2007") is strong; one read from a date ("The Shard 02102016")
    or a short year ("Sept17") is weak and is checked against the photos."""
    years = {y for y in YEAR_IN_NAME.findall(name) if _plausible(int(y))}
    if len(years) == 1:
        return years.pop(), True
    if len(years) > 1:
        return None, False  # "Trip 2015 to 2016": let the photos decide
    for d in EIGHT_DIGITS.findall(name):
        first, last = int(d[:4]), int(d[4:])
        if _plausible(first) and 1 <= int(d[4:6]) <= 12:
            return d[:4], False   # 20161002
        if _plausible(last) and 1 <= int(d[2:4]) <= 12:
            return d[4:], False   # 02102016
    m = MONTH_YY.search(name.strip())
    if m and _plausible(2000 + int(m.group(2))):
        return str(2000 + int(m.group(2))), False
    return None, False


def taken_year(item: dict, file_dates: dict | None = None):
    """The year a photo was taken: from OneDrive's details, the date read from the file itself
    (for photos OneDrive missed; see filedates.py), or a date in its file name. None if none."""
    taken = ((item.get("photo") or {}).get("takenDateTime") or "")[:4]
    if _photo_year_ok(taken):
        return taken
    import filedates
    from_file = filedates.lookup(file_dates or {}, item)
    if from_file:  # already checked when it was read (1900 on, no unset-clock dates)
        return from_file[:4]
    m = NAME_DATE.search(item.get("name", ""))
    return m.group(1) if m and _photo_year_ok(m.group(1)) else None


def valid_year(y) -> bool:
    """A year you can file a folder under: 1900 to this year (old scans can be early)."""
    return isinstance(y, str) and bool(YEAR_FOLDER.fullmatch(y)) and _plausible(int(y), 1900)


def started(data_dir: str) -> set:
    try:
        with open(os.path.join(data_dir, STARTED), encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def mark_started(data_dir: str, lib_id: str):
    ids = started(data_dir) | {lib_id}
    tmp = os.path.join(data_dir, STARTED + ".part")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(ids), f)
        os.replace(tmp, os.path.join(data_dir, STARTED))
    except OSError as e:  # without this record a retry could be refused: move nothing
        raise Refusal("Couldn't save a note in the tool's data folder, so nothing was moved. Close any program "
                      f"that has a file from that folder open, then try again. ({e})") from e


def owner(name: str) -> str:
    """Whose library a folder is: "Andy's Photos", "Andy’s Pictures" -> "andy"."""
    return re.sub(r"['’]s\s+(photos|pictures)$", "", name.strip(), flags=re.I).strip().lower()


def _protected(data_dir: str) -> set:
    names = set(PROTECTED)
    try:
        with open(os.path.join(data_dir, "config.json"), encoding="utf-8") as f:
            names |= {owner(n) for n in json.load(f).get("protected_libraries", [])}
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return names


def plan(root_id, pics_id, folders, items, library=DEFAULT_LIBRARY, phone=PHONE, choices=None, data_dir=None):
    """choices: {folder id: year} for the named folders you ticked; None means the
    suggestion (only folders with a year in their name)."""
    chain_cache, path_cache = {}, {}

    def chain_of(fid):
        if fid not in chain_cache:
            out, cur, guard = [], fid, 0
            while cur is not None and cur in folders and guard < 100:
                out.append(cur)
                cur, guard = folders[cur][1], guard + 1
            chain_cache[fid] = out
        return chain_cache[fid]

    def path_of(fid):
        if fid not in path_cache:
            path_cache[fid] = "/".join(folders[f][0] for f in reversed(chain_of(fid)) if f != root_id)
        return path_cache[fid]

    pics_path = path_of(pics_id)
    lib = (library or "").strip().strip("/")
    if lib.lower() != pics_path.lower() and not lib.lower().startswith(pics_path.lower() + "/"):
        lib = f"{pics_path}/{lib}"
    lib_id = next((f for f in folders if path_of(f).lower() == lib.lower()), None)
    if lib_id is None:
        raise Refusal(f'Couldn\'t find the folder "{lib}". Check the spelling, or pick one from the list.')
    lib = path_of(lib_id)
    if (lib_id == pics_id or folders[lib_id][1] != pics_id or not PERSON_RE.search(folders[lib_id][0])
            or folders[lib_id][0].lower() in CLEAN):
        raise Refusal("Choose a person's photos folder directly inside Pictures, named like \"Helen's Photos\".")
    data_dir = data_dir or DATA
    import filedates
    file_dates = filedates.load(data_dir)
    if owner(folders[lib_id][0]) in _protected(data_dir):
        raise Refusal(f"{lib} is already organised by year, so this step isn't for it.")
    flat = lambda p: p.replace("’", "'").lower()  # noqa: E731
    sort_sources = {flat(f"{pics_path}/{s.split('/', 1)[1]}") for s in DEFAULT_SOURCES}
    if any(flat(path_of(f)) in sort_sources for f in folders if lib_id in chain_of(f)):
        raise Refusal(f"{lib} is where the phone photos are sorted to, so it's already organised by year.")
    top = {f: folders[f][0] for f in folders if folders[f][1] == lib_id}
    year_folders = sum(1 for name in top.values() if YEAR_FOLDER.fullmatch(name))
    # A library that already has year folders it didn't get from this step is organised
    # some other way: leave it. One this step has started on can always be planned again
    # (to retry failures, or tick more folders later).
    if year_folders >= 5 and year_folders >= len(top) - year_folders and lib_id not in started(data_dir):
        raise Refusal(f"{lib} is already mostly organised into year folders ({year_folders}), so this step "
                      "isn't for it.")
    # Still uploading? Wait until nothing has arrived for a while.
    ages, echoed, counted = [], 0, 0
    for it in items:
        if lib_id in chain_of((it.get("parentReference") or {}).get("id")) and it.get("createdDateTime"):
            counted += 1
            fsi = (it.get("fileSystemInfo") or {}).get("createdDateTime")
            if fsi and fsi[:19] == it["createdDateTime"][:19]:
                echoed += 1  # the same as the date the upload program gave it: not the upload time
            try:
                created = datetime.fromisoformat(it["createdDateTime"].replace("Z", "+00:00"))
                ages.append((datetime.now(timezone.utc) - created).total_seconds())
            except (ValueError, TypeError):
                pass
    # If OneDrive just repeats the upload program's own dates, the times say nothing about
    # when photos arrived: the "upload finished" box is all there is, so say so.
    upload_checked = bool(ages) and echoed < counted / 2
    if ages:
        age = min(ages)
        if age < SETTLE:
            mins = int(age // 60)
            ago = "under a minute" if mins < 1 else f"{mins} minute{'s' if mins != 1 else ''}"
            raise Refusal(f"Photos were still arriving in {lib} {ago} ago. Wait until the "
                          "upload has completely finished (and an hour has passed), then plan again.")
    phone = (phone or "").strip().strip("/")

    below = defaultdict(list)  # top-level folder -> every file anywhere inside it
    loose, existing = [], defaultdict(set)
    for it in items:
        parent = (it.get("parentReference") or {}).get("id")
        if parent not in folders:
            continue
        existing[path_of(parent).lower()].add(it.get("name", "").lower())
        if "file" not in it:
            continue
        if parent == lib_id:
            loose.append(it)
            continue
        chain = chain_of(parent)
        if lib_id in chain:
            below[chain[chain.index(lib_id) - 1]].append(it)
    for f in folders:  # folder names count as taken too
        if folders[f][1] in folders:
            existing[path_of(folders[f][1]).lower()].add(folders[f][0].lower())

    folder_moves, file_moves, named_folders = [], [], []
    emptied = []  # date-code folders that the plan empties completely

    def phone_dest(it, fallback_year=None):
        year, how = taken_year(it, file_dates), "date taken or file name"
        if not year and fallback_year:
            year, how = fallback_year, "the folder's date code"
        if not year:
            modified = ((it.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or "")[:4]
            if _photo_year_ok(modified):
                year, how = modified, "file date (less reliable)"
        return (year, how) if year else ("Undated", "no date found")

    def kept_subfolders(parent, top_id):
        out = []
        for a in chain_of(parent):
            if a == top_id:
                break
            if not re.fullmatch(r"[\d\s._-]+", folders[a][0]):
                out.append(folders[a][0])
        return list(reversed(out))

    for fid, name in sorted(top.items(), key=lambda kv: kv[1].lower()):
        files = [it for it in below[fid] if not is_junk(it.get("name", ""))]
        if YEAR_FOLDER.fullmatch(name) or name.lower() == "undated":
            continue  # already organised
        code = DATE_CODE.fullmatch(name.strip())
        if code:
            for it in files:
                year, how = phone_dest(it, code.group(1))
                parent = it["parentReference"]["id"]
                dest = "/".join([lib, year] + ([phone] if phone else []) + kept_subfolders(parent, fid))
                file_moves.append({"id": it["id"], "name": it.get("name", ""), "from": path_of(parent), "to": dest,
                                   "why": how, "size": it.get("size") or 0, "year": year})
            emptied.append(fid)
            continue
        entry = {"id": fid, "name": name, "path": path_of(fid), "files": len(files),
                 "size": sum(it.get("size") or 0 for it in files)}
        named_folders.append(entry)
        named, strong = year_from_name(name)
        years = Counter(y for y in (taken_year(it, file_dates) for it in files) if y)
        dated = sum(years.values())
        top_year, top_n = years.most_common(1)[0] if years else (None, 0)
        # The photos agree on one year: most of all the files (not just the dated ones), and
        # enough of them dated to go by.
        photos_say = top_year if (top_n >= ONE_YEAR_SHARE * len(files) and dated >= min(MIN_DATED, len(files))) else None
        # Three groups: a year in the name (an event: ticked to move); no year in the name
        # but the photos agree on one (could be an event or a subject: you decide); and the
        # rest (photos from several years, or no dates: left unless you tick one).
        if named and int(named) < 1950:
            # "Room 1901", "Grandad 1930s": could be a year, could be something else.
            group, year, why = "left", named, f"{named} in its name might not be a year"
            if years:
                why += f"; its photos are from {min(years)}" + (f" to {max(years)}" if len(years) > 1 else "")
        elif named and strong:
            group, year, why = "name", named, "year in the folder's name"
            if top_year and top_year != named and top_n >= ONE_YEAR_SHARE * dated:
                why += f" (most of its photos are from {top_year})"
        elif named and (photos_say == named or not dated):
            group, year, why = "name", named, "date in the folder's name" + (", matching its photos" if dated else "")
        elif photos_say and not named:
            group, year, why = "photos", photos_say, f"{top_n:,} of {len(files):,} photos are from {photos_say}"
        else:
            group, year = "left", named or ""  # no year filled in: you type one if you tick it
            if named:
                why = f"its name suggests {named} but its photos say {top_year or 'otherwise'}"
            elif len(years) > 1:
                why = f"photos from {min(years)} to {max(years)}"
            elif years:
                why = f"only {dated:,} of {len(files):,} photos have a date"
            else:
                why = "no dates on its photos" if files else "it's empty"
        entry.update(group=group, year=year or "", why=why)

    if choices is None:
        chosen = {e["id"]: e["year"] for e in named_folders if e["group"] == "name"}
    else:
        known = {e["id"] for e in named_folders}
        chosen = {i: y for i, y in choices.items() if i in known and valid_year(y)}
    for e in named_folders:
        e["ticked"] = e["id"] in chosen
        if e["ticked"]:
            y = chosen[e["id"]]
            folder_moves.append({"kind": "folder", "id": e["id"], "name": e["name"], "from": lib, "to": f"{lib}/{y}",
                                 "year": y, "why": e["why"] if y == e["year"] else "the year you chose",
                                 "files": e["files"], "size": e["size"]})

    for it in loose:
        if is_junk(it.get("name", "")):
            continue
        year, how = phone_dest(it)
        dest = "/".join([lib, year] + ([phone] if phone else []))
        file_moves.append({"id": it["id"], "name": it.get("name", ""), "from": lib, "to": dest,
                           "why": how, "size": it.get("size") or 0, "year": year})

    # A ticked folder called "Phone" mustn't merge with the phone folder made in its year.
    if phone:
        phone_years = {m["to"].lower().rsplit("/" + phone.lower(), 1)[0] for m in file_moves}
        for m in folder_moves:
            if m["to"].lower() in phone_years:
                existing[m["to"].lower()].add(phone.split("/")[0].lower())
    # Name clashes in the destination get " (2)" etc.; folders first, then files.
    for m in sorted(folder_moves, key=lambda m: (m["to"].lower(), m["name"].lower())) + \
            sorted(file_moves, key=lambda m: (m["to"].lower(), m["name"].lower())):
        taken = existing[m["to"].lower()]
        stem, ext = (m["name"], "") if m.get("kind") == "folder" else os.path.splitext(m["name"])
        new, n = m["name"], 2
        while new.lower() in taken:
            new, n = f"{stem} ({n}){ext}", n + 1
        taken.add(new.lower())
        m["new_name"] = new

    return {"library": lib, "library_id": lib_id, "phone": phone, "upload_checked": upload_checked,
            "folders": sorted(folder_moves, key=lambda m: (m["year"], m["name"].lower())),
            "moves": sorted(file_moves, key=lambda m: (m["to"].lower(), m["name"].lower())),
            "named": named_folders, "emptied": emptied}


def summary(p):
    years = Counter(m["year"] for m in p["moves"])
    return {"library": p["library"],
            "named": [{k: e[k] for k in ("id", "name", "files", "group", "year", "why", "ticked")} for e in p["named"]],
            "moves": len(p["moves"]), "years": dict(sorted(years.items())), "emptied": len(p["emptied"]),
            "undated": years.get("Undated", 0), "phone": p["phone"], "upload_checked": p["upload_checked"]}


def write_report(p, at_move=False):
    e = html.escape
    frows = "".join(
        f"<tr><td>{e(m['name'])}</td><td><b>{e(m['to'])}</b>"
        + (f" (as {e(m['new_name'])})" if m["new_name"] != m["name"] else "")
        + f"</td><td>{m['files']:,}</td><td>{e(m['why'])}</td></tr>" for m in p["folders"])
    by_dest = defaultdict(list)
    for m in p["moves"]:
        by_dest[m["to"]].append(m)
    mrows = "".join(
        f"<tr><td><b>{e(d)}</b></td><td>{len(ms):,}</td><td>"
        + e(", ".join(f"{n:,} by {h}" for h, n in Counter(m["why"] for m in ms).most_common()))
        + "<details><summary>show files</summary>"
        + "<br>".join(e(f"{m['from']}/{m['name']}") + (e(f" → {m['new_name']}") if m["new_name"] != m["name"] else "")
                      for m in ms[:300])
        + (f"<br>…and {len(ms) - 300:,} more (see the CSV)" if len(ms) > 300 else "")
        + "</details></td></tr>" for d, ms in sorted(by_dest.items(), key=lambda kv: kv[0].lower()))
    lrows = "".join(f"<tr><td>{e(x['path'])}</td><td>{x['files']:,}</td><td>{e(x['why'])}</td></tr>"
                    for x in p["named"] if not x["ticked"])
    page = f"""<!doctype html><meta charset=utf-8><title>Organise by year</title>
<style>body{{font:15px system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
table{{border-collapse:collapse;width:100%;margin-bottom:24px}} td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
th{{background:#f4f4f4}} summary{{cursor:pointer;color:#555}}</style>
<h1>Organise {e(p['library'])} by year</h1>
<p>{"These are the moves made when you pressed Organise (with your ticks)." if at_move else
    "Nothing has been changed yet. The ticks you change on the page decide which named folders move."}
The full list is in data\\organise-plan.csv.</p>
<h2>Named folders, moved whole into their year ({len(p['folders']):,})</h2>
<table><tr><th>Folder</th><th>Moves to</th><th>Files</th><th>Year from</th></tr>{frows or "<tr><td colspan=4>None.</td></tr>"}</table>
<h2>Phone folders and loose photos, filed photo by photo ({len(p['moves']):,})</h2>
<table><tr><th>Moves to</th><th>Files</th><th>Year from</th></tr>{mrows or "<tr><td colspan=3>None.</td></tr>"}</table>
<h2>Named folders left where they are ({sum(1 for x in p['named'] if not x['ticked']):,})</h2>
<table><tr><th>Folder</th><th>Files</th><th>Why</th></tr>{lrows or "<tr><td colspan=3>None.</td></tr>"}</table>"""
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(page)
    with open(PLAN_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["What", "From", "Name", "To", "New name", "Year from"])
        for m in p["folders"]:
            w.writerow(["folder", m["from"], m["name"], m["to"], m["new_name"], m["why"]])
        for m in p["moves"]:
            w.writerow(["file", m["from"], m["name"], m["to"], m["new_name"], m["why"]])


def carry_out(od, root_id, folders, p, progress):
    """Moves the named folders, then the files, then recycles the date-code folders left
    empty. Returns a summary."""
    report = progress or (lambda *a: None)

    def path_of(fid):
        out, cur = [], fid
        while cur is not None and cur in folders and cur != root_id:
            out.append(folders[cur][0])
            cur = folders[cur][1]
        return "/".join(reversed(out))

    maker = FolderMaker(od, root_id, folders, path_of)
    fdone = ffailed = 0
    failures, stopped = [], False
    folder_log = os.path.join(DATA, f"moved-folders-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    rows = []

    def move_folder(m):
        body = {"parentReference": {"id": maker.get(m["to"])}}
        if m["new_name"] != m["name"]:
            body["name"] = m["new_name"]
        r = od.request("PATCH", f"/me/drive/items/{q(m['id'])}", json=body)
        return r.status_code, _why(r)

    try:
        for i, (m, res, err) in enumerate(parallel(p["folders"], move_folder), 1):
            if m is None:
                stopped = True
                break
            status, why = res if res else (None, "")
            if err is None and status in (200, 201):
                fdone += 1
                rows.append([f"{m['from']}/{m['name']}", f"{m['to']}/{m['new_name']}", "ok"])
            else:
                ffailed += 1
                failures.append(f"{m['name']}: {err or status}{' - ' + why if why else ''}")
                rows.append([f"{m['from']}/{m['name']}", f"{m['to']}/{m['new_name']}", f"failed ({failures[-1]})"])
            report(f"Moving named folders… {i:,} of {len(p['folders']):,}", i, len(p["folders"]))
    finally:  # keep a record of what moved, even if something stopped it part-way
        if rows:
            try:
                with open(folder_log, "w", encoding="utf-8-sig", newline="") as f:
                    w = csv.writer(f)
                    w.writerow(["Folder was", "Folder now", "Result"])
                    w.writerows(rows)
            except OSError:
                folder_log = ""
    r = {"done": 0, "failed": 0, "log": "", "stopped": False}
    if not stopped and p["moves"]:
        r = move_files(od, root_id, folders, p["moves"], progress)
        stopped = r["stopped"]

    recycled = 0
    if not stopped and p["emptied"]:
        # Only folders that really are empty now (bar Thumbs.db and the like).
        for i, fid in enumerate(p["emptied"], 1):
            report(f"Recycling the emptied date-named folders… {i:,} of {len(p['emptied']):,}", i, len(p["emptied"]))
            try:
                recycled += _recycle_if_empty(od, fid)
            except CONNECTION_ERRORS:
                stopped = True
                break
            except Exception:  # noqa: BLE001 - an empty folder left behind is harmless
                pass

    return {"folders_done": fdone, "folders_failed": ffailed, "failures": failures[:20],
            "folder_log": folder_log if rows else "",
            "done": r["done"], "failed": r["failed"], "log": r["log"], "stopped": stopped, "recycled": recycled}


def _recycle_if_empty(od, fid) -> int:
    """Recycles the folder if nothing but junk files is left anywhere in it; returns 1 if so."""
    def empty(folder_id, depth=0):
        if depth > 20:
            return False
        url = f"/me/drive/items/{q(folder_id)}/children?$select=id,name,folder,file&$top=200"
        while url:
            page = od.get_json(url)
            for c in page.get("value", []):
                if "folder" in c:
                    if not empty(c["id"], depth + 1):
                        return False
                elif not is_junk(c.get("name", "")):
                    return False
            url = page.get("@odata.nextLink")
        return True

    if not empty(fid):
        return 0
    r = od.request("DELETE", f"/me/drive/items/{q(fid)}")
    return 1 if r.status_code in (200, 204) else 0

