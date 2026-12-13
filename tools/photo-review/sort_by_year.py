"""Sorts the loose phone photos in Camera Roll (and Andy's Photos/Camera) into year
folders: each goes to Andy's Photos/<year>/Phone, using the date it was taken.

Run it from this folder:
    .\\.venv\\Scripts\\python.exe sort_by_year.py
        Plans the moves and writes data\\sort-by-year.html. Changes nothing.
    .\\.venv\\Scripts\\python.exe sort_by_year.py --move
        Shows the plan, then moves the files after you type MOVE.
    --from "TEXT"   sort a different folder (repeatable; replaces the default two)

The year comes from, in order: the date the photo was taken; a date in the file name
(e.g. 20140414_144526_Android.jpg, IMG_20160206_230110.jpg, C360_2010-12-24 …); the
file's own date. Anything with no date at all goes to Andy's Photos/Undated/Phone.
Videos are sorted the same way. Moving doesn't change a file, and nothing is deleted.
Run it again now and then to sort new phone uploads.
"""

import argparse
import csv
import html
import json
import os
import re
import sys
import webbrowser
from collections import Counter, defaultdict

from duplicates import CLEAN, PERSON_RE, Refusal, file_key, gb, is_junk, list_drive
from onedrive import NotSignedIn, OneDrive
from rehome import do_moves

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REPORT = os.path.join(DATA, "sort-by-year.html")
PLAN_CSV = os.path.join(DATA, "sort-by-year-plan.csv")
DEFAULT_SOURCES = ["Pictures/Camera Roll", "Pictures/Andy's Photos/Camera"]
SUBFOLDER = "Phone"
NAME_DATE = re.compile(r"(?<!\d)(19[89]\d|20[0-4]\d)[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])(?!\d)")


def year_of(item: dict, file_dates: dict | None = None):
    """(year, how it was found) for a file, or (None, ...) if there's no date at all."""
    taken = ((item.get("photo") or {}).get("takenDateTime") or "")[:4]
    if taken.isdigit() and taken >= "1980":
        return taken, "date taken"
    import filedates
    from_file = filedates.lookup(file_dates or {}, item)[:4]
    if from_file >= "1981":
        return from_file, "date taken (read from the file)"
    m = NAME_DATE.search(item.get("name", ""))
    if m:
        return m.group(1), "date in file name"
    modified = ((item.get("fileSystemInfo") or {}).get("lastModifiedDateTime") or "")[:4]
    if modified.isdigit() and modified >= "1980":
        return modified, "file date (less reliable)"
    return None, "no date found"


