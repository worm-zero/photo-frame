"""Apply: corrects rotation tags in OneDrive and saves the frame's hidden list.

A photo's picture data is never touched or recompressed. Only its rotation tag
(EXIF "Orientation", and the matching XMP tag if there is one) is changed, in place,
byte for byte, so the date taken, camera details and location are kept exactly. If a
photo's details can't be edited that safely, it is skipped rather than risked. The file
is then uploaded back over itself, keeping its original file dates. OneDrive keeps the previous version too, and a copy
of every original is also kept in the tool's backups folder.
"""

import io
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import piexif
import requests
from PIL import Image, ImageOps

from onedrive import OneDrive, q

CONNECTION_ERRORS = (requests.ConnectionError, requests.Timeout)

# EXIF orientation values for plain rotations (degrees clockwise needed to display upright).
TAG_TO_DEG = {1: 0, 6: 90, 3: 180, 8: 270}
DEG_TO_TAG = {v: k for k, v in TAG_TO_DEG.items()}

HIDDEN_FOLDER = "Photo Frame"
HIDDEN_FILE = "hidden.txt"


class Unsupported(Exception):
    pass


class ConnectionLost(Exception):
    pass


def _orientation_slot(data: bytes):
    """Finds the EXIF Orientation value inside a JPEG without parsing anything else.
    Returns (has_exif, (offset, byte_order, value) or None)."""
    pos, n = 2, len(data)
    while pos + 4 <= n and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):
            break
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        seg_start, seg_end = pos + 4, min(pos + 2 + length, n)
        if marker == 0xE1 and data[seg_start:seg_start + 6] == b"Exif\x00\x00":
            tiff = seg_start + 6
            order = {b"II": "little", b"MM": "big"}.get(data[tiff:tiff + 2])
            if not order:
                return True, None
            u16 = lambda o: int.from_bytes(data[o:o + 2], order)  # noqa: E731
            u32 = lambda o: int.from_bytes(data[o:o + 4], order)  # noqa: E731
            ifd = tiff + u32(tiff + 4)
            if not (tiff < ifd and ifd + 2 <= seg_end):
                return True, None
            for k in range(u16(ifd)):
                entry = ifd + 2 + 12 * k
                if entry + 12 > seg_end:
                    break
                if u16(entry) == 0x0112:
                    if u16(entry + 2) == 3 and u32(entry + 4) == 1:  # one SHORT, stored inline
                        return True, (entry + 8, order, u16(entry + 8))
                    return True, None
            return True, None
        pos = seg_end
    return False, None


class CorruptTag(Exception):
    """The rotation tag holds a nonsense value. OneDrive still turns the preview by some
    amount, so a suggestion made from that preview can't be converted into a tag."""

    def __init__(self, value):
        super().__init__(f"corrupt rotation tag ({value})")
        self.value = value


RESET_NOTE = "Corrupt rotation tag ({}) reset to upright; press Check for new photos, then review again"
PREVIEW_SIZE = 400


def write_preview(data: bytes, path: str):
    """Makes the review tool's preview from the file itself (as a viewer obeying its tag
    would show it), so a reset photo doesn't depend on OneDrive refreshing its preview."""
    with Image.open(io.BytesIO(data)) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        ImageOps.fit(im, (PREVIEW_SIZE, PREVIEW_SIZE)).save(path, "JPEG", quality=85)


def reset_photo(od: OneDrive, store, photo_id: str, original: bytes, old_value, preview_path: str, info=None):
    """Clears a corrupt tag (writes "upright") and queues the photo for a fresh AI look."""
    updated, _, _ = retag_jpeg(original, 0, force_tag=1)
    od.replace_content(photo_id, updated)
    if info:
        keep_file_dates(od, photo_id, info)
    write_preview(updated, preview_path)
    store.reset_for_review(photo_id, RESET_NOTE.format(old_value))


