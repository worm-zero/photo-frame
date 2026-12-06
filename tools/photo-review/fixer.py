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
        out = io.BytesIO()
        piexif.insert(exif_bytes, data, out)
        result = bytearray(out.getvalue())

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
    other tools (and you) use them to tell when a photo is from."""
    dates = {k: info[k] for k in ("createdDateTime", "lastModifiedDateTime") if info.get(k)}
    if dates:
        try:
            od.request("PATCH", f"/me/drive/items/{q(item_id)}", json={"fileSystemInfo": dates})
        except Exception:  # noqa: BLE001 - best effort; the photo itself is already right
            pass


def _fix_one(od: OneDrive, store, backup_dir: str, preview_path, p: dict) -> str:
    """Turns one photo. Returns "fixed", "skipped" or "failed"."""
    extra = (p["rot"] - p["applied_rot"]) % 360
    name = p["name"]
    if not name.lower().endswith((".jpg", ".jpeg")):
        store.mark_failed(p["id"], "Skipped: only JPEG photos can be turned this way")
        return "skipped"
    try:
        info = od.get_json(f"/me/drive/items/{q(p['id'])}?$select=fileSystemInfo").get("fileSystemInfo") or {}
        original = od.download(f"/me/drive/items/{q(p['id'])}/content")
        safe = "".join(c if c.isalnum() else "_" for c in p["id"])
        backup = os.path.join(backup_dir, f"{safe}__{name}")
        if not os.path.exists(backup):  # keep the very first original, never a turned copy
            with open(backup, "wb") as f:
                f.write(original)
        try:
            updated, old_tag, new_tag = retag_jpeg(original, extra)
        except CorruptTag as e:
            # Put the photo back to its plain, untagged orientation and let the AI look again.
            reset_photo(od, store, p["id"], original, e.value, preview_path(p["id"]), info)
            return "reset"
        od.replace_content(p["id"], updated)
        keep_file_dates(od, p["id"], info)
        store.mark_applied(p["id"], p["rot"], f"Turned {extra}° (tag {old_tag} → {new_tag})")
        return "fixed"
    except requests.RequestException as e:
        raise ConnectionLost(str(e)) from None
    except Unsupported as e:
        store.mark_failed(p["id"], f"Skipped: {e}")
        return "skipped"
    except Exception as e:  # noqa: BLE001 - keep going; it can be retried
        store.mark_failed(p["id"], f"Failed: {e}")
        return "failed"


def backup_damage(original: bytes) -> str:
    """How an earlier version of this tool (before the in-place edit) would have changed this
    original: "wiped" (all photo details lost), "stripped" (camera notes and the small
    preview lost), "moved" (camera notes moved, which can make them unreadable) or ""."""
    if not original.startswith(b"\xff\xd8"):
        return ""
    has_exif, _ = _orientation_slot(original)
    if not has_exif:
        return ""
    try:
        exif = piexif.load(original)
    except Exception:  # noqa: BLE001
        return "wiped"
    try:
        piexif.dump(exif)
    except Exception:  # noqa: BLE001
        exif.pop("thumbnail", None)
        exif["1st"] = {}
        exif["Exif"].pop(piexif.ExifIFD.MakerNote, None)
        try:
            piexif.dump(exif)
        except Exception:  # noqa: BLE001
            return ""  # the old version gave up on these, so they were never changed
        return "stripped"
    return "moved" if exif.get("Exif", {}).get(piexif.ExifIFD.MakerNote) else ""


def find_damaged(store, backup_dir: str) -> dict:
    """Turned photos whose original (in the backups folder) shows they were affected."""
    by_safe = {"".join(c if c.isalnum() else "_" for c in r["id"]): r
               for r in store.query("SELECT id, name, folder, year, apply_note FROM photos WHERE apply_note LIKE 'Turned%'")}
    found = {"wiped": [], "stripped": [], "moved": []}
    for name in os.listdir(backup_dir):
        safe, _, _ = name.partition("__")
        row = by_safe.get(safe)
        if not row:
            continue
        with open(os.path.join(backup_dir, name), "rb") as f:
            kind = backup_damage(f.read())
        if kind:
            found[kind].append({"id": row["id"], "backup": name, "path": f"{row['folder']}/{row['name']}"})
    return found


def repair(od: OneDrive, store, backup_dir: str, items: list, progress) -> dict:
    """Puts each photo's original back (from the backups folder) and turns it again with the
    safe in-place edit, so its details come back exactly. A few at a time."""
    from duplicates import parallel  # here to avoid a circular import

    def fix(it):
        row = store.query("SELECT * FROM photos WHERE id = ?", (it["id"],))
        with open(os.path.join(backup_dir, it["backup"]), "rb") as f:
            original = f.read()
        rot = row[0]["applied_rot"] if row else 0
        try:
            try:
                fixed, old_tag, new_tag = retag_jpeg(original, rot)
            except CorruptTag:
                # Its tag was reset to upright before it was turned, so turn from upright.
                fixed, old_tag, new_tag = retag_jpeg(original, 0, force_tag=DEG_TO_TAG[rot % 360])
            note, applied, left = f"Repaired: details restored, turned {rot}° (tag {old_tag} → {new_tag})", rot, False
        except Unsupported:
            fixed, note, applied, left = original, "Repaired: original put back (it can't be turned safely)", 0, True
        od.replace_content(it["id"], fixed)
        store.mark_applied(it["id"], applied, note)
        return left

    done = failed = left = n = 0
    for it, was_left, err in parallel(items, fix, workers=4):
        if it is None:
            return {"done": done, "failed": failed, "left_unturned": left, "stopped": True}
        n += 1
        if err is None:
            done, left = done + 1, left + bool(was_left)
        else:
            store.mark_failed(it["id"], f"Repair failed: {err}")
            failed += 1
        progress(f"Repairing photo details… {n:,} of {len(items):,}", n, len(items))
    return {"done": done, "failed": failed, "left_unturned": left, "stopped": False}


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
