"""Organises a person's library (e.g. Pictures/Helen's Photos) into year folders:

  - a named folder ("Thailand August 2007") moves whole into its year:
        Helen's Photos/2007/Thailand August 2007
    The year comes from the folder's name, or else from the dates its photos were taken
    (when most of them are from one year). Folders with no year in the name and photos
    from several years are left where they are, and listed so you can decide.
  - a folder named only with a date code (202205_a, 2022-05, 20220501) and photos loose in
    the library itself go, photo by photo, into the Phone folder of their year:
        Helen's Photos/2022/Phone
    The year comes from the date taken, a date in the file name, the folder's date code,
    or the file's own date. Folders emptied this way are moved to the recycle bin.

Year folders already there are left alone, so it can be run again after new uploads.
Moving doesn't change a file. Run it from the Tidy up page (step 4).
"""

import csv
import html
import os
import re
from collections import Counter, defaultdict
from datetime import date

from duplicates import Refusal, gb, is_junk, parallel
from onedrive import q
from rehome import FolderMaker, _why, move_files
from sort_by_year import NAME_DATE

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REPORT = os.path.join(DATA, "organise.html")
PLAN_CSV = os.path.join(DATA, "organise-plan.csv")
DEFAULT_LIBRARY = "Pictures/Helen's Photos"
PHONE = "Phone"

YEAR_FOLDER = re.compile(r"(19|20)\d\d")
# Names that are only a date code: 202205_a, 2022-05, 20220501, 2022_05_01 b …
DATE_CODE = re.compile(r"((19|20)\d\d)[-_. ]?(0[1-9]|1[0-2])([-_. ]?(0[1-9]|[12]\d|3[01]))?([-_ ]?[a-z])?", re.I)
YEAR_IN_NAME = re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")
EIGHT_DIGITS = re.compile(r"(?<!\d)(\d{8})(?!\d)")
MONTH_YY = re.compile(r"(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*'?(\d{2})$", re.I)
ONE_YEAR_SHARE = 0.75  # a folder without a year in its name goes by its photos' year if this many agree


def _plausible(y: int) -> bool:
    return 1950 <= y <= date.today().year


def year_from_name(name: str):
    """The year in a folder's name, if it has one: "Thailand August 2007", "The Shard
    02102016", "Planes Trains Ped and a Boat Sept17"."""
    m = YEAR_IN_NAME.search(name)
    if m and _plausible(int(m.group(1))):
        return m.group(1)
    for d in EIGHT_DIGITS.findall(name):
        first, last = int(d[:4]), int(d[4:])
        if _plausible(first) and 1 <= int(d[4:6]) <= 12:
            return d[:4]   # 20161002
        if _plausible(last) and 1 <= int(d[2:4]) <= 12:
            return d[4:]   # 02102016
    m = MONTH_YY.search(name.strip())
    if m and _plausible(2000 + int(m.group(2))):
        return str(2000 + int(m.group(2)))
    return None


def taken_year(item: dict):
    """The year a photo was taken, from its details or a date in its file name; None if neither."""
    taken = ((item.get("photo") or {}).get("takenDateTime") or "")[:4]
    if taken.isdigit() and _plausible(int(taken)):
        return taken
    m = NAME_DATE.search(item.get("name", ""))
    return m.group(1) if m else None


