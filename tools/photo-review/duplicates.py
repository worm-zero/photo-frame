"""Duplicate finder: which OneDrive folders and files could you delete because they are
also saved somewhere else?

Run it from this folder:
    .\\.venv\\Scripts\\python.exe duplicates.py
        Reads OneDrive and writes a report to data\\duplicates.html. Changes nothing.
    .\\.venv\\Scripts\\python.exe duplicates.py --keep "zenfolio_mirror"
        Never suggest deleting folders whose path contains this text (repeatable).
    .\\.venv\\Scripts\\python.exe duplicates.py --clean "Andy's Photos/Camera"
        Treat another dumping-ground folder like Camera Roll (repeatable).
    .\\.venv\\Scripts\\python.exe duplicates.py --everywhere
        Look at your whole OneDrive, not just Pictures.
    .\\.venv\\Scripts\\python.exe duplicates.py --delete
        After the report, offers to move the duplicate files in Camera Roll to the
        OneDrive recycle bin (asks you to type DELETE first). Whole folders are left
        for you to delete yourself.

Files count as the same when OneDrive's fingerprint (hash) and size match, so a copy
with a different name still counts, and a photo that has been edited or turned doesn't.

Which copy is kept, when there's a choice:
  1. folders you name with --keep
  2. folders filed by year (a folder called 2014, or anything inside one)
  3. other folders
  4. folders named like temporary copies (temp, copy, backup…)
  5. Camera Roll, where the phone puts everything by default
Camera Roll is cleaned file by file rather than as a whole folder, because the phone
keeps uploading new photos there. A folder is only offered for deletion when every file
in it has a copy in a folder at least as high on that list, so a year folder is never
deleted in favour of a temporary or camera copy.
"""

import argparse
import csv
import html
import json
import os
import re
import sys
import time
import webbrowser

import requests
from collections import Counter, defaultdict

from onedrive import NotSignedIn, OneDrive, q

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REPORT = os.path.join(DATA, "duplicates.html")
CLEAN_LIST = os.path.join(DATA, "camera-roll-duplicates.csv")
DEFAULT_CLIENT_ID = "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"

# System clutter that shouldn't stop a folder counting as a duplicate.
JUNK = {"desktop.ini", "thumbs.db", ".ds_store", "picasa.ini", ".picasa.ini", "zbthumbnail.info"}
TEMPISH = ("temp", "tmp", "copy", "backup", "dump", "unsorted")
CLEAN = ("camera roll",)
YEAR = re.compile(r"^(19|20)\d\d\b")
PARTIAL_MIN = 0.5    # also list folders at least this duplicated...
PARTIAL_FILES = 20   # ...with at least this many files
SHOW_FILES = 40      # file names to show per list


def say(msg):
    print("\r" + msg[:110].ljust(110), end="", flush=True)


def is_junk(name: str) -> bool:
    n = name.lower()
    return n in JUNK or n.startswith("._")


def file_key(item: dict):
    hashes = (item.get("file") or {}).get("hashes") or {}
    for k in ("quickXorHash", "sha1Hash", "sha256Hash"):
        if hashes.get(k):
            return (k, hashes[k], item.get("size"))
    return ("name+size", item.get("name", "").lower(), item.get("size"))


def list_drive(od: OneDrive, everywhere: bool = False, progress=None):
    """Lists Pictures (or, with everywhere, the whole OneDrive): folders and files."""
    report = progress or say
    root = od.get_json("/me/drive/root?$select=id")
    pics = od.get_json("/me/drive/special/photos?$select=id,name")
    folders, files = {pics["id"]: (pics.get("name", "Pictures"), root["id"])}, {}
    start = "/me/drive/root" if everywhere else f"/me/drive/items/{q(pics['id'])}"
    url = start + "/delta?$select=id,name,file,folder,deleted,parentReference,size,photo,fileSystemInfo"
    seen = 0
    while url:
        page = od.get_json(url)
        for it in page.get("value", []):
            seen += 1
            # Delta can list the same item more than once, or list it and later report it
            # deleted, so keep only the latest word on each item.
            if "deleted" in it:
                folders.pop(it["id"], None)
                files.pop(it["id"], None)
                continue
            parent = (it.get("parentReference") or {}).get("id")
            if "folder" in it:
                folders[it["id"]] = (it.get("name", ""), parent if it["id"] != root["id"] else None)
            else:
                # Files, and also things that aren't plain files (OneNote notebooks, shortcuts
                # to shared folders): those make a folder unsafe to delete as a whole.
                files[it["id"]] = it
        report(f"Listing {'your OneDrive' if everywhere else 'Pictures'}… {seen:,} items so far")
        url = page.get("@odata.nextLink")
    if progress is None:
        print()
    return root["id"], pics["id"], folders, list(files.values())


