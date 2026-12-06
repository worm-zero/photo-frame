"""Diagnostic (read-only): shows, for one photo, every version OneDrive keeps and how its
details compare with the file as it is now. Changes nothing.

Run it from this folder:  .\\.venv\\Scripts\\python.exe diag_damage.py "2014/IMAG0022.jpg"
(any end part of the photo's path; if several photos match, each is shown)
"""

import json
import os
import sys
import warnings

warnings.simplefilter("ignore")

import fixer  # noqa: E402
from onedrive import OneDrive, q  # noqa: E402
from store import Store  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")


def summary(label, data):
    has_exif, slot = fixer._orientation_slot(data)
    try:
        det = fixer._details(data)
    except Exception as e:  # noqa: BLE001
        det = {"error": repr(e)}
    pic = fixer._picture_data(data)
    print(f"  {label}: {len(data):,} bytes read, exif={has_exif}, tag={slot[2] if slot else None}, "
          f"details={len(det)}, picture-data={len(pic):,} bytes")
    return det, pic


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "IMAG0022.jpg"
    config = {"client_id": "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    store = Store(os.path.join(DATA, "review.db"))
    rows = [r for r in store.query("SELECT id, name, folder, applied_rot, apply_note FROM photos")
            if f"{r['folder']}/{r['name']}".lower().endswith(name.lower().replace("\\", "/"))]
    if not rows:
        print("No photo with that name in the tool's list.")
        return
    for r in rows:
        print(f"\n{r['folder']}/{r['name']}\n  applied_rot={r['applied_rot']}  note={r['apply_note']}")
        item = od.get_json(f"/me/drive/items/{q(r['id'])}?$select=size,cTag,eTag,lastModifiedDateTime,fileSystemInfo,file")
        print(f"  now in OneDrive: size={item.get('size'):,}  modified={item.get('lastModifiedDateTime')}  "
              f"sha1={((item.get('file') or {}).get('hashes') or {}).get('sha1Hash')}")
        versions, url = [], f"/me/drive/items/{q(r['id'])}/versions"
        while url:
            page = od.get_json(url)
            versions += page.get("value") or []
            url = page.get("@odata.nextLink")
        print(f"  versions listed: {len(versions)} (in the order OneDrive gives them)")
        for i, v in enumerate(versions):
            print(f"    [{i}] id={v.get('id')}  modified={v.get('lastModifiedDateTime')}  size={v.get('size')}")
        cur = od.download(f"/me/drive/items/{q(r['id'])}/content")
        cur_det, cur_pic = summary("current file (full)", cur)
        head = fixer._head(od, f"/me/drive/items/{q(r['id'])}/content")
        summary("current file (start only, as the check reads it)", head)
        for i in ([len(versions) - 1] if len(versions) >= 2 else []):  # the oldest; [0] is the file as it is now
            v = versions[i]
            try:
                data = od.download(f"/me/drive/items/{q(r['id'])}/versions/{q(v['id'])}/content")
            except Exception as e:  # noqa: BLE001
                print(f"  version [{i}] couldn't be fetched: {e}")
                continue
            det, pic = summary(f"version [{i}] {v.get('id')} (full)", data)
            diff = {k: (det.get(k), cur_det.get(k)) for k in set(det) | set(cur_det) if det.get(k) != cur_det.get(k)}
            print(f"    same picture data as now: {pic == cur_pic}; details differing from now: {len(diff)}")
            for k, (a, b) in list(diff.items())[:8]:
                print(f"      {k}: version={str(a)[:60]!r}  now={str(b)[:60]!r}")
        src = fixer._sources(od, r["id"], os.path.join(DATA, "backups"))
        if src:
            print("  the check's verdict:", fixer._damage(fixer._original_bytes(od, r["id"], src[0], head_only=True), head) or "fine")
        else:
            print("  the check's verdict: no earlier copy to compare with")


if __name__ == "__main__":
    main()