def plan(root_id, pics_id, folders, items, library=DEFAULT_LIBRARY, phone=PHONE):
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
    if lib_id == pics_id or folders[lib_id][1] != pics_id:
        raise Refusal("Choose a person's photos folder directly inside Pictures, such as Pictures/Helen's Photos.")
    lib = path_of(lib_id)
    phone = (phone or "").strip().strip("/")

    top = {f: folders[f][0] for f in folders if folders[f][1] == lib_id}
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

    folder_moves, file_moves, left = [], [], []
    emptied = []  # date-code folders that the plan empties completely

    def phone_dest(it, fallback_year=None):
        year, how = taken_year(it), "date taken or file name"
        if not year and fallback_year:
            year, how = fallback_year, "the folder's date code"
        if not year:
            modified = ((it.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or "")[:4]
            if modified.isdigit() and _plausible(int(modified)):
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
        year, how = year_from_name(name), "year in the folder's name"
        if not year:
            years = Counter(y for y in (taken_year(it) for it in files) if y)
            dated = sum(years.values())
            if years and years.most_common(1)[0][1] >= ONE_YEAR_SHARE * dated:
                year = years.most_common(1)[0][0]
                how = f"the photos' dates ({years[year]:,} of {dated:,} from {year})"
            else:
                span = f"photos from {min(years)} to {max(years)}" if years else "no dates on its photos"
                left.append({"id": fid, "path": path_of(fid), "files": len(files),
                             "why": f"no year in its name, and {span}"})
                continue
        folder_moves.append({"kind": "folder", "id": fid, "name": name, "from": lib, "to": f"{lib}/{year}", "year": year,
                             "why": how, "files": len(files), "size": sum(it.get("size") or 0 for it in files)})

    for it in loose:
        if is_junk(it.get("name", "")):
            continue
        year, how = phone_dest(it)
        dest = "/".join([lib, year] + ([phone] if phone else []))
        file_moves.append({"id": it["id"], "name": it.get("name", ""), "from": lib, "to": dest,
                           "why": how, "size": it.get("size") or 0, "year": year})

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

    return {"library": lib, "library_id": lib_id, "phone": phone,
            "folders": sorted(folder_moves, key=lambda m: (m["year"], m["name"].lower())),
            "moves": sorted(file_moves, key=lambda m: (m["to"].lower(), m["name"].lower())),
            "left": left, "emptied": emptied}


def summary(p):
    years = Counter(m["year"] for m in p["folders"]) + Counter(m["year"] for m in p["moves"])
    return {"library": p["library"], "folders": len(p["folders"]), "folder_files": sum(m["files"] for m in p["folders"]),
            "moves": len(p["moves"]), "bytes": sum(m["size"] for m in p["folders"]) + sum(m["size"] for m in p["moves"]),
            "years": dict(sorted(years.items())), "left": p["left"], "emptied": len(p["emptied"]),
            "undated": sum(1 for m in p["moves"] if m["year"] == "Undated"),
            "examples": [f"{m['name']} → {m['year']}" for m in p["folders"][:6]], "phone": p["phone"]}


def write_report(p):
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
    lrows = "".join(f"<tr><td>{e(x['path'])}</td><td>{x['files']:,}</td><td>{e(x['why'])}</td></tr>" for x in p["left"])
    page = f"""<!doctype html><meta charset=utf-8><title>Organise by year</title>
<style>body{{font:15px system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
table{{border-collapse:collapse;width:100%;margin-bottom:24px}} td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
th{{background:#f4f4f4}} summary{{cursor:pointer;color:#555}}</style>
<h1>Organise {e(p['library'])} by year</h1>
<p>Nothing has been changed yet. The full list is in data\\organise-plan.csv.</p>
<h2>Named folders, moved whole into their year ({len(p['folders']):,})</h2>
<table><tr><th>Folder</th><th>Moves to</th><th>Files</th><th>Year from</th></tr>{frows or "<tr><td colspan=4>None.</td></tr>"}</table>
<h2>Phone folders and loose photos, filed photo by photo ({len(p['moves']):,})</h2>
<table><tr><th>Moves to</th><th>Files</th><th>Year from</th></tr>{mrows or "<tr><td colspan=3>None.</td></tr>"}</table>
<h2>Left where they are ({len(p['left']):,})</h2>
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

    def move_folder(m):
        body = {"parentReference": {"id": maker.get(m["to"])}}
        if m["new_name"] != m["name"]:
            body["name"] = m["new_name"]
        r = od.request("PATCH", f"/me/drive/items/{q(m['id'])}", json=body)
        return r.status_code, _why(r)

    for i, (m, res, err) in enumerate(parallel(p["folders"], move_folder), 1):
        if m is None:
            stopped = True
            break
        status, why = res if res else (None, "")
        if err is None and status in (200, 201):
            fdone += 1
        else:
            ffailed += 1
            failures.append(f"{m['name']}: {err or status}{' - ' + why if why else ''}")
        report(f"Moving named folders… {i:,} of {len(p['folders']):,}", i, len(p["folders"]))

    r = {"done": 0, "failed": 0, "log": "", "stopped": False}
    if not stopped and p["moves"]:
        r = move_files(od, root_id, folders, p["moves"], progress)
        stopped = r["stopped"]

    recycled = 0
    if not stopped and p["emptied"]:
        # Only folders that really are empty now (bar Thumbs.db and the like); deepest first.
        report("Recycling the emptied phone folders…")
        for fid in p["emptied"]:
            try:
                recycled += _recycle_if_empty(od, fid)
            except Exception:  # noqa: BLE001 - an empty folder left behind is harmless
                pass

    return {"folders_done": fdone, "folders_failed": ffailed, "failures": failures[:20],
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

