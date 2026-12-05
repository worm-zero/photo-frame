"""Checks that Apply really worked: for every photo the tool says it turned, reads the
rotation tag back from the file in OneDrive and compares it with what was written.
Also lists anything still waiting to be turned. Changes nothing.

Run it from this folder:  .\\.venv\\Scripts\\python.exe verify.py
"""

import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

import piexif

from onedrive import OneDrive, q
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
DEFAULT_CLIENT_ID = "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"
NOTE = re.compile(r"tag (\d+) → (\d+)")


def read_tag(od: OneDrive, item_id: str):
    """The rotation tag of the file as it is in OneDrive now (reads only the file's start)."""
    r = od.request("GET", f"/me/drive/items/{q(item_id)}/content", headers={"Range": "bytes=0-262143"},
                   allow_redirects=True)
    if r.status_code == 404:
        return "gone"
    r.raise_for_status()
    exif = exif_block(r.content)
    if exif is None:
        return 1  # no EXIF at all: shows upright
    try:
        return piexif.load(exif)["0th"].get(piexif.ImageIFD.Orientation, 1)
    except Exception:  # noqa: BLE001
        return "unreadable"


def exif_block(data: bytes):
    """The EXIF segment from the start of a JPEG, or None if there isn't one."""
    if not data.startswith(b"\xff\xd8"):
        return None
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker in (0xD9, 0xDA):
            break
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        if marker == 0xE1 and data[pos + 4:pos + 10] == b"Exif\x00\x00":
            return data[pos + 4:pos + 2 + length]
        pos += 2 + length
    return None


def main():
    config = {"client_id": DEFAULT_CLIENT_ID}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    store = Store(os.path.join(DATA, "review.db"))

    turned = store.query("SELECT id, name, folder, year, apply_note FROM photos WHERE apply_note LIKE 'Turned%'")
    print(f"Checking {len(turned):,} turned photos in OneDrive…")
    ok, wrong = 0, []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(read_tag, od, p["id"]): p for p in turned}
        for n, fut in enumerate(as_completed(futs), 1):
            p = futs[fut]
            expected = int(NOTE.search(p["apply_note"]).group(2))
            try:
                actual = fut.result()
            except Exception as e:  # noqa: BLE001
                actual = f"error ({e})"
            if actual == expected:
                ok += 1
            else:
                wrong.append((p, expected, actual))
            print(f"\r  {n:,} of {len(turned):,}", end="", flush=True)
    print()

    pending = store.pending_rotations()
    by_year = Counter(p["year"] for p in pending)
    skipped = store.query("SELECT apply_note, COUNT(*) AS n FROM photos WHERE apply_note LIKE 'Skipped%' "
                          "OR apply_note LIKE 'Failed%' GROUP BY apply_note ORDER BY n DESC")
    not_jpeg = store.query(
        "SELECT COUNT(*) AS n FROM photos WHERE user_rot IS NOT NULL AND user_rot != applied_rot "
        "AND NOT (lower(name) LIKE '%.jpg' OR lower(name) LIKE '%.jpeg')")[0]["n"]

    print()
    print(f"Turned and confirmed in OneDrive: {ok:,}")
    print(f"Turned but OneDrive doesn't match: {len(wrong):,}")
    for p, exp, act in wrong[:30]:
        print(f"    {p['folder']}/{p['name']}  expected tag {exp}, found {act}")
    print(f"Still waiting to be turned: {len(pending):,}"
          + (" (" + ", ".join(f"{y}: {n}" for y, n in sorted(by_year.items())) + ")" if pending else ""))
    if skipped:
        print("Notes on photos skipped or failed last time:")
        for r in skipped:
            print(f"    {r['n']:,} × {r['apply_note']}")
    if not_jpeg:
        print(f"Photos you turned that can't be fixed this way (not JPEG): {not_jpeg:,}")
    if not wrong and not pending:
        print("\nAll good: every photo flagged for turning has been turned in OneDrive.")


if __name__ == "__main__":
    main()
