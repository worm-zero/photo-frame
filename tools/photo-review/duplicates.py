"""Duplicate folder finder: which OneDrive folders could you delete because every file in
them is also saved somewhere else?

Run it from this folder with:  .\\.venv\\Scripts\\python.exe duplicates.py
It only reads OneDrive; it never deletes or changes anything. It writes a report to
data\\duplicates.html and opens it in your browser.

Files count as the same when OneDrive's fingerprint (hash) and size match, so a copy
with a different name still counts, and a photo that has been edited or turned doesn't.
"""

import html
import json
import os
import sys
import time
import webbrowser
from collections import Counter, defaultdict

from onedrive import NotSignedIn, OneDrive

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
REPORT = os.path.join(DATA, "duplicates.html")
DEFAULT_CLIENT_ID = "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"

# System clutter that shouldn't stop a folder counting as a duplicate.
JUNK = {"desktop.ini", "thumbs.db", ".ds_store", "picasa.ini", ".picasa.ini", "zbthumbnail.info"}
# Words that suggest a folder is a temporary copy; those are offered for deletion first.
TEMPISH = ("temp", "tmp", "copy", "backup", "old", "import", "upload", "dump", "misc", "unsorted")
PARTIAL_MIN = 0.5    # also list folders at least this duplicated...
PARTIAL_FILES = 20   # ...with at least this many files
SHOW_UNIQUE = 40     # names of unique files to list per partly-duplicated folder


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


def list_drive(od: OneDrive):
    root = od.get_json("/me/drive/root?$select=id")
    pics = od.get_json("/me/drive/special/photos?$select=id")
    folders, files = {}, []
    url = "/me/drive/root/delta?$select=id,name,file,folder,deleted,parentReference,size"
    seen = 0
    while url:
        page = od.get_json(url)
        for it in page.get("value", []):
            seen += 1
            if "deleted" in it:
                continue
            parent = (it.get("parentReference") or {}).get("id")
            if "folder" in it:
                folders[it["id"]] = (it.get("name", ""), parent if it["id"] != root["id"] else None)
            elif "file" in it:
                files.append(it)
        say(f"Listing your OneDrive… {seen:,} items so far")
        url = page.get("@odata.nextLink")
    print()
    return root["id"], pics["id"], folders, files


def analyse(root_id, pics_id, folders, items):
    # Ancestor chain of every folder (itself first, the drive's root last).
    chain = {}

    def chain_of(fid):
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

    files, junk = [], 0
    for it in items:
        if is_junk(it.get("name", "")) or not it.get("size"):
            junk += 1
            continue
        parent = (it.get("parentReference") or {}).get("id")
        if parent not in folders:
            continue
        files.append({"name": it.get("name", ""), "folder": parent, "size": it.get("size") or 0,
                      "key": file_key(it)})

    where = defaultdict(list)  # key -> indexes of files with that content
    for i, f in enumerate(files):
        where[f["key"]].append(i)

    total, covered, size = Counter(), Counter(), Counter()
    members = defaultdict(list)  # folder -> indexes of files anywhere beneath it
    for i, f in enumerate(files):
        others = [files[j]["folder"] for j in where[f["key"]] if j != i]
        other_chains = [set(chain_of(d)) for d in others]
        for anc in chain_of(f["folder"]):
            total[anc] += 1
            size[anc] += f["size"]
            members[anc].append(i)
            if any(anc not in oc for oc in other_chains):
                covered[anc] += 1

    protected = {root_id, pics_id}
    full = [fid for fid in total if fid not in protected and total[fid] and covered[fid] == total[fid]]
    full_set = set(full)
    # Only the outermost fully-duplicated folder; its subfolders go with it.
    tops = [fid for fid in full if not any(a in full_set for a in chain_of(fid)[1:])]

    def tempish(fid):
        return any(w in folders[fid][0].lower() for w in TEMPISH)

    # Pick folders that are safe to delete together: every file must keep at least one
    # copy outside everything chosen so far.
    tops.sort(key=lambda fid: (not tempish(fid), -total[fid]))
    chosen, held = [], []

    def deleted(fid, gone):
        return any(a in gone for a in chain_of(fid))

    for fid in tops:
        gone = set(chosen) | {fid}
        ok = all(
            any(not deleted(files[j]["folder"], gone) for j in where[files[i]["key"]] if j != i)
            for i in members[fid]
        )
        (chosen if ok else held).append(fid)

    def copies_in(fid, gone):
        tally = Counter()
        outside_pics = 0
        for i in members[fid]:
            keep = [files[j]["folder"] for j in where[files[i]["key"]] if j != i and not deleted(files[j]["folder"], gone)]
            for d in set(keep):
                tally[path_of(d)] += 1
            if pics_id in chain_of(fid) and keep and not any(pics_id in chain_of(d) for d in keep):
                outside_pics += 1
        return tally.most_common(4), outside_pics

    gone_all = set(chosen)
    safe = []
    for fid in chosen:
        top, outside = copies_in(fid, gone_all)
        safe.append({"path": path_of(fid), "files": total[fid], "bytes": size[fid], "copies": top,
                     "outside_pics": outside, "subfolders": sum(1 for f in folders if f != fid and fid in chain_of(f))})
    held_rows = []
    for fid in held:
        top, _ = copies_in(fid, set())
        held_rows.append({"path": path_of(fid), "files": total[fid], "bytes": size[fid], "copies": top})

    partial = []
    for fid in total:
        if fid in protected or fid in full_set or any(a in full_set for a in chain_of(fid)):
            continue
        n, c = total[fid], covered[fid]
        if n >= PARTIAL_FILES and c / n >= PARTIAL_MIN:
            unique = []
            for i in members[fid]:
                if not any(fid not in set(chain_of(files[j]["folder"])) for j in where[files[i]["key"]] if j != i):
                    unique.append(f"{path_of(files[i]['folder'])}/{files[i]['name']}")
            partial.append({"path": path_of(fid), "files": n, "dupes": c, "unique": unique})
    # Show the outermost partly-duplicated folders first, most duplicated first.
    partial.sort(key=lambda r: (-r["dupes"] / r["files"], r["path"]))

    weak = sum(1 for f in files if f["key"][0] == "name+size")
    return {"files": len(files), "junk": junk, "weak": weak, "safe": safe, "held": held_rows, "partial": partial[:60]}


