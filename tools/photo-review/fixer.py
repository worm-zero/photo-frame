"""Apply: corrects rotation tags in OneDrive and saves the frame's hidden list.

A photo's picture data is never touched or recompressed. Only its rotation tag
(EXIF "Orientation", and the matching XMP tag if there is one) is changed, then the
file is uploaded back over itself. OneDrive keeps the previous version too, and a copy
of every original is also kept in the tool's backups folder.
"""

import io
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import piexif
from PIL import Image, ImageOps

from onedrive import OneDrive, q

# EXIF orientation values for plain rotations (degrees clockwise needed to display upright).
TAG_TO_DEG = {1: 0, 6: 90, 3: 180, 8: 270}
DEG_TO_TAG = {v: k for k, v in TAG_TO_DEG.items()}

HIDDEN_FOLDER = "Photo Frame"
HIDDEN_FILE = "hidden.txt"


class Unsupported(Exception):
    pass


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


def reset_photo(od: OneDrive, store, photo_id: str, original: bytes, old_value, preview_path: str):
    """Clears a corrupt tag (writes "upright") and queues the photo for a fresh AI look."""
    updated, _, _ = retag_jpeg(original, 0, force_tag=1)
    od.replace_content(photo_id, updated)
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
    try:
        exif = piexif.load(data)
    except Exception:  # noqa: BLE001 - no or unreadable EXIF: start a fresh block
        exif = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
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
    exif["0th"][piexif.ImageIFD.Orientation] = new
    try:
        exif_bytes = piexif.dump(exif)
    except Exception:  # noqa: BLE001 - some cameras write maker notes piexif can't re-save
        exif.pop("thumbnail", None)
        exif["1st"] = {}
        exif["Exif"].pop(piexif.ExifIFD.MakerNote, None)
        exif_bytes = piexif.dump(exif)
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


def _fix_one(od: OneDrive, store, backup_dir: str, preview_path, p: dict) -> str:
    """Turns one photo. Returns "fixed", "skipped" or "failed"."""
    extra = (p["rot"] - p["applied_rot"]) % 360
    name = p["name"]
    if not name.lower().endswith((".jpg", ".jpeg")):
        store.mark_failed(p["id"], "Skipped: only JPEG photos can be turned this way")
        return "skipped"
    try:
        original = od.download(f"/me/drive/items/{q(p['id'])}/content")
        safe = "".join(c if c.isalnum() else "_" for c in p["id"])
        with open(os.path.join(backup_dir, f"{safe}__{name}"), "wb") as f:
            f.write(original)
        try:
            updated, old_tag, new_tag = retag_jpeg(original, extra)
        except CorruptTag as e:
            # Put the photo back to its plain, untagged orientation and let the AI look again.
            reset_photo(od, store, p["id"], original, e.value, preview_path(p["id"]))
            return "reset"
        od.replace_content(p["id"], updated)
        store.mark_applied(p["id"], p["rot"], f"Turned {extra}° (tag {old_tag} → {new_tag})")
        return "fixed"
    except Unsupported as e:
        store.mark_failed(p["id"], f"Skipped: {e}")
        return "skipped"
    except Exception as e:  # noqa: BLE001 - keep going; it can be retried
        store.mark_failed(p["id"], f"Failed: {e}")
        return "failed"


def apply_all(od: OneDrive, store, backup_dir: str, progress, preview_path, workers: int = 4, year=None) -> dict:
    """Writes the pending rotations (for one year, or all), a few at once, then the hidden
    list. Returns a summary."""
    pending = store.pending_rotations(year)
    total = len(pending)
    counts = {"fixed": 0, "skipped": 0, "failed": 0, "reset": 0}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fix_one, od, store, backup_dir, preview_path, p) for p in pending]
        for i, fut in enumerate(as_completed(futures), 1):
            counts[fut.result()] += 1
            progress(f"Fixing rotations… {i:,} of {total:,} done")
    fixed, skipped, failed = counts["fixed"], counts["skipped"], counts["failed"]

    hidden = store.hidden_ids()
    progress(f"Saving the frame's hidden list ({len(hidden):,} photos)…")
    od.write_text(HIDDEN_FOLDER, HIDDEN_FILE, "\n".join(hidden) + ("\n" if hidden else ""))
    return {"fixed": fixed, "skipped": skipped, "failed": failed, "reset": counts["reset"], "hidden": len(hidden)}