def analyse(root_id, pics_id, folders, items, keep_terms=(), clean_terms=(), everywhere=False):
    keep_terms = [k.lower() for k in keep_terms if k.strip()]
    clean_labels = ["Camera Roll"] + [c.strip("/") for c in clean_terms
                                      if c.strip() and c.strip("/").split("/")[-1].lower() not in CLEAN]
    clean_terms = [c.lower().strip("/") for c in clean_terms if c.strip()]
    chain = {}

    def chain_of(fid):
        """The folder itself, then its parent, and so on up to the top of OneDrive."""
        if fid in chain:
            return chain[fid]
        out, cur, guard = [], fid, 0
        while cur is not None and cur in folders and guard < 100:
            out.append(cur)
            cur, guard = folders[cur][1], guard + 1
        chain[fid] = out
        return out

    path_cache = {}

    def path_of(fid):
        if fid not in path_cache:
            names = [folders[f][0] for f in reversed(chain_of(fid)) if f != root_id]
            path_cache[fid] = "/".join(names) or "(top of OneDrive)"
        return path_cache[fid]

    def names_of(fid):
        return [folders[a][0].lower() for a in chain_of(fid)]

    def in_clean_area(fid):
        return any(n in CLEAN for n in names_of(fid)) or any(c in path_of(fid).lower() for c in clean_terms)

    # Folders you asked to keep, and every folder above them (deleting those would take
    # the kept folder with them).
    kept_folders = set()
    for fid in folders:
        if any(k in path_of(fid).lower() for k in keep_terms):
            kept_folders.update(chain_of(fid))

    tier_cache = {}

    def tier(fid):
        if fid not in tier_cache:
            tier_cache[fid] = _tier(fid)
        return tier_cache[fid]

    def _tier(fid):
        """Lower tiers are deleted first; higher ones are the copies to keep."""
        if fid in kept_folders:
            return 4
        if in_clean_area(fid):
            return 0
        if any(YEAR.match(n) for n in names_of(fid)):
            return 3
        if any(w in n for n in names_of(fid) for w in TEMPISH):
            return 1
        return 2

    files, junk, weak, blocked = [], 0, 0, set()
    for it in items:
        parent = (it.get("parentReference") or {}).get("id")
        if parent not in folders:
            continue
        if not everywhere and pics_id not in chain_of(parent):
            continue
        if "file" not in it:
            blocked.update(chain_of(parent))  # a notebook, shortcut etc. lives here
            continue
        if is_junk(it.get("name", "")) or not it.get("size"):
            junk += 1
            continue
        key = file_key(it)
        if key[0] == "name+size":
            # No fingerprint from OneDrive: a matching name and size isn't proof of the same
            # photo, so it never counts as a copy of anything.
            weak += 1
            key = ("no fingerprint", it["id"])
        files.append({"id": it["id"], "name": it.get("name", ""), "folder": parent,
                      "size": it.get("size") or 0, "key": key})

    def library(fid):
        """The top folder in Pictures this folder belongs to, e.g. Andy's Photos."""
        ch = chain_of(fid)
        return ch[ch.index(pics_id) - 1] if pics_id in ch and ch.index(pics_id) > 0 else None

    def counts_as_copy(i, j, fid):
        """Whether file j can stand in for file i if folder fid (holding i) is deleted."""
        fi, fj = files[i]["folder"], files[j]["folder"]
        if j == i or in_clean_area(fj) or tier(fj) < max(tier(fid), tier(fi)):
            return False
        # A photo filed in someone's year folders isn't removed because a copy is filed in
        # another person's (e.g. the same photo in Andy's Photos and Helen's Photos).
        return tier(fi) < 3 or library(fi) == library(fj)

    where = defaultdict(list)  # content -> indexes of every file with that content
    for i, f in enumerate(files):
        where[f["key"]].append(i)

    total, covered, size = Counter(), Counter(), Counter()
    members = defaultdict(list)  # folder -> indexes of files anywhere beneath it
    for i, f in enumerate(files):
        # Only copies outside Camera Roll count (that's being cleared out), and only copies
        # in folders at least as high on the keep list as the folder being considered.
        others = [(j, set(chain_of(files[j]["folder"]))) for j in where[f["key"]] if j != i]
        for anc in chain_of(f["folder"]):
            total[anc] += 1
            size[anc] += f["size"]
            members[anc].append(i)
            # A copy only counts if it's outside this folder and at least as well filed as this
            # file is now (so a photo in a year folder is never "covered" by a temp copy).
            if any(anc not in oc and counts_as_copy(i, j, anc) for j, oc in others):
                covered[anc] += 1

    # ---- Whole folders ----
    protected = {root_id, pics_id}
    full = [fid for fid in total if fid not in protected and fid not in blocked and not in_clean_area(fid)
            and tier(fid) < 4 and covered[fid] == total[fid]]
    full_set = set(full)
    tops = [fid for fid in full if not any(a in full_set for a in chain_of(fid)[1:])]

    def deleted(fid, gone):
        return any(a in gone for a in chain_of(fid))

    # Choose folders that are safe to delete together: every file must keep a copy
    # outside everything chosen so far. Likely-temporary folders are considered first.
    tops.sort(key=lambda fid: (tier(fid), -total[fid]))
    chosen, held = [], []
    for fid in tops:
        gone = set(chosen) | {fid}
        ok = all(
            any(not deleted(files[j]["folder"], gone) and counts_as_copy(i, j, fid) for j in where[files[i]["key"]])
            for i in members[fid]
        )
        (chosen if ok else held).append(fid)
    gone_all = set(chosen)

    # ---- Camera Roll, file by file ----
    # A file there can go when a copy is kept somewhere that isn't Camera Roll and isn't
    # one of the folders chosen above.
    clean = []
    for i, f in enumerate(files):
        if not in_clean_area(f["folder"]) or deleted(f["folder"], gone_all):
            continue
        kept = [j for j in where[f["key"]] if j != i
                and not in_clean_area(files[j]["folder"]) and not deleted(files[j]["folder"], gone_all)]
        if kept:
            j = max(kept, key=lambda k: tier(files[k]["folder"]))  # show the year-filed copy if there is one
            clean.append({"id": f["id"], "path": f"{path_of(f['folder'])}/{f['name']}", "size": f["size"],
                          "kept": f"{path_of(files[j]['folder'])}/{files[j]['name']}"})
    clean.sort(key=lambda c: c["path"].lower())
    clean_ids = {c["id"] for c in clean}

    def gone_file(j):
        return deleted(files[j]["folder"], gone_all) or files[j]["id"] in clean_ids

    def copies_in(fid):
        tally, outside_pics = Counter(), 0
        for i in members[fid]:
            keep = {files[j]["folder"] for j in where[files[i]["key"]]
                    if not gone_file(j) and counts_as_copy(i, j, fid)}
            for d in keep:
                tally[path_of(d)] += 1
            if pics_id in chain_of(fid) and keep and not any(pics_id in chain_of(d) for d in keep):
                outside_pics += 1
        return tally.most_common(4), outside_pics

    safe = []
    for fid in chosen:
        top, outside = copies_in(fid)
        safe.append({"id": fid, "path": path_of(fid), "files": total[fid], "bytes": size[fid], "copies": top,
                     "outside_pics": outside,
                     "subfolders": sum(1 for f in folders if f != fid and fid in chain_of(f))})
    held_rows = []
    for fid in held:
        top, _ = copies_in(fid)
        held_rows.append({"path": path_of(fid), "files": total[fid], "bytes": size[fid]})

    # ---- Partly duplicated folders (outside Camera Roll) ----
    partial = []
    for fid in total:
        if fid in protected or fid in full_set or in_clean_area(fid) or deleted(fid, full_set):
            continue
        n, c = total[fid], covered[fid]
        if n >= PARTIAL_FILES and c / n >= PARTIAL_MIN:
            unique = [
                f"{path_of(files[i]['folder'])}/{files[i]['name']}" for i in members[fid]
                if not any(fid not in set(chain_of(files[j]["folder"])) for j in where[files[i]["key"]]
                           if j != i and not in_clean_area(files[j]["folder"]))
            ]
            partial.append({"path": path_of(fid), "files": n, "dupes": c, "unique": unique})
    partial.sort(key=lambda r: (-r["dupes"] / r["files"], r["path"]))

    return {"scope": "your whole OneDrive" if everywhere else "Pictures",
            "cleaned": clean_labels, "files": len(files), "junk": junk, "weak": weak, "safe": safe, "held": held_rows,
            "partial": partial[:60], "clean": clean}


