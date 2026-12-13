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
from concurrent.futures import ThreadPoolExecutor, as_completed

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
# Whole words only, so "Temple" or "Contemporary" aren't taken for temporary folders.
TEMPISH_RE = re.compile(r"(?<![a-z])(temps?|tmp|cop(y|ies)|backups?|dumps?|unsorted)(?![a-z])")
# Only these mean "can't reach OneDrive"; other errors (a file that's gone, a full drive)
# are a problem with one item, not a reason to stop everything.
CONNECTION_ERRORS = (requests.ConnectionError, requests.Timeout)


class Refusal(ValueError):
    """A plain-English reason a tool won't do what was asked."""


WORKERS = 6  # OneDrive requests in flight at once: much faster, still well within its limits


def copy_marks(name: str) -> int:
    """How many "this is a copy" markers a file name has: " (2)", " - Copy", "Copy of "…"""
    stem = os.path.splitext(name)[0]
    return (len(re.findall(r" \(\d+\)", stem)) + len(re.findall(r" - copy\b", stem, re.I))
            + (1 if re.match(r"copy (\(\d+\) )?of ", stem, re.I) else 0))


def parallel(items, work, workers=WORKERS):
    """Runs work(item) for each item, several at once, yielding (item, result, error) as
    each finishes. If OneDrive can't be reached at all (after the usual retries), stops
    starting new ones, reports the ones already under way, and yields a final
    (None, "stopped", None)."""
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, it): it for it in items}
        handled, stopped = set(), False
        try:
            for fut in as_completed(futures):
                handled.add(fut)
                try:
                    result = fut.result()
                except CONNECTION_ERRORS:
                    stopped = True
                    break
                except NotSignedIn:
                    raise  # signed out part-way: stop the whole job (nothing queued runs)
                except Exception as e:  # noqa: BLE001 - a problem with this item only
                    yield futures[fut], None, e
                    continue
                yield futures[fut], result, None
        finally:
            # However this ends (finished, connection lost, or the caller stopped early), start
            # nothing new. Items already under way finish; nothing queued runs unrecorded.
            for f in futures:
                f.cancel()
    if stopped:
        for fut, it in futures.items():  # ones that were already under way when it stopped
            if fut not in handled and fut.done() and not fut.cancelled() and fut.exception() is None:
                yield it, fut.result(), None
        yield None, "stopped", None


def is_tempish(name: str) -> bool:
    return bool(TEMPISH_RE.search(name.lower()))


def under(path: str, prefix: str) -> bool:
    """Whether path is the folder prefix or inside it (case-insensitive)."""
    path, prefix = path.lower().strip("/"), prefix.lower().strip("/")
    return path == prefix or path.startswith(prefix + "/")
CLEAN = ("camera roll",)
# A top folder in Pictures named like "Helen's Photos" is someone's library, even before it
# has year folders.
PERSON_RE = re.compile(r"['’]s (photos|pictures)$", re.I)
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