def _xmp_segments(data: bytes):
    """(start, end) of each XMP block in a JPEG's header, so only text is ever edited."""
    pos, n = 2, len(data)
    while pos + 4 <= n and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):  # end of image / start of the picture data
            break
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        seg_start, seg_end = pos + 4, pos + 2 + length
        if marker == 0xE1 and data[seg_start:seg_start + 29] == b"http://ns.adobe.com/xap/1.0/\x00":
            yield seg_start, seg_end
        pos = seg_end


def _segments(data: bytes):
    """(marker, start, end) of each header segment of a JPEG, up to the picture data."""
    pos, n = 2, len(data)
    while pos + 4 <= n and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):
            break
        end = pos + 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
        yield marker, pos, end
        pos = end


def _put_exif(data: bytes, exif_bytes: bytes) -> bytes:
    """Replaces the photo's EXIF block with exif_bytes, or adds one if it has none (after a
    JFIF header if there is one). Every other part of the file is left exactly as it was."""
    if len(exif_bytes) + 2 > 0xFFFF:
        raise Unsupported("its photo details are too large to rewrite safely")
    segment = b"\xff\xe1" + (len(exif_bytes) + 2).to_bytes(2, "big") + exif_bytes
    insert_at = 2
    for marker, start, end in _segments(data):
        if marker == 0xE1 and data[start + 4:start + 10] == b"Exif\x00\x00":
            return data[:start] + segment + data[end:]
        if marker == 0xE0 and start == 2:
            insert_at = end
    return data[:insert_at] + segment + data[insert_at:]


def _details(data: bytes) -> dict:
    """Every EXIF value a photo has (main, camera and location sections), except rotation."""
    with Image.open(io.BytesIO(data)) as im:
        ex = im.getexif()
        # Leave out rotation, and the pointers between sections (their positions change).
        skip = {0x0112, 0x8769, 0x8825, 0xA005}
        out = {("0", k): v for k, v in ex.items() if k not in skip}
        for ifd in (0x8769, 0x8825):
            out.update({(hex(ifd), k): v for k, v in ex.get_ifd(ifd).items() if k not in skip})
    return out


def _same_details(before: bytes, after: bytes) -> bool:
    try:
        return _details(before) == _details(after)
    except Exception:  # noqa: BLE001
        return False


def retag_jpeg(data: bytes, extra_cw: int, force_tag=None):
    """Turns a JPEG by changing only its rotation tag. Returns (new bytes, old tag, new tag).
    With force_tag, writes that tag instead (used to clear corrupt tags)."""
    if not data.startswith(b"\xff\xd8"):
        raise Unsupported("not a JPEG")
    has_exif, slot = _orientation_slot(data)
    exif = None
    if slot:
        current = slot[2]
    elif not has_exif:
        current = 1  # no photo details at all: nothing to lose by adding a small block
    else:
        # The photo has details but no simple rotation entry. Only rewrite them when they
        # can be read and saved back completely; otherwise skip rather than lose anything.
        try:
            exif = piexif.load(data)
        except Exception:  # noqa: BLE001
            raise Unsupported("its photo details couldn't be read safely, so it was left as it is") from None
        if exif.get("Exif", {}).get(piexif.ExifIFD.MakerNote):
            raise Unsupported("its camera details can't be rewritten safely, so it was left as it is")
        current = exif["0th"].get(piexif.ImageIFD.Orientation, 1)
        if isinstance(current, (tuple, list)):
            current = current[0] if current else 1
    if current in (2, 4, 5, 7):
        raise Unsupported(f"mirrored orientation tag ({current})")
    original = current
    if force_tag is not None:
        new = force_tag
    elif current not in TAG_TO_DEG:
        raise CorruptTag(current)
    else:
        new = DEG_TO_TAG[(TAG_TO_DEG[current] + extra_cw) % 360]
    if slot:
        # Change just the two bytes holding the value; everything else stays byte for byte.
        result = bytearray(data)
        result[slot[0]:slot[0] + 2] = new.to_bytes(2, slot[1])
    else:
        if exif is None:
            exif = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
        exif["0th"][piexif.ImageIFD.Orientation] = new
        try:
            exif_bytes = piexif.dump(exif)
        except Exception:  # noqa: BLE001
            raise Unsupported("its photo details couldn't be saved back safely, so it was left as it is") from None
        result = bytearray(_put_exif(data, exif_bytes))
        # Only accept the rewrite if every detail the photo had is still there, unchanged.
        if not _same_details(data, bytes(result)):
            raise Unsupported("its photo details couldn't be kept exactly, so it was left as it is")

    # Keep any XMP rotation tag in step. Single digit for single digit, so lengths never change.
    for start, end in list(_xmp_segments(bytes(result))):
        block = bytes(result[start:end])
        fixed = re.sub(rb'(tiff:Orientation=")\d(")', lambda m: m.group(1) + str(new).encode() + m.group(2), block)
        fixed = re.sub(
            rb"(<tiff:Orientation>)\d(</tiff:Orientation>)",
            lambda m: m.group(1) + str(new).encode() + m.group(2),
            fixed,
        )
        if len(fixed) == len(block):
            result[start:end] = fixed
    return bytes(result), original, new