def plan(root_id, pics_id, folders, items, sources, base=None, subfolder=SUBFOLDER):
    import filedates
    file_dates = filedates.load(DATA)  # dates read from files OneDrive hasn't dated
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

    pics_path = path_of(pics_id).lower()
    wanted = [s.lower().strip("/") for s in sources]
    wanted = [w if w == pics_path or w.startswith(pics_path + "/") else f"{pics_path}/{w}" for w in wanted]
    src_folders = {f for f in folders if any(path_of(f).lower() == w or path_of(f).lower().startswith(w + "/")
                                             for w in wanted)}
    if not src_folders:
        return None
    # Never sort a folder that is (or holds) filed year folders: that would undo your filing.
    for f in src_folders:
        names = [folders[a][0].lower() for a in chain_of(f)]
        if f == pics_id or (re.fullmatch(r"(19|20)\d\d", folders[f][0]) and not any(n in CLEAN for n in names)):
            root = next((r for r in chain_of(f) if r in src_folders and folders[r][1] not in src_folders), f)
            raise Refusal(f'"{path_of(root)}" contains your filed year folders, so it can\'t be sorted. '
                             "Choose only dumping folders such as Camera Roll.")

    # Filed year folders: not ones inside a dumping folder like Camera Roll (the phone can
    # make year folders there) or inside the folders being sorted.
    year_parents = Counter(folders[f][1] for f in folders if pics_id in chain_of(f)
                           and re.fullmatch(r"(19|20)\d\d", folders[f][0])
                           and not any(folders[a][0].lower() in CLEAN for a in chain_of(f))
                           and not any(a in src_folders for a in chain_of(f)))
    all_paths = {path_of(f).lower() for f in folders}
    if base:
        base = base.strip("/")
        if not base.lower().startswith(path_of(pics_id).lower() + "/") and base.lower() != path_of(pics_id).lower():
            base = f"{path_of(pics_id)}/{base}"
        if base.lower() not in all_paths:
            raise Refusal(f'Couldn\'t find the folder "{base}". Check the spelling, or pick one from the list.')
    elif len(year_parents) > 1:
        # Andy's and Helen's photos both have year folders: don't guess whose to use.
        raise Refusal("Choose whose year folders the photos should go into (for example Andy's Photos or "
                      "Helen's Photos) in the \"Into the year folders of\" box.")
    else:
        base = path_of(next(iter(year_parents))) if year_parents else path_of(pics_id)
    subfolder = (subfolder or "").strip("/")

    # Never file one person's photos into another's library.
    def library(path):
        parts = path.split("/")
        return parts[1].lower() if len(parts) > 1 else ""
    libraries = {library(path_of(p)) for p in year_parents} | {
        folders[f][0].lower() for f in folders if folders[f][1] == pics_id and PERSON_RE.search(folders[f][0])}
    base_lib = library(base)
    for f in src_folders:
        lib = library(path_of(f))
        if lib in libraries and lib != base_lib:
            raise Refusal(f'"{path_of(f)}" belongs to {path_of(f).split("/")[1]}, but the photos would be filed into '
                          f'{base}. Remove it from the folders to sort, or choose {path_of(f).split("/")[1]} as the destination.')

    def clean_area(fid):
        return any(folders[a][0].lower() in CLEAN for a in chain_of(fid))

    def kept_subfolders(fid):
        """Names of the subfolders between the source folder and this one, leaving out
        date-only names (2019, 06, 2019-06) that the year folders already cover."""
        out = []
        for a in chain_of(fid):
            if a in src_folders and folders[a][1] not in src_folders:
                break
            if not re.fullmatch(r"[\d\s._-]+", folders[a][0]):
                out.append(folders[a][0])
        return list(reversed(out))

    copies = defaultdict(list)  # content -> folders holding it
    for it in items:
        parent = (it.get("parentReference") or {}).get("id")
        if parent in folders and "file" in it and it.get("size"):
            key = file_key(it)
            if key[0] != "name+size":
                copies[key].append(parent)

    existing = defaultdict(set)
    moves, seen = [], set()
    skipped = {"filed": 0, "repeat": 0}
    for it in items:
        parent = (it.get("parentReference") or {}).get("id")
        if parent not in folders:
            continue
        existing[path_of(parent).lower()].add(it.get("name", "").lower())
        if parent not in src_folders or "file" not in it or is_junk(it.get("name", "")):
            continue
        key = file_key(it)
        if key[0] != "name+size" and it.get("size"):
            # Already filed somewhere else: leave it for the duplicates step to clear, rather than file a
            # second copy. A repeat of a photo already being sorted: sort it once only.
            if any(p not in src_folders and not clean_area(p) for p in copies[key]):
                skipped["filed"] += 1
                continue
            if key in seen:
                skipped["repeat"] += 1
                continue
            seen.add(key)
        year, how = year_of(it, file_dates)
        dest = "/".join([base, year or "Undated"] + ([subfolder] if subfolder else []) + kept_subfolders(parent))
        if dest.lower() == path_of(parent).lower():
            continue  # already in the right place
        moves.append({"id": it["id"], "name": it.get("name", ""), "from": path_of(parent), "to": dest,
                      "why": how, "size": it.get("size") or 0, "year": year or "Undated"})

    moves.sort(key=lambda m: (m["to"].lower(), m["name"].lower()))
    for m in moves:
        taken = existing[m["to"].lower()]
        stem, ext = os.path.splitext(m["name"])
        new, n = m["name"], 2
        while new.lower() in taken:
            new, n = f"{stem} ({n}){ext}", n + 1
        taken.add(new.lower())
        m["new_name"] = new
    return {"sources": sorted({path_of(f) for f in src_folders if not any(a in src_folders for a in chain_of(f)[1:])}),
            "base": base, "moves": moves, "skipped": skipped}


