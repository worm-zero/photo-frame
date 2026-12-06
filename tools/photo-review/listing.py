"""A saved listing of Pictures (or the whole OneDrive), kept up to date with OneDrive's
"changes since" (delta) links, so every tool after the first only fetches what changed.

The first listing reads every item (a couple of minutes for ~15,000). Later ones ask
OneDrive only for changes since the last time, which usually takes seconds. If OneDrive
says the saved position is too old (it can), the listing simply starts afresh.
"""

import json
import os
import threading

import requests

from onedrive import OneDrive, q

FIELDS = "id,name,cTag,file,folder,image,photo,video,package,remoteItem,deleted,parentReference,size,fileSystemInfo"
VERSION = 3
_lock = threading.Lock()


def _path(data_dir: str, everywhere: bool) -> str:
    return os.path.join(data_dir, "listing-all.json" if everywhere else "listing-pictures.json")


def _save(path: str, state: dict):
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def load(od: OneDrive, data_dir: str, everywhere: bool = False, progress=None, full: bool = False):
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
                if state.get("version") != VERSION or state.get("root") != root or state.get("pics") != pics_id:
                    state = None
            except (OSError, ValueError):
                state = None
        fresh = state is None
        if fresh:
            state = {"version": VERSION, "root": root, "pics": pics_id, "delta": None, "folders": {}, "items": {}}
        start = "/me/drive/root" if everywhere else f"/me/drive/items/{q(pics_id)}"
        url = state["delta"] or f"{start}/delta?$select={FIELDS}"
        what = "your OneDrive" if everywhere else "Pictures"
        seen = 0
        while url:
            try:
                page = od.get_json(url)
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 410 and not fresh:
                    # OneDrive can't give changes from that far back: read everything again.
                    fresh, seen = True, 0
                    state.update(delta=None, folders={}, items={})
                    url = f"{start}/delta?$select={FIELDS}"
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
                else:
                    state["items"][iid] = it
                    state["folders"].pop(iid, None)
            report(f"{'Listing' if fresh else 'Fetching changes to'} {what}… {seen:,} items")
            url = page.get("@odata.nextLink")
            if not url:
                state["delta"] = page.get("@odata.deltaLink")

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
        _save(path, state)
        return root, pics_id, folders, items


def forget(data_dir: str):
    """Throws the saved listings away, so the next one starts afresh."""
    for everywhere in (False, True):
        try:
            os.remove(_path(data_dir, everywhere))
        except OSError:
            pass
