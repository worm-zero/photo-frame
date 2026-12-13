"""Rehome: moves the photos that exist ONLY inside one folder (for example Zenfolio_Mirror)
into your filed folders, so that folder can then be deleted without losing anything.

Run it from this folder:
    .\\.venv\\Scripts\\python.exe rehome.py "Zenfolio_Mirror"
        Plans the moves and writes data\\rehome.html. Changes nothing.
    .\\.venv\\Scripts\\python.exe rehome.py "Zenfolio_Mirror" --move
        Shows the plan, then moves the files after you type MOVE.

Where each photo goes:
  1. alongside its neighbours: if other photos from the same folder are already filed
     somewhere (e.g. 2011/Coach House renovation 2011), the unique ones join them;
  2. otherwise into a matching subfolder of where the parent folder's photos went;
  3. otherwise into a year folder from the date the photo was taken, keeping the folder
     names, e.g. Andy's Photos/2006/Dunorlan Farm/Kitchen Utility/During.
Moving doesn't change a photo, and nothing is deleted. Copies in Camera Roll (and any
--clean folders) don't count as filed, as those are being cleared out.
"""

import argparse
import csv
import html
import json
import os
import re
import sys
import threading
import time
import webbrowser
from collections import Counter, defaultdict
from urllib.parse import quote

import requests

from duplicates import CLEAN, YEAR, Refusal, is_tempish, parallel, under, file_key, gb, is_junk, list_drive, say
from onedrive import NotSignedIn, OneDrive, q

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REPORT = os.path.join(DATA, "rehome.html")
PLAN_CSV = os.path.join(DATA, "rehome-plan.csv")