def keep_file_dates(od: OneDrive, item_id: str, info: dict):
    """Uploading sets a file's "modified" date to now; put the original dates back, as
    other tools (and you) use them to tell when a photo is from. One quick try only: the
    photo itself is already right, so this mustn't hold anything up."""
    dates = {k: info[k] for k in ("createdDateTime", "lastModifiedDateTime") if info.get(k)}
    if dates:
        try:
            od.s.patch(f"https://graph.microsoft.com/v1.0/me/drive/items/{q(item_id)}",
                       json={"fileSystemInfo": dates}, timeout=20,
                       headers={"Authorization": "Bearer " + od.token()})
        except Exception:  # noqa: BLE001
            pass


def backup_path(backup_dir: str, item_id: str, name: str):
    """(existing backup for this photo or None, path for a new one)."""
    safe = "".join(c if c.isalnum() else "_" for c in item_id)
    existing = sorted((f for f in os.listdir(backup_dir) if f.startswith(safe + "__")),
                      key=lambda f: os.path.getmtime(os.path.join(backup_dir, f)))
    return (os.path.join(backup_dir, existing[0]) if existing else None), os.path.join(backup_dir, f"{safe}__{name}")


def save_backup(backup_dir: str, item_id: str, name: str, data: bytes):
    """Keeps the very first original of each photo, whatever it's called later; never a
    turned copy. Written whole or not at all."""
    existing, path = backup_path(backup_dir, item_id, name)
    if existing:
        return
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


UPLOADING = "Uploading: tag "


def _fix_one(od: OneDrive, store, backup_dir: str, preview_path, p: dict) -> str:
    """Turns one photo. Returns "fixed", "skipped", "failed" or "reset"."""
    extra = (p["rot"] - p["applied_rot"]) % 360
    name = p["name"]
    if not name.lower().endswith((".jpg", ".jpeg")):
        store.mark_failed(p["id"], "Skipped: only JPEG photos can be turned this way")
        return "skipped"
    try:
        info = od.get_json(f"/me/drive/items/{q(p['id'])}?$select=fileSystemInfo").get("fileSystemInfo") or {}
        original = od.download(f"/me/drive/items/{q(p['id'])}/content")
        note = p.get("apply_note") or ""
        if note.startswith(UPLOADING):
            # The last attempt was cut off after it started uploading. If the upload did go
            # through, the photo already has the new tag: record that rather than turn it again.
            _, slot = _orientation_slot(original)
            if slot and str(slot[2]) == note[len(UPLOADING):].split()[0]:
                store.mark_applied(p["id"], p["rot"], f"Turned {extra}° (tag → {slot[2]})")
                return "fixed"
        save_backup(backup_dir, p["id"], name, original)
        try:
            updated, old_tag, new_tag = retag_jpeg(original, extra)
        except CorruptTag as e:
            # Put the photo back to its plain, untagged orientation and let the AI look again.
            reset_photo(od, store, p["id"], original, e.value, preview_path(p["id"]), info)
            return "reset"
        store.mark_failed(p["id"], f"{UPLOADING}{new_tag}")
        od.replace_content(p["id"], updated)
        store.mark_applied(p["id"], p["rot"], f"Turned {extra}° (tag {old_tag} → {new_tag})")
        keep_file_dates(od, p["id"], info)
        return "fixed"
    except CONNECTION_ERRORS as e:
        raise ConnectionLost(str(e)) from None
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        store.mark_failed(p["id"], "Failed: no longer in OneDrive (moved or deleted) - press Check for new photos"
                          if code == 404 else f"Failed: OneDrive said {code}")
        return "failed"
    except Unsupported as e:
        store.mark_failed(p["id"], f"Skipped: {e}")
        return "skipped"
    except Exception as e:  # noqa: BLE001 - keep going; it can be retried
        store.mark_failed(p["id"], f"Failed: {e}")
        return "failed"