def gb(n):
    return f"{n / 1024**3:.1f} GB" if n >= 1024**3 else f"{n / 1024**2:.0f} MB"


def write_report(r, keep_terms=()):
    e = html.escape

    def copies(c):
        return "<br>".join(f"{e(p)} <span class=dim>({n:,})</span>" for p, n in c) or "—"

    rows_safe = "".join(
        f"<tr><td><b>{e(s['path'])}</b>"
        + (f"<br><span class=dim>includes {s['subfolders']} subfolder(s)</span>" if s["subfolders"] else "")
        + (f"<br><span class=warn>{s['outside_pics']:,} of these are only kept outside Pictures, "
           f"so the frame would stop showing them</span>" if s["outside_pics"] else "")
        + f"</td><td>{s['files']:,}</td><td>{gb(s['bytes'])}</td><td>{copies(s['copies'])}</td></tr>"
        for s in r["safe"]
    )
    rows_held = "".join(
        f"<tr><td><b>{e(h['path'])}</b></td><td>{h['files']:,}</td><td>{gb(h['bytes'])}</td></tr>"
        for h in r["held"]
    )
    rows_partial = "".join(
        f"<tr><td><b>{e(p['path'])}</b><details><summary>{len(p['unique']):,} file(s) not filed anywhere else</summary>"
        + "<br>".join(e(u) for u in p["unique"][:SHOW_FILES])
        + (f"<br>…and {len(p['unique']) - SHOW_FILES:,} more" if len(p["unique"]) > SHOW_FILES else "")
        + f"</details></td><td>{p['files']:,}</td><td>{p['dupes'] / p['files']:.0%}</td></tr>"
        for p in r["partial"]
    )
    clean = r["clean"]
    clean_rows = "".join(
        f"<tr><td>{e(c['path'])}</td><td>{e(c['kept'])}</td></tr>" for c in clean[:SHOW_FILES]
    )
    total_safe = sum(s["bytes"] for s in r["safe"])
    kept_note = f" Folders containing {', '.join(repr(k) for k in keep_terms)} are always kept." if keep_terms else ""
    page = f"""<!doctype html><meta charset=utf-8><title>Duplicates</title>
<style>
body{{font:15px system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
table{{border-collapse:collapse;width:100%;margin:8px 0 28px}}
td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
th{{background:#f4f4f4}} .dim{{color:#777}} .warn{{color:#b45309}} summary{{cursor:pointer;color:#555}}
code{{background:#f4f4f4;padding:2px 5px}}
</style>
<h1>Duplicates in your OneDrive</h1>
<p class=dim>Checked {r['files']:,} files in {e(r['scope'])} on {time.strftime('%d %b %Y %H:%M')}. Nothing has been changed.
Files match when their content is identical, whatever they are called.
{f"{r['weak']:,} files had no fingerprint and were matched on name and size instead." if r['weak'] else ""}
When there's a choice, copies in year folders (such as 2014) are kept, and Camera Roll and temporary-looking
folders are cleared first.{e(kept_note)}</p>

<h2>Folders safe to delete ({len(r['safe'])} folders, {gb(total_safe)})</h2>
<p>Every file in these folders is also saved somewhere you're keeping, so you can delete all of them together,
along with the Camera Roll files below. Deleted folders go to the OneDrive recycle bin first.</p>
<table><tr><th>Folder</th><th>Files</th><th>Size</th><th>The copies you keep are in</th></tr>{rows_safe or "<tr><td colspan=4>None found.</td></tr>"}</table>

<h2>Duplicate files in {e(", ".join(r["cleaned"]))} ({len(clean):,} files, {gb(sum(c['size'] for c in clean))})</h2>
<p>These are already filed somewhere else. To move them all to the OneDrive recycle bin, run
<code>.\\.venv\\Scripts\\python.exe duplicates.py --delete</code>. The full list is in
<code>data\\camera-roll-duplicates.csv</code>. Photos only in Camera Roll are left alone.</p>
<table><tr><th>In Camera Roll</th><th>Already filed as</th></tr>{clean_rows or "<tr><td colspan=2>None.</td></tr>"}</table>
{f"<p class=dim>…and {len(clean) - SHOW_FILES:,} more.</p>" if len(clean) > SHOW_FILES else ""}

<h2>Keep these ({len(r['held'])} folders)</h2>
<p>These are complete duplicates too, but they hold the copies being kept for the folders above.
Don't delete them as well, or you'd lose photos.</p>
<table><tr><th>Folder</th><th>Files</th><th>Size</th></tr>{rows_held or "<tr><td colspan=3>None.</td></tr>"}</table>

<h2>Mostly duplicated</h2>
<p>At least half the files are filed elsewhere too. Move the listed files somewhere you're keeping first,
then run this again. (A copy in Camera Roll doesn't count, as that's being cleared out.)</p>
<table><tr><th>Folder</th><th>Files</th><th>Duplicated</th></tr>{rows_partial or "<tr><td colspan=3>None.</td></tr>"}</table>
"""
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(page)
    with open(CLEAN_LIST, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["In Camera Roll", "Already filed as", "Size (bytes)"])
        for c in clean:
            w.writerow([c["path"], c["kept"], c["size"]])