def plan(root_id, pics_id, folders, items, source_term, clean_terms=(), base=None):
    import filedates
    file_dates = filedates.load(DATA)  # dates read from files OneDrive hasn't dated
    source_term = source_term.lower().strip("/")
    clean_terms = [c.lower().strip("/") for c in clean_terms if c.strip()]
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

    def names_of(fid):
        return [folders[a][0].lower() for a in chain_of(fid)]

    def in_pictures(fid):
        return pics_id in chain_of(fid)

    def is_clean(fid):
        names, pp = names_of(fid), path_of(pics_id)
        return (any(n in CLEAN for n in names)
                or any(under(path_of(fid), c if under(c, pp) else f"{pp}/{c}") for c in clean_terms if "/" in c)
                or any(c in names for c in clean_terms if "/" not in c))

    def tier(fid):
        if is_clean(fid):
            return 0
        if any(YEAR.match(n) for n in names_of(fid)):
            return 3
        if any(is_tempish(n) for n in names_of(fid)):
            return 1
        return 2

    pics_path = path_of(pics_id).lower()
    if "/" in source_term and not source_term.startswith(pics_path + "/"):
        source_term = f"{pics_path}/{source_term}"
    if "/" in source_term:
        # A full path: that folder and what's inside it, nothing else that merely starts alike.
        sources = [f for f in folders if in_pictures(f) and (path_of(f).lower() == source_term
                                                              or path_of(f).lower().startswith(source_term + "/"))]
    else:
        # Just a name: folders with exactly that name, and what's inside them.
        named = {f for f in folders if in_pictures(f) and folders[f][0].lower() == source_term}
        sources = [f for f in folders if in_pictures(f) and any(a in named for a in chain_of(f))]
    if not sources:
        return None
    src_set = set(sources)
    src_roots = [f for f in sources if not any(a in src_set for a in chain_of(f)[1:])]
    # Never empty Pictures itself, a folder inside your filed year folders, or one holding them.
    for f in src_roots:
        if any(YEAR.match(folders[a][0].lower()) for a in chain_of(f)[1:]) and not is_clean(f):
            raise Refusal(f'"{path_of(f)}" is inside one of your filed year folders, so it can\'t be emptied. '
                          "Choose a temporary or mirror folder instead.")
        if f == pics_id:
            raise Refusal("Pictures itself can't be emptied. Choose a folder inside it.")
    for f in sources:
        if re.fullmatch(r"(19|20)\d\d", folders[f][0]) and not any(n in CLEAN for n in names_of(f)):
            root = next(r for r in src_roots if r in chain_of(f))
            raise Refusal(f'"{path_of(root)}" contains your filed year folders (such as {folders[f][0]}), so it '
                             "can't be emptied. Choose a temporary or mirror folder instead.")

    def in_source(fid):
        return fid in src_set

    files = []
    for it in items:
        parent = (it.get("parentReference") or {}).get("id")
        if parent not in folders or not in_pictures(parent) or "file" not in it \
                or is_junk(it.get("name", "")) or not it.get("size"):
            continue
        taken = ((it.get("photo") or {}).get("takenDateTime") or "")[:4]
        if not (taken.isdigit() and taken >= "1980"):
            taken = filedates.lookup(file_dates, it)[:4]  # a date read from the file itself
            taken = taken if taken >= "1981" else ""
        key = file_key(it)
        if key[0] == "name+size":
            key = ("no fingerprint", it["id"])  # never treated as a copy of anything
        files.append({"id": it["id"], "name": it.get("name", ""), "folder": parent, "size": it["size"],
                      "key": key, "year": taken if taken.isdigit() and taken >= "1980" else ""})
    where = defaultdict(list)
    for i, f in enumerate(files):
        where[f["key"]].append(i)

    def filed_copies(i):
        """Folders outside the source, not being cleared, and not temporary, that hold a copy."""
        return [files[j]["folder"] for j in where[files[i]["key"]]
                if j != i and not in_source(files[j]["folder"]) and tier(files[j]["folder"]) >= 2]

    by_folder = defaultdict(list)
    for i, f in enumerate(files):
        if in_source(f["folder"]):
            by_folder[f["folder"]].append(i)

    # Where each source folder's already-filed photos ended up.
    home = {}
    for d, idx in by_folder.items():
        tally = Counter()
        for i in idx:
            copies = filed_copies(i)
            if copies:
                best = max(copies, key=tier)
                tally[best] += 1
        if tally:
            home[d] = max(tally, key=lambda k: (tally[k], tier(k)))

    # The folder holding most year folders, e.g. Pictures/Andy's Photos.
    # Filed year folders: not ones inside a dumping folder like Camera Roll (the phone can
    # make year folders there) or inside the folder being emptied.
    year_parents = Counter(folders[f][1] for f in folders if in_pictures(f) and re.fullmatch(r"(19|20)\d\d", folders[f][0])
                           and not is_clean(f) and f not in src_set)
    # Prefer the year folders that sit above the folder being emptied (e.g. Helen's Photos
    # for a folder inside Helen's Photos); otherwise the place with the most year folders.
    pp = path_of(pics_id)
    if base:
        b = base.strip("/")
        b = b if under(b, pp) else f"{pp}/{b}"
        match = [f for f in folders if path_of(f).lower() == b.lower()]
        if not match:
            raise Refusal(f'Couldn\'t find the folder "{b}". Check the spelling, or pick one from the list.')
        year_base = path_of(match[0])
    else:
        near = [c for c, _ in year_parents.most_common() if any(c in chain_of(r) for r in src_roots)]
        if near:
            year_base = path_of(near[0])
        elif len(year_parents) > 1:
            # Andy's and Helen's photos both have year folders: don't guess whose to use.
            raise Refusal("Choose whose year folders the photos should go into (for example Andy's Photos or "
                          "Helen's Photos) in the \"File into\" box.")
        else:
            year_base = path_of(next(iter(year_parents))) if year_parents else pp

    def destination(d, idx):
        if d in home:
            return path_of(home[d]), "with the other photos from this folder"
        rel = [folders[d][0]]
        for a in ([] if d in src_roots else chain_of(d)[1:]):
            if a in home:
                return path_of(home[a]) + "/" + "/".join(reversed(rel)), "next to where the parent folder's photos are filed"
            if a in src_roots:
                break
            rel.append(folders[a][0])
        years = Counter(files[i]["year"] for i in idx if files[i]["year"])
        if not years:
            years = Counter(m.group(0) for n in names_of(d) for m in [re.search(r"(19|20)\d\d", n)] if m)
        rel_path = "/".join(reversed(rel))
        if years:
            return f"{year_base}/{years.most_common(1)[0][0]}/{rel_path}", "in a year folder from the date taken"
        return f"{year_base}/Undated/{rel_path}", "no date found"

    moves, seen_keys = [], set()
    for d, idx in sorted(by_folder.items(), key=lambda kv: path_of(kv[0]).lower()):
        unique = []
        for i in idx:  # one copy of each photo, even if the source holds it twice
            if not filed_copies(i) and files[i]["key"] not in seen_keys:
                seen_keys.add(files[i]["key"])
                unique.append(i)
        if not unique:
            continue
        dest, why = destination(d, idx)
        for i in unique:
            moves.append({"id": files[i]["id"], "name": files[i]["name"], "from": path_of(d), "to": dest,
                          "why": why, "size": files[i]["size"]})

    # Avoid name clashes in each destination folder.
    existing = defaultdict(set)
    for f in files:
        existing[path_of(f["folder"]).lower()].add(f["name"].lower())
    for m in moves:
        taken_names = existing[m["to"].lower()]
        stem, ext = os.path.splitext(m["name"])
        new, n = m["name"], 2
        while new.lower() in taken_names:
            new, n = f"{stem} ({n}){ext}", n + 1
        taken_names.add(new.lower())
        m["new_name"] = new

    total = sum(len(v) for v in by_folder.values())
    return {"sources": [path_of(r) for r in src_roots], "total": total, "moves": moves}