HEAD = "bytes=0-262143"  # the start of a file, where a photo's details live


def _head(od: OneDrive, url: str) -> bytes:
    r = od.request("GET", url, headers={"Range": HEAD}, allow_redirects=True)
    r.raise_for_status()
    return r.content


def _picture_data(data: bytes) -> bytes:
    """The picture itself (everything from the start-of-scan marker), which this tool never changes."""
    pos, n = 2, len(data)
    while pos + 4 <= n and data[pos] == 0xFF:
        if data[pos + 1] == 0xDA:  # the real start of scan (not one inside a stored thumbnail)
            return data[pos:]
        pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    return data


def _original_source(od: OneDrive, item_id: str, backup_dir: str):
    """Where to get this photo as it was before the tool first changed it: the oldest version
    in OneDrive's version history, or else the first copy saved on this computer."""
    try:
        versions = od.get_json(f"/me/drive/items/{q(item_id)}/versions").get("value") or []
    except requests.HTTPError:
        versions = []
    if len(versions) >= 2:
        oldest = min(versions, key=lambda v: v.get("lastModifiedDateTime") or "")
        return {"version": oldest["id"], "date": oldest.get("lastModifiedDateTime")}
    backup, _ = backup_path(backup_dir, item_id, "x")
    return {"backup": backup} if backup else None


def _original_bytes(od: OneDrive, item_id: str, src: dict, head_only=False) -> bytes:
    if src.get("version"):
        url = f"/me/drive/items/{q(item_id)}/versions/{q(src['version'])}/content"
        return _head(od, url) if head_only else od.download(url)
    with open(src["backup"], "rb") as f:
        return f.read()


def _damage(before: bytes, after: bytes) -> str:
    """"wiped" if the date taken or location was lost, "stripped" if other details were lost
    or changed, "" if all is well. Rotation is ignored, as that was meant to change."""
    try:
        b = _details(before)
    except Exception:  # noqa: BLE001 - the original itself can't be read: nothing to compare
        return ""
    try:
        a = _details(after)
    except Exception:  # noqa: BLE001
        return "wiped"
    lost = {k for k in b if a.get(k) != b[k]}
    if not lost:
        return ""
    if ("0x8769", 0x9003) in lost or any(k[0] == "0x8825" for k in lost):
        return "wiped"
    return "stripped"


def find_damaged(od: OneDrive, store, backup_dir: str, progress) -> dict:
    """Compares each photo the tool has changed with its original, and lists those that
    lost details (an earlier version of the tool could do this)."""
    from duplicates import parallel  # here to avoid a circular import

    safe = lambda i: "".join(c if c.isalnum() else "_" for c in i)  # noqa: E731
    backed = {f.partition("__")[0] for f in os.listdir(backup_dir)} if os.path.isdir(backup_dir) else set()
    rows = [r for r in store.query("SELECT id, name, folder, applied_rot, apply_note FROM photos")
            if r["applied_rot"] or safe(r["id"]) in backed
            or (r["apply_note"] or "").startswith(("Turned", "Corrupt", "Repaired", UPLOADING))]

    def check(r):
        src = _original_source(od, r["id"], backup_dir)
        if not src:
            return None
        before = _original_bytes(od, r["id"], src, head_only=True)
        after = _head(od, f"/me/drive/items/{q(r['id'])}/content")
        kind = _damage(before, after)
        return {"id": r["id"], "path": f"{r['folder']}/{r['name']}", "kind": kind, "source": src} if kind else None

    found = {"wiped": [], "stripped": [], "unchecked": 0}
    for n, (r, res, err) in enumerate(parallel(rows, check), 1):
        if r is None:
            raise requests.ConnectionError("lost the connection while checking")
        if err is not None:
            found["unchecked"] += 1
        elif res:
            found[res["kind"]].append(res)
        progress(f"Comparing changed photos with their originals… {n:,} of {len(rows):,}", n, len(rows))
    found["checked"] = len(rows)
    return found


