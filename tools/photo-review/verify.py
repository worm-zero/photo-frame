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
import requests

import listing
from fixer import _head, _orientation_slot, find_damaged
from onedrive import OneDrive, q
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
DEFAULT_CLIENT_ID = "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"
NOTE = re.compile(r"tag (?:(\d+) )?→ (\d+)")


def read_tag(od: OneDrive, item_id: str):
    """The rotation tag of the file as it is in OneDrive now (reads only the file's start)."""
    try:
        data = _head(od, f"/me/drive/items/{q(item_id)}/content")
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return "gone"
        raise
    has_exif, slot = _orientation_slot(data)
    if slot:
        return slot[2]
    if not has_exif:
        return 1  # no EXIF at all: shows upright
    exif = exif_block(data)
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


def run_verify(od: OneDrive, store, progress=None, backup_dir=None) -> dict:
    """Reads back the rotation tag of every turned photo and summarises what's left.
    progress(message, done, total) is called as it goes."""
    report = progress or (lambda msg, done=None, total=None: print(f"\r  {msg}", end="", flush=True))
    turned = [r for r in store.query("SELECT id, name, folder, year, apply_note FROM photos "
                                     "WHERE apply_note LIKE 'Turned%' OR apply_note LIKE 'Repaired: details%'")
              if NOTE.search(r["apply_note"] or "")]
    # Photos already confirmed, whose file hasn't changed since (same cTag) and whose note is
    # the same, are counted as confirmed without reading them again.
    data_dir = os.path.dirname(backup_dir) if backup_dir else DATA
    memo_path = os.path.join(data_dir, "confirmed.json")
    try:
        with open(memo_path, encoding="utf-8") as f:
            memo = json.load(f)
    except (OSError, ValueError):
        memo = {}
    report("Fetching changes to Pictures…")
    ctags = {it["id"]: it.get("cTag") for it in listing.load(od, data_dir, False, report)[3]}
    key = lambda p: f"{ctags.get(p['id'])}|{p['apply_note']}"  # noqa: E731
    known = [p for p in turned if ctags.get(p["id"]) and memo.get(p["id"], {}).get("tag") == key(p)]
    to_read = [p for p in turned if p not in known]
    ok, wrong = len(known), []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(read_tag, od, p["id"]): p for p in to_read}
        for n, fut in enumerate(as_completed(futs), 1):
            p = futs[fut]
            expected = int(NOTE.search(p["apply_note"]).group(2))
            try:
                actual = fut.result()
            except Exception as e:  # noqa: BLE001
                actual = f"error ({e})"
            if actual == expected:
                ok += 1
                if ctags.get(p["id"]):
                    memo.setdefault(p["id"], {})["tag"] = key(p)
            else:
                wrong.append({"path": f"{p['folder']}/{p['name']}", "expected": expected, "found": str(actual)})
            report(f"Checking turned photos in OneDrive… {n:,} of {len(to_read):,} (plus {len(known):,} already confirmed)",
                   n, len(to_read))

    pending = store.pending_rotations()
    by_year = Counter(p["year"] for p in pending)
    skipped = store.query("SELECT apply_note, COUNT(*) AS n FROM photos WHERE apply_note LIKE 'Skipped%' "
                          "OR apply_note LIKE 'Failed%' OR apply_note LIKE 'Repaired: details put back%' "
                          "GROUP BY apply_note ORDER BY n DESC")
    not_jpeg = store.query(
        "SELECT COUNT(*) AS n FROM photos WHERE user_rot IS NOT NULL AND user_rot != applied_rot "
        "AND NOT (lower(name) LIKE '%.jpg' OR lower(name) LIKE '%.jpeg')")[0]["n"]
    damaged = {"wiped": [], "stripped": [], "unchecked": 0, "no_copy": 0, "gone": 0, "bare": 0, "checked": 0}
    if backup_dir is not None:
        fine_before = {i for i, m in memo.items() if m.get("details") and m["details"] == ctags.get(i)}
        damaged = find_damaged(od, store, backup_dir, report, skip=fine_before)
        for i in damaged.get("fine_ids", []):
            if ctags.get(i):
                memo.setdefault(i, {})["details"] = ctags[i]
    try:
        tmp = memo_path + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(memo, f)
        os.replace(tmp, memo_path)
    except OSError:
        pass
    return {"damaged": {"wiped": len(damaged["wiped"]), "stripped": len(damaged["stripped"]),
                        "unchecked": damaged["unchecked"], "no_copy": damaged["no_copy"],
                        "gone": damaged["gone"], "bare": damaged["bare"], "checked": damaged["checked"]},
            "damaged_items": damaged["wiped"] + damaged["stripped"],
            "damaged_examples": [d["path"] for d in (damaged["wiped"] + damaged["stripped"])[:10]],
            "checked": len(turned), "ok": ok, "wrong": wrong, "pending": len(pending),
            "pending_by_year": dict(sorted(by_year.items())), "notes": [[r["apply_note"], r["n"]] for r in skipped],
            "not_jpeg": not_jpeg,
            "all_good": not wrong and not pending and not (damaged["wiped"] or damaged["stripped"])
                        and not damaged["unchecked"]}


def main():
    config = {"client_id": DEFAULT_CLIENT_ID}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    store = Store(os.path.join(DATA, "review.db"))
    r = run_verify(od, store, backup_dir=os.path.join(DATA, "backups"))
    print("\n")
    print(f"Turned and confirmed in OneDrive: {r['ok']:,}")
    print(f"Turned but OneDrive doesn't match: {len(r['wrong']):,}")
    for w in r["wrong"][:30]:
        print(f"    {w['path']}  expected tag {w['expected']}, found {w['found']}")
    print(f"Still waiting to be turned: {r['pending']:,}"
          + (" (" + ", ".join(f"{y}: {n}" for y, n in r["pending_by_year"].items()) + ")" if r["pending"] else ""))
    if r["notes"]:
        print("Notes on photos skipped or failed last time:")
        for note, n in r["notes"]:
            print(f"    {n:,} × {note}")
    if r["not_jpeg"]:
        print(f"Photos you turned that can't be fixed this way (not JPEG): {r['not_jpeg']:,}")
    dmg = r["damaged"]
    if dmg["wiped"] or dmg["stripped"]:
        print(f"Photos whose details were damaged when turned: {dmg['wiped']:,} lost the date taken or location, "
              f"{dmg['stripped']:,} lost other details. Use 'Repair' on the Tidy up page.")
    if r["all_good"]:
        print("\nAll good: every photo flagged for turning has been turned in OneDrive.")


if __name__ == "__main__":
    main()