def list_drive(od: OneDrive, everywhere: bool = False, progress=None, full: bool = False):
    """Lists Pictures (or, with everywhere, the whole OneDrive): folders and files. Uses the
    saved listing, fetching only what changed since last time."""
    import listing  # here to keep this module usable on its own
    result = listing.load(od, DATA, everywhere, progress or say, full)
    if progress is None:
        print()
    return result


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

    chain_sets = {}

    def chain_set(fid):
        if fid not in chain_sets:
            chain_sets[fid] = frozenset(chain_of(fid))
        return chain_sets[fid]

    path_cache = {}

    def path_of(fid):
        if fid not in path_cache:
            names = [folders[f][0] for f in reversed(chain_of(fid)) if f != root_id]
            path_cache[fid] = "/".join(names) or "(top of OneDrive)"
        return path_cache[fid]

    def names_of(fid):
        return [folders[a][0].lower() for a in chain_of(fid)]

    pics_path = path_of(pics_id) if pics_id in folders else "Pictures"
    clean_prefixes = [c if under(c, pics_path) or "/" not in c else f"{pics_path.lower()}/{c}" for c in clean_terms]

    def in_clean_area(fid):
        # Folders named Camera Roll anywhere, plus the folders you listed (and what's inside
        # them). A name without a "/" matches folders with exactly that name.
        names = names_of(fid)
        return (any(n in CLEAN for n in names)
                or any(under(path_of(fid), c) for c in clean_prefixes if "/" in c)
                or any(c in names for c in clean_terms if "/" not in c))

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
        if any(is_tempish(n) for n in names_of(fid)):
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

    # People's libraries: the top folders in Pictures that hold year folders (Andy's Photos,
    # Helen's Photos), not counting year folders a phone makes inside Camera Roll.
    person_libs = {library(f) for f in folders
                   if YEAR.match(folders[f][0].lower()) and not in_clean_area(f) and library(f) not in (None, f)}
    person_libs |= {f for f, (name, parent) in folders.items() if parent == pics_id and PERSON_RE.search(name)}

    def counts_as_copy(i, j, fid):
        """Whether file j can stand in for file i if folder fid (holding i) is deleted."""
        fi, fj = files[i]["folder"], files[j]["folder"]
        if j == i or in_clean_area(fj) or tier(fj) < max(tier(fid), tier(fi)):
            return False
        # Nothing in one person's library is removed because a copy is in the other's (the same
        # photo in Andy's Photos and Helen's Photos stays in both), whatever folder it's in.
        # A photo in a person's library only counts as kept if it's kept in that same library.
        li = library(fi)
        return li not in person_libs or library(fj) == li

    where = defaultdict(list)  # content -> indexes of every file with that content
    for i, f in enumerate(files):
        where[f["key"]].append(i)

    total, covered, size = Counter(), Counter(), Counter()
    members = defaultdict(list)  # folder -> indexes of files anywhere beneath it
    for i, f in enumerate(files):
        # Only copies outside Camera Roll count (that's being cleared out), and only copies
        # in folders at least as high on the keep list as the folder being considered.
        others = [(j, chain_set(files[j]["folder"])) for j in where[f["key"]] if j != i]
        for anc in chain_of(f["folder"]):
            total[anc] += 1
            size[anc] += f["size"]
            members[anc].append(i)
            # A copy only counts if it's outside this folder and at least as well filed as this
            # file is now (so a photo in a year folder is never "covered" by a temp copy).
            if any(anc not in oc and counts_as_copy(i, j, anc) for j, oc in others):
                covered[anc] += 1

    # ---- Whole folders ----
    # Never offer the drive's top-level folders (Documents, Desktop, Pictures …) as a whole.
    protected = {root_id, pics_id} | {f for f, (_, parent) in folders.items() if parent == root_id} | person_libs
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
    def main_copy_folder(fid):
        tally = Counter()
        for i in members[fid]:
            for j in where[files[i]["key"]]:
                if counts_as_copy(i, j, fid) and fid not in chain_of(files[j]["folder"]):
                    tally[files[j]["folder"]] += 1
        return tally.most_common(1)[0][0] if tally else None

    curated = []
    for fid in tops:
        # A small hand-picked folder (an album) whose photos also sit in a bigger folder of the
        # same standing, e.g. 2014/Cornwall inside 2014/Phone, is kept: that's filing, not waste.
        main = main_copy_folder(fid)
        if main and tier(main) == tier(fid) and total[main] > total[fid]:
            curated.append(fid)
            continue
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
                          "kept": f"{path_of(files[j]['folder'])}/{files[j]['name']}", "kept_id": files[j]["id"]})
    clean_ids = {c["id"] for c in clean}

    # ---- The same photo more than once in one folder (e.g. IMG_1.jpg and IMG_1 (2).jpg) ----
    same_folder = defaultdict(list)
    for i, f in enumerate(files):
        if f["key"][0] != "no fingerprint" and not deleted(f["folder"], gone_all):
            same_folder[(f["folder"], f["key"])].append(i)
    extra = 0
    for (folder, _), idx in same_folder.items():
        if len(idx) < 2:
            continue
        # Keep the plainest name: the fewest copy markers (" (2)", " - Copy", "Copy of "), then the shortest.
        idx.sort(key=lambda k: (copy_marks(files[k]["name"]), len(files[k]["name"]), files[k]["name"]))
        keeper = files[idx[0]]
        for k in idx[1:]:
            if files[k]["id"] in clean_ids:
                continue
            clean.append({"id": files[k]["id"], "path": f"{path_of(folder)}/{files[k]['name']}", "size": files[k]["size"],
                          "kept": f"{path_of(folder)}/{keeper['name']} (same folder)", "kept_id": keeper["id"]})
            clean_ids.add(files[k]["id"])
            extra += 1
    clean.sort(key=lambda c: c["path"].lower())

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

    return {"same_folder_extras": extra, "albums_kept": [path_of(f) for f in curated],
            "scope": "your whole OneDrive" if everywhere else "Pictures",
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

<h2>Duplicate files to remove ({len(clean):,} files, {gb(sum(c['size'] for c in clean))})</h2>
<p>These are already filed somewhere else, or are a second copy in the same folder. Remove them from the
Tidy up page (or with <code>duplicates.py --delete</code>). The full list is in
<code>data\\camera-roll-duplicates.csv</code>. Photos that exist only here are left alone.</p>
<table><tr><th>Duplicate</th><th>Kept as</th></tr>{clean_rows or "<tr><td colspan=2>None.</td></tr>"}</table>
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
    # Folders first: they're quick, so nothing new can arrive in them while a long list of
    # files is being worked through.
    todo = [("folder", f["id"], f["path"], "") for f in folders] + \
           [("file", c["id"], c["path"], c.get("kept", "")) for c in clean]
    log_path = os.path.join(DATA, f"deleted-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    done = failed = n = 0
    stopped = False
    deleted_ids = []

    def delete(item):
        r = od.request("DELETE", f"/me/drive/items/{q(item[1])}")
        if r.status_code in (204, 404):
            return r.status_code
        try:
            e = r.json().get("error", {})
            return f"{r.status_code}: {e.get('code', '')} - {e.get('message', '')}"
        except ValueError:
            return r.status_code

    with open(log_path, "w", encoding="utf-8-sig", newline="") as log:
        w = csv.writer(log)
        w.writerow(["Deleted", "Already filed as", "Result"])
        n_folders = len(folders)
        # Folders one by one first, then the files several at a time.
        for batch, workers in ((todo[:n_folders], 1), (todo[n_folders:], WORKERS)):
            if stopped:
                break
            for item, status, err in parallel(batch, delete, workers):
                if item is None:
                    stopped = True
                    break
                kind, _, path, kept = item
                ok = err is None and status in (204, 404)
                done, failed, n = done + ok, failed + (not ok), n + 1
                if ok:
                    deleted_ids.append(item[1])
                w.writerow([path + ("/" if kind == "folder" else ""), kept,
                            "ok" if ok else f"failed ({err or status})"])
                log.flush()  # so the log is complete even if the window is closed part-way
                report(f"Moving to the recycle bin… {n:,} of {len(todo):,}", n, len(todo))
    return {"done": done, "failed": failed, "stopped": stopped, "log": log_path, "deleted_ids": deleted_ids}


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