def write_report(p):
    e = html.escape
    groups = defaultdict(list)
    for m in p["moves"]:
        groups[(m["to"], m["why"])].append(m)
    rows = "".join(
        f"<tr><td><b>{e(to)}</b><br><span class=dim>{e(why)}</span></td><td>{len(ms):,}</td>"
        f"<td><details><summary>from {e(ms[0]['from'])}{' and others' if len({x['from'] for x in ms}) > 1 else ''}</summary>"
        + "<br>".join(e(f"{x['from']}/{x['name']}") + (e(f" → {x['new_name']}") if x["new_name"] != x["name"] else "")
                      for x in ms) + "</details></td></tr>"
        for (to, why), ms in sorted(groups.items(), key=lambda kv: kv[0][0].lower())
    )
    page = f"""<!doctype html><meta charset=utf-8><title>Rehome plan</title>
<style>body{{font:15px system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
table{{border-collapse:collapse;width:100%}} td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
th{{background:#f4f4f4}} .dim{{color:#777}} summary{{cursor:pointer;color:#555}}</style>
<h1>Photos to move out of {e(', '.join(p['sources']))}</h1>
<p>{len(p['moves']):,} of its {p['total']:,} files ({gb(sum(m['size'] for m in p['moves']))}) aren't filed anywhere else.
They would move to the folders below; the rest are already filed. Nothing has been changed yet.
After moving, run duplicates.py again and the whole folder should show as safe to delete.</p>
<table><tr><th>Moves to</th><th>Photos</th><th>Which</th></tr>{rows or "<tr><td colspan=3>Nothing to move.</td></tr>"}</table>"""
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(page)
    with open(PLAN_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["From", "File", "To", "New name", "Why"])
        for m in p["moves"]:
            w.writerow([m["from"], m["name"], m["to"], m["new_name"], m["why"]])


class FolderMaker:
    """Finds or creates folders by path, starting from the top of OneDrive."""

    def __init__(self, od, root_id, folders, path_of):
        self.od, self.root_id = od, root_id
        self.by_path = {path_of(f).lower(): f for f in folders if f != root_id}
        self.lock = threading.RLock()  # several moves at once must not create a folder twice

    def get(self, path: str) -> str:
        with self.lock:
            return self._get(path)

    def _get(self, path: str) -> str:
        key = path.lower()
        if key in self.by_path:
            return self.by_path[key]
        parent_path, _, name = path.rpartition("/")
        parent_id = self._get(parent_path) if parent_path else self.root_id
        r = self.od.request("POST", f"/me/drive/items/{q(parent_id)}/children",
                            json={"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"})
        if r.status_code == 409:
            r = self.od.request("GET", f"/me/drive/items/{q(parent_id)}:/{quote(name)}")
        r.raise_for_status()
        self.by_path[key] = r.json()["id"]
        return self.by_path[key]