def repair(od: OneDrive, store, items: list, progress) -> dict:
    """Puts each photo's original back and turns it again with the safe in-place edit, so its
    details come back exactly. Only if the picture itself is still the same as the original
    (so anything edited since is left alone). A few at a time."""
    from duplicates import parallel  # here to avoid a circular import

    def fix(it):
        row = store.query("SELECT applied_rot FROM photos WHERE id = ?", (it["id"],))
        rot = row[0]["applied_rot"] if row else 0
        original = _original_bytes(od, it["id"], it["source"])
        current = od.download(f"/me/drive/items/{q(it['id'])}/content")
        if _picture_data(original) != _picture_data(current):
            return "changed"
        try:
            fixed, old_tag, new_tag = retag_jpeg(original, rot)
        except CorruptTag:
            # Its tag was reset to upright before it was turned, so turn from upright.
            fixed, old_tag, new_tag = retag_jpeg(original, 0, force_tag=DEG_TO_TAG[rot % 360])
        od.replace_content(it["id"], fixed)
        store.mark_applied(it["id"], rot, f"Repaired: details restored, turned {rot}° (tag {old_tag} → {new_tag})")
        if it["source"].get("date"):
            keep_file_dates(od, it["id"], {"lastModifiedDateTime": it["source"]["date"]})
        return "done"

    counts = {"done": 0, "failed": 0, "changed": 0, "cant_turn": 0}
    for n, (it, res, err) in enumerate(parallel(items, fix, workers=4), 1):
        if it is None:
            return {**counts, "stopped": True}
        if isinstance(err, Unsupported):
            counts["cant_turn"] += 1
        elif err is not None:
            counts["failed"] += 1
        else:
            counts[res] += 1
        progress(f"Repairing photo details… {n:,} of {len(items):,}", n, len(items))
    return {**counts, "stopped": False}


def apply_all(od: OneDrive, store, backup_dir: str, progress, preview_path, workers: int = 4, year=None) -> dict:
    """Writes the pending rotations (for one year, or all), a few at once, then the hidden
    list. Returns a summary."""
    pending = store.pending_rotations(year)
    total = len(pending)
    counts = {"fixed": 0, "skipped": 0, "failed": 0, "reset": 0}
    stopped = False
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fix_one, od, store, backup_dir, preview_path, p) for p in pending]
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                counts[fut.result()] += 1
            except ConnectionLost:
                # No connection to OneDrive for minutes: stop rather than crawl through the
                # rest. Photos already done are recorded; pressing Apply again carries on.
                stopped = True
                for f in futures:
                    f.cancel()
                break
            progress(f"Fixing rotations… {i:,} of {total:,} done", i, total)
    fixed, skipped, failed = counts["fixed"], counts["skipped"], counts["failed"]

    if stopped:
        return {"fixed": counts["fixed"], "skipped": counts["skipped"], "failed": counts["failed"],
                "reset": counts["reset"], "hidden": len(store.hidden_ids()), "stopped": True}
    hidden = store.hidden_ids()
    progress(f"Saving the frame's hidden list ({len(hidden):,} photos)…")
    od.write_text(HIDDEN_FOLDER, HIDDEN_FILE, "\n".join(hidden) + ("\n" if hidden else ""))
    return {"fixed": fixed, "skipped": skipped, "failed": failed, "reset": counts["reset"], "hidden": len(hidden)}
