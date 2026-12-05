"""One-off repair. Photos that had a corrupt rotation tag (a nonsense value such as 56624)
were turned on the assumption that OneDrive showed them upright. It didn't, so they ended
up the wrong way. This puts each one back to its plain, untagged orientation and marks it
for a fresh look: afterwards press "Check for new photos" in the review tool, review those
years again and press Apply.

Run it from this folder, with the review tool closed:  .\\.venv\\Scripts\\python.exe reset_corrupt.py
"""

import json
import os
import re

import scanner
from fixer import reset_photo
from onedrive import OneDrive, q
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
GOOD = {"1", "3", "6", "8"}


def main():
    config = {"client_id": "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    store = Store(os.path.join(DATA, "review.db"))

    todo = []
    for p in store.query("SELECT id, name, year, apply_note FROM photos WHERE apply_note LIKE 'Turned%'"):
        m = re.search(r"tag (\d+) →", p["apply_note"])
        if m and m.group(1) not in GOOD:
            todo.append((p, m.group(1)))
    years = sorted({p["year"] for p, _ in todo})
    print(f"{len(todo):,} photos had a corrupt rotation tag" + (f" (years: {', '.join(years)})" if years else ""))
    done = failed = 0
    for n, (p, old) in enumerate(todo, 1):
        print(f"\r  resetting {n:,} of {len(todo):,}", end="", flush=True)
        try:
            data = od.download(f"/me/drive/items/{q(p['id'])}/content")
            reset_photo(od, store, p["id"], data, old, scanner.thumb_path(os.path.join(DATA, "thumbs"), p["id"]))
            done += 1
        except Exception as e:  # noqa: BLE001
            print(f"\n  couldn't reset {p['name']}: {e}")
            failed += 1
    print(f"\nDone: {done:,} reset, {failed:,} failed." + (" Run this again to retry." if failed else ""))
    if done:
        print('Now start the review tool, press "Check for new photos", then review '
              + ", ".join(years) + " again and press Apply for each.")


if __name__ == "__main__":
    main()
