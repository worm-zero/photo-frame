"""Lists every photo in OneDrive's Pictures folder and downloads small previews of them."""

import os
from concurrent.futures import ThreadPoolExecutor, as_completed

from onedrive import OneDrive, q

FIELDS = "id,name,file,folder,image,photo,video,deleted,parentReference,size"
THUMB_SIZE = 400  # pixels; enough to judge which way up a photo is


def is_photo(item: dict) -> bool:
    if "deleted" in item or "folder" in item or "video" in item:
        return False
    f = item.get("file")
    if not f:
        return False
    mime = f.get("mimeType") or ""
    return mime.startswith("image/") or "image" in item or "photo" in item


def list_pictures(od: OneDrive, progress, data_dir=None, full=False) -> list:
    """Every photo under Pictures, with its folder path, date taken and rotation tag. Uses the
    saved listing (only changes are fetched) when data_dir is given."""
    import listing
    if data_dir:
        _, root_id, all_folders, items = listing.load(od, data_dir, False, progress, full)
        root_name = all_folders[root_id][0]
        folders = {k: (v[0], None if k == root_id else v[1]) for k, v in all_folders.items()}
        photos = [(it, (it.get("parentReference") or {}).get("id")) for it in items if is_photo(it)]
    else:
        root = od.get_json("/me/drive/special/photos?$select=id,name")
        root_id, root_name = root["id"], root.get("name") or "Pictures"
        folders = {root_id: (root_name, None)}
        photos = []
        url = f"/me/drive/items/{q(root_id)}/delta?$select={FIELDS}"
        seen = 0
        while url:
            page = od.get_json(url)
            for it in page.get("value", []):
                seen += 1
                parent = (it.get("parentReference") or {}).get("id")
                if "folder" in it and it["id"] != root_id:
                    folders[it["id"]] = (it.get("name", ""), parent)
                elif is_photo(it):
                    photos.append((it, parent))
            progress(f"Listing your Pictures folder… {seen:,} items so far")
            url = page.get("@odata.nextLink")

    cache = {}

    def path_of(folder_id):
        if folder_id in cache:
            return cache[folder_id]
        parts, fid, guard = [], folder_id, 0
        while fid in folders and guard < 64:
            name, parent = folders[fid]
            parts.append(name)
            if fid == root_id:
                break
            fid, guard = parent, guard + 1
        result = "/".join(reversed(parts)) or root_name
        cache[folder_id] = result
        return result

    out = []
    for it, parent in photos:
        photo = it.get("photo") or {}
        taken = (photo.get("takenDateTime") or "")[:10] or None
        out.append(
            {
                "id": it["id"],
                "name": it.get("name", ""),
                "folder": path_of(parent),
                "taken": taken,
                "year": taken[:4] if taken else "Undated",
                "size": it.get("size"),
                "ctag": it.get("cTag"),  # the content's version (for remembering dates read from files)
                "tag": photo.get("orientation"),
            }
        )
    return out


def thumb_path(thumb_dir: str, photo_id: str) -> str:
    safe = "".join(c if c.isalnum() else "_" for c in photo_id)
    return os.path.join(thumb_dir, safe + ".jpg")


def fetch_thumbnails(od: OneDrive, store, thumb_dir: str, progress, workers: int = 12):
    """Downloads a preview for every photo that doesn't have one yet. Previews are shown
    the way OneDrive currently displays the photo (i.e. with its rotation tag applied)."""
    todo = store.query("SELECT id FROM photos WHERE thumb = 0")
    total = len(todo)
    if not total:
        return

    def one(pid):
        url = f"/me/drive/items/{q(pid)}/thumbnails/0/c{THUMB_SIZE}x{THUMB_SIZE}/content"
        r = od.request("GET", url, allow_redirects=True)
        if r.status_code == 404:
            return pid, -1
        r.raise_for_status()
        with open(thumb_path(thumb_dir, pid), "wb") as f:
            f.write(r.content)
        return pid, 1

    done, batch = 0, []
    # The preview shows the photo as its current rotation tag makes it look; remember that
    # tag (base_tag), so Apply can tell if the photo is turned elsewhere before it's applied.
    sql = "UPDATE photos SET thumb = ?, base_tag = tag WHERE id = ?"
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, row["id"]) for row in todo]
        for fut in as_completed(futures):
            try:
                pid, state = fut.result()
                batch.append((state, pid))
            except Exception:  # noqa: BLE001 - one bad preview shouldn't stop the scan
                pass
            if len(batch) >= 100:
                store.executemany(sql, batch)
                batch = []
            done += 1
            if done % 25 == 0 or done == total:
                progress(f"Downloading previews… {done:,} of {total:,}")
    if batch:
        store.executemany(sql, batch)