def gb(n):
    return f"{n / 1024**3:.1f} GB" if n >= 1024**3 else f"{n / 1024**2:.0f} MB"


def write_report(r):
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
        f"<tr><td><b>{e(h['path'])}</b></td><td>{h['files']:,}</td><td>{gb(h['bytes'])}</td><td>{copies(h['copies'])}</td></tr>"
        for h in r["held"]
    )
    rows_partial = "".join(
        f"<tr><td><b>{e(p['path'])}</b><details><summary>{len(p['unique']):,} file(s) not saved anywhere else</summary>"
        + "<br>".join(e(u) for u in p["unique"][:SHOW_UNIQUE])
        + (f"<br>…and {len(p['unique']) - SHOW_UNIQUE:,} more" if len(p["unique"]) > SHOW_UNIQUE else "")
        + f"</details></td><td>{p['files']:,}</td><td>{p['dupes'] / p['files']:.0%}</td></tr>"
        for p in r["partial"]
    )
    total_safe = sum(s["bytes"] for s in r["safe"])
    page = f"""<!doctype html><meta charset=utf-8><title>Duplicate folders</title>
<style>
body{{font:15px system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
table{{border-collapse:collapse;width:100%;margin:8px 0 28px}}
td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}
th{{background:#f4f4f4}} .dim{{color:#777}} .warn{{color:#b45309}} summary{{cursor:pointer;color:#555}}
</style>
<h1>Duplicate folders in your OneDrive</h1>
<p class=dim>Checked {r['files']:,} files on {time.strftime('%d %b %Y %H:%M')}. Nothing has been changed.
Files match when their content is identical, whatever they are called.
{f"{r['weak']:,} files had no fingerprint and were matched on name and size instead." if r['weak'] else ""}</p>

<h2>Safe to delete ({len(r['safe'])} folders, {gb(total_safe)})</h2>
<p>Every file in these folders is also saved somewhere else, and that other copy isn't in any other folder
on this list, so you can delete all of them together. Deleted folders go to the OneDrive recycle bin first.</p>
<table><tr><th>Folder</th><th>Files</th><th>Size</th><th>The other copies are in</th></tr>{rows_safe or "<tr><td colspan=4>None found.</td></tr>"}</table>

<h2>Copies of each other: keep one ({len(r['held'])} folders)</h2>
<p>These are complete duplicates too, but their other copies are in folders from the list above (or each other).
Deleting one is fine; deleting all of them would lose photos.</p>
<table><tr><th>Folder</th><th>Files</th><th>Size</th><th>The other copies are in</th></tr>{rows_held or "<tr><td colspan=4>None.</td></tr>"}</table>

<h2>Mostly duplicated</h2>
<p>At least half the files are saved elsewhere. Move the listed unique files somewhere you're keeping first,
then run this again.</p>
<table><tr><th>Folder</th><th>Files</th><th>Duplicated</th></tr>{rows_partial or "<tr><td colspan=3>None.</td></tr>"}</table>
"""
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(page)


def main():
    config = {"client_id": DEFAULT_CLIENT_ID}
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
    say("Comparing files…")
    result = analyse(root_id, pics_id, folders, items)
    write_report(result)
    print(f"\rDone: {len(result['safe'])} folder(s) safe to delete. Report: {REPORT}".ljust(110))
    webbrowser.open("file:///" + REPORT.replace("\\", "/"))


if __name__ == "__main__":
    main()
