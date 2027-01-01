"""A saved listing of Pictures (or the whole OneDrive), kept up to date with OneDrive's
"changes since" (delta) links, so every tool after the first only fetches what changed.

The first listing reads every item (a couple of minutes for ~15,000). Later ones ask
OneDrive only for changes since the last time, which usually takes seconds. If OneDrive
says the saved position is too old (it can), the listing simply starts afresh.
"""

import json
import os
import threading
import time

import requests

from onedrive import OneDrive, q

FIELDS = ("id,name,cTag,file,folder,image,photo,video,package,remoteItem,deleted,parentReference,size,"
          "fileSystemInfo,createdDateTime,location")
VERSION = 5  # 5: photo locations (for finding trips); a new version reads everything afresh once
FULL_EVERY = 7 * 24 * 3600  # read everything afresh at least weekly, whatever happens
_lock = threading.Lock()


def _path(data_dir: str, everywhere: bool) -> str:
    return os.path.join(data_dir, "listing-all.json" if everywhere else "listing-pictures.json")


def _save(path: str, state: dict):
    """Saves the listing; if Windows has the file locked for a moment, tries again, and if it
    still can't, carries on without saving (the next run just reads more)."""
    tmp = path + ".part"
    for attempt in range(5):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f)
            os.replace(tmp, path)
            return
        except OSError:
            time.sleep(0.5 * (attempt + 1))


def load(od: OneDrive, data_dir: str, everywhere: bool = False, progress=None, full: bool = False):
    for attempt in range(2):
        result, suspicious = _load(od, data_dir, everywhere, progress, full or attempt == 1)
        if not suspicious:
            return result
    return result


def _load(od: OneDrive, data_dir: str, everywhere: bool, progress, full: bool):
    """(root_id, pictures_id, folders {id: (name, parent_id)}, items [every non-folder item]).
    progress(message) is called as pages arrive. full=True reads everything afresh (used
    before deleting, where certainty matters more than speed)."""
    report = progress or (lambda msg, *a: None)
    with _lock:
        root = od.get_json("/me/drive/root?$select=id")["id"]
        pics = od.get_json("/me/drive/special/photos?$select=id,name")
        pics_id = pics["id"]
        path = _path(data_dir, everywhere)
        state = None
        if os.path.exists(path) and not full:
            try:
                with open(path, encoding="utf-8") as f:
                    state = json.load(f)
                if (state.get("version") != VERSION or state.get("root") != root or state.get("pics") != pics_id
                        or time.time() - state.get("full_at", 0) > FULL_EVERY):
                    state = None
            except (OSError, ValueError):
                state = None
        fresh = state is None
        if fresh:
            state = {"version": VERSION, "root": root, "pics": pics_id, "delta": None, "folders": {}, "items": {},
                     "full_at": time.time(), "odd": []}
        start = "/me/drive/root" if everywhere else f"/me/drive/items/{q(pics_id)}"
        url = state["delta"] or f"{start}/delta?$select={FIELDS}"
        what = "your OneDrive" if everywhere else "Pictures"
        seen = 0
        reported_counts = {}  # folders in this batch of changes, with how many items they hold
        while url:
            try:
                page = od.get_json(url)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 410 and not fresh:
                    # OneDrive can't give changes from that far back: read everything again.
                    fresh, seen = True, 0
                    state.update(delta=None, folders={}, items={}, full_at=time.time(), odd=[], no_location=False)
                    url = f"{start}/delta?$select={FIELDS}"
                    continue
                if (e.response is not None and e.response.status_code == 400 and seen == 0
                        and ",location" in url):
                    # Just in case OneDrive won't give locations: carry on without them.
                    url = url.replace(",location", "")
                    state["no_location"] = True
                    continue
                raise
            for it in page.get("value", []):
                seen += 1
                iid = it["id"]
                if "deleted" in it:
                    state["folders"].pop(iid, None)
                    state["items"].pop(iid, None)
                    continue
                parent = (it.get("parentReference") or {}).get("id")
                if "folder" in it:
                    state["folders"][iid] = [it.get("name", ""), parent if iid != root else None]
                    state["items"].pop(iid, None)
                    if it["folder"].get("childCount") is not None:
                        reported_counts[iid] = it["folder"]["childCount"]
                else:
                    state["items"][iid] = it
                    state["folders"].pop(iid, None)
            report(f"{'Listing' if fresh else 'Fetching changes to'} {what}… {seen:,} items")
            url = page.get("@odata.nextLink")
            if not url:
                state["delta"] = page.get("@odata.deltaLink")

        # A check that nothing was missed: each folder reported in this batch should hold as
        # many items as OneDrive says it has. (If a folder is moved in from elsewhere, OneDrive
        # may not list what's inside it.) If not, read everything afresh.
        held = {}
        for v in state["folders"].values():
            held[v[1]] = held.get(v[1], 0) + 1
        for it in state["items"].values():
            p = (it.get("parentReference") or {}).get("id")
            held[p] = held.get(p, 0) + 1
        mismatched = {f for f, n in reported_counts.items() if held.get(f, 0) != n}
        if fresh:
            state["odd"] = sorted(mismatched)  # folders whose counts never agree (e.g. hidden items)
            suspicious = False
        else:
            suspicious = bool(mismatched - set(state.get("odd", [])))

        folders = {k: tuple(v) for k, v in state["folders"].items()}
        folders[pics_id] = (pics.get("name", "Pictures"), root)
        # Anything whose folder is no longer reachable (e.g. inside a deleted folder whose
        # contents OneDrive didn't list one by one) is dropped.
        top = root if everywhere else pics_id
        reach = {top: True}

        def reachable(fid, depth=0):
            if fid in reach:
                return reach[fid]
            if fid not in folders or depth > 100:
                reach[fid] = False
                return False
            reach[fid] = reachable(folders[fid][1], depth + 1)
            return reach[fid]

        for fid in list(folders):
            reachable(fid)
        folders = {k: v for k, v in folders.items() if reach.get(k)}
        items = [it for it in state["items"].values()
                 if reach.get((it.get("parentReference") or {}).get("id"), False)]
        if not suspicious:
            _save(path, state)
        return (root, pics_id, folders, items), suspicious


def locations_refused(data_dir: str) -> bool:
    """True if OneDrive wouldn't give photo locations last time everything was read."""
    try:
        with open(_path(data_dir, False), encoding="utf-8") as f:
            return bool(json.load(f).get("no_location"))
    except (OSError, ValueError):
        return False


def forget(data_dir: str):
    """Throws the saved listings away, so the next one starts afresh."""
    for everywhere in (False, True):
        try:
            os.remove(_path(data_dir, everywhere))
        except OSError:
            pass