def _why(r) -> str:
    """OneDrive's own explanation of a refused request, for the log."""
    if r.status_code < 400:
        return ""
    try:
        e = r.json().get("error", {})
        return " - ".join(x for x in (e.get("code"), e.get("message")) if x)
    except ValueError:
        return ""


def move_files(od, root_id, folders, moves, progress=None):
    """Moves each planned file, creating folders as needed. progress(message, done, total)
    is called as it goes. Returns a summary."""
    report = progress or (lambda msg, done=None, total=None: say(msg))

    def path_of(fid):
        out, cur = [], fid
        while cur is not None and cur in folders and cur != root_id:
            out.append(folders[cur][0])
            cur = folders[cur][1]
        return "/".join(reversed(out))

    maker = FolderMaker(od, root_id, folders, path_of)
    log_path = os.path.join(DATA, f"moved-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    done = failed = n = 0
    stopped = False

    def move(m):
        body = {"parentReference": {"id": maker.get(m["to"])}}
        if m["new_name"] != m["name"]:
            body["name"] = m["new_name"]
        r = od.request("PATCH", f"/me/drive/items/{q(m['id'])}", json=body)
        return r.status_code, _why(r)

    with open(log_path, "w", encoding="utf-8-sig", newline="") as log:
        w = csv.writer(log)
        w.writerow(["From", "File", "To", "New name", "Result"])
        for m, res, err in parallel(moves, move):
            if m is None:
                stopped = True
                break
            status, why = res if res else (None, "")
            ok = err is None and status in (200, 201)
            done, failed, n = done + ok, failed + (not ok), n + 1
            w.writerow([m["from"], m["name"], m["to"], m["new_name"],
                        "ok" if ok else f"failed ({err or status}{': ' + why if why else ''})"])
            log.flush()
            report(f"Moving… {n:,} of {len(moves):,}", n, len(moves))
    return {"done": done, "failed": failed, "log": log_path, "stopped": stopped}


def do_moves(od, root_id, folders, p):
    if not p["moves"]:
        print("Nothing to move.")
        return
    print(f"\n{len(p['moves']):,} photos will be moved into {len({m['to'] for m in p['moves']})} folders "
          f"(see the report). Nothing is deleted.")
    if input("Type MOVE to go ahead, or anything else to stop: ").strip() != "MOVE":
        print("Stopped. Nothing was moved.")
        return
    r = move_files(od, root_id, folders, p["moves"])
    if r["stopped"]:
        print("\nLost the connection to OneDrive, so it stopped. Nothing is half-done: run it again to carry on.")
    print(f"\rDone: {r['done']:,} moved, {r['failed']:,} failed. Log: {r['log']}".ljust(110))
    if r["failed"]:
        print("Run this again to retry; photos already moved won't be planned again.")


def main():
    ap = argparse.ArgumentParser(description="Move photos that only exist in one folder into your filed folders.")
    ap.add_argument("folder", help="text in the path of the folder to empty, e.g. Zenfolio_Mirror")
    ap.add_argument("--clean", action="append", default=[], metavar="TEXT",
                    help="folders being cleared out (like Camera Roll); copies there don't count")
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
        p = plan(root_id, pics_id, folders, items, args.folder, args.clean)
    except ValueError as e:
        print(f"\r{e}".ljust(110))
        sys.exit(1)
    if p is None:
        print(f'No folder in Pictures matches "{args.folder}".')
        sys.exit(1)
    write_report(p)
    print(f"\r{len(p['moves']):,} of {p['total']:,} files in {', '.join(p['sources'])} aren't filed anywhere else. "
          f"Plan: {REPORT}".ljust(110))
    webbrowser.open("file:///" + REPORT.replace("\\", "/"))
    if args.move:
        do_moves(od, root_id, folders, p)


if __name__ == "__main__":
    main()