def write_report(p):
    e = html.escape
    by_dest = defaultdict(list)
    for m in p["moves"]:
        by_dest[m["to"]].append(m)
    rows = []
    for dest in sorted(by_dest, key=str.lower):
        ms = by_dest[dest]
        hows = Counter(m["why"] for m in ms)
        rows.append(
            f"<tr><td><b>{e(dest)}</b></td><td>{len(ms):,}</td><td>{gb(sum(m['size'] for m in ms))}</td>"
            f"<td>{e(', '.join(f'{n:,} by {h}' for h, n in hows.most_common()))}"
            f"<details><summary>show files</summary>"
            + "<br>".join(e(f"{m['from']}/{m['name']}") + (e(f" → {m['new_name']}") if m["new_name"] != m["name"] else "")
                          for m in ms[:300])
            + (f"<br>…and {len(ms) - 300:,} more (see the CSV)" if len(ms) > 300 else "")
            + "</details></td></tr>"
        )
    page = f"""<!doctype html><meta charset=utf-8><title>Sort phone photos by year</title>
<style>body{{font:15px system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
table{{border-collapse:collapse;width:100%}} td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
th{{background:#f4f4f4}} summary{{cursor:pointer;color:#555}}</style>
<h1>Sort phone photos by year</h1>
<p>{len(p['moves']):,} files ({gb(sum(m['size'] for m in p['moves']))}) from {e(' and '.join(p['sources']))}
would move into year folders under {e(p['base'])}. Nothing has been changed yet; the full list is in
data\\sort-by-year-plan.csv.</p>
<table><tr><th>Moves to</th><th>Files</th><th>Size</th><th>How the year was found</th></tr>{''.join(rows) or
"<tr><td colspan=4>Nothing to sort.</td></tr>"}</table>"""
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(page)
    with open(PLAN_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["From", "File", "To", "New name", "Year found from"])
        for m in p["moves"]:
            w.writerow([m["from"], m["name"], m["to"], m["new_name"], m["why"]])


def main():
    ap = argparse.ArgumentParser(description="Sort phone photos into year folders.")
    ap.add_argument("--from", dest="sources", action="append", default=[], metavar="TEXT",
                    help="folder path to sort, e.g. \"Pictures/Camera Roll\" (repeatable)")
    ap.add_argument("--move", action="store_true", help="carry out the moves after you confirm")
    args = ap.parse_args()

    config = {"client_id": "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    try:
        root_id, pics_id, folders, items = list_drive(od)
    except NotSignedIn:
        print("Not signed in. Start the review tool with run.bat, sign in, then run this again.")
        sys.exit(1)
    try:
        p = plan(root_id, pics_id, folders, items, args.sources or DEFAULT_SOURCES)
    except ValueError as e:
        print(f"\r{e}".ljust(110))
        sys.exit(1)
    if p is None:
        print("Couldn't find the folders to sort: " + ", ".join(args.sources or DEFAULT_SOURCES))
        sys.exit(1)
    write_report(p)
    years = Counter(m["year"] for m in p["moves"])
    print(f"\r{len(p['moves']):,} files to sort into {len(years)} year folders. Plan: {REPORT}".ljust(110))
    webbrowser.open("file:///" + REPORT.replace("\\", "/"))
    if args.move:
        do_moves(od, root_id, folders, p)


if __name__ == "__main__":
    main()