def delete_files(od: OneDrive, clean: list, progress=None, folders=()):
    """Moves the listed duplicate files, then the listed folders, to the recycle bin.
    progress(message, done, total) is called as it goes. Returns a summary."""
    report = progress or (lambda msg, done=None, total=None: say(msg))
    todo = [("file", c["id"], c["path"], c.get("kept", "")) for c in clean] + \
           [("folder", f["id"], f["path"], "") for f in folders]
    log_path = os.path.join(DATA, f"deleted-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    done = failed = 0
    stopped = False
    with open(log_path, "w", encoding="utf-8-sig", newline="") as log:
        w = csv.writer(log)
        w.writerow(["Deleted", "Already filed as", "Result"])
        for n, (kind, item_id, path, kept) in enumerate(todo, 1):
            try:
                r = od.request("DELETE", f"/me/drive/items/{q(item_id)}")
            except requests.RequestException:
                stopped = True
                break
            ok = r.status_code in (204, 404)
            done, failed = done + ok, failed + (not ok)
            w.writerow([path + ("/" if kind == "folder" else ""), kept, "ok" if ok else f"failed ({r.status_code})"])
            report(f"Moving to the recycle bin… {n:,} of {len(todo):,}", n, len(todo))
    return {"done": done, "failed": failed, "stopped": stopped, "log": log_path}


def delete_clean(od: OneDrive, clean: list):
    if not clean:
        print("There are no duplicate Camera Roll files to delete.")
        return
    print(f"\n{len(clean):,} Camera Roll files ({gb(sum(c['size'] for c in clean))}) are already filed elsewhere.")
    print("They'll go to the OneDrive recycle bin, where they stay for about 30 days (less if the bin gets very full).")
    if input("Type DELETE to go ahead, or anything else to stop: ").strip() != "DELETE":
        print("Stopped. Nothing was deleted.")
        return
    r = delete_files(od, clean)
    if r["stopped"]:
        print(f"\nLost the connection to OneDrive after {r['done']:,} files. Nothing is half-done: "
              "run the same command again to carry on.")
    print(f"\rDone: {r['done']:,} moved to the recycle bin, {r['failed']:,} failed. Log: {r['log']}".ljust(110))
    if r["failed"]:
        print("Run this again to retry the ones that failed.")


def main():
    ap = argparse.ArgumentParser(description="Find duplicate folders and files in OneDrive.")
    ap.add_argument("--keep", action="append", default=[], metavar="TEXT",
                    help="never suggest deleting folders whose path contains TEXT")
    ap.add_argument("--clean", action="append", default=[], metavar="TEXT",
                    help="treat folders whose path contains TEXT like Camera Roll")
    ap.add_argument("--everywhere", action="store_true",
                    help="look at the whole OneDrive, not just Pictures")
    ap.add_argument("--delete", action="store_true",
                    help="offer to move the duplicate Camera Roll files to the recycle bin")
    args = ap.parse_args()

    config = {"client_id": DEFAULT_CLIENT_ID}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    try:
        root_id, pics_id, folders, items = list_drive(od, args.everywhere)
    except NotSignedIn:
        print("Not signed in. Start the review tool with run.bat, sign in, then run this again.")
        sys.exit(1)
    say("Comparing files…")
    result = analyse(root_id, pics_id, folders, items, args.keep, args.clean, args.everywhere)
    write_report(result, args.keep)
    print(f"\rDone: {len(result['safe'])} folder(s) safe to delete, "
          f"{len(result['clean']):,} duplicate file(s) in Camera Roll. Report: {REPORT}".ljust(110))
    webbrowser.open("file:///" + REPORT.replace("\\", "/"))
    if args.delete:
        delete_clean(od, result["clean"])


if __name__ == "__main__":
    main()
