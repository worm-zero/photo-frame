"""Diagnostic: for a few photos the tool has turned, shows side by side
  1. OneDrive's preview before (the one the review tool downloaded),
  2. OneDrive's preview now, freshly requested,
  3. the file itself, as a viewer that obeys the rotation tag would show it.
Writes data\\check\\index.html and opens it. Changes nothing.

Run it from this folder:  .\\.venv\\Scripts\\python.exe check_thumbs.py
"""

import base64
import html
import io
import json
import os
import random
import shutil
import webbrowser

from PIL import Image, ImageOps

import scanner
from onedrive import OneDrive, q
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
OUT = os.path.join(DATA, "check")
SAMPLE = 8


def main():
    config = {"client_id": "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"}
    cfg = os.path.join(DATA, "config.json")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8") as f:
            config.update(json.load(f))
    od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
    store = Store(os.path.join(DATA, "review.db"))
    turned = store.query("SELECT id, name, folder, apply_note FROM photos WHERE apply_note LIKE 'Turned%'")
    random.seed(1)
    picks = random.sample(turned, min(SAMPLE, len(turned)))
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT)

    rows = []
    for n, p in enumerate(picks, 1):
        print(f"\rChecking {n} of {len(picks)}…", end="", flush=True)
        item = od.get_json(f"/me/drive/items/{q(p['id'])}?$select=lastModifiedDateTime,webUrl")
        before = scanner.thumb_path(os.path.join(DATA, "thumbs"), p["id"])
        now = od.request("GET", f"/me/drive/items/{q(p['id'])}/thumbnails/0/large/content", allow_redirects=True)
        data = od.download(f"/me/drive/items/{q(p['id'])}/content")
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img.thumbnail((400, 400))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=80)

        def b64(b):
            return "data:image/jpeg;base64," + base64.b64encode(b).decode()

        before_src = b64(open(before, "rb").read()) if os.path.exists(before) else ""
        now_src = b64(now.content) if now.ok else ""
        rows.append(
            f"<tr><td>{html.escape(p['folder'] + '/' + p['name'])}<br><small>{html.escape(p['apply_note'] or '')}<br>modified "
            f"{html.escape(str(item.get('lastModifiedDateTime')))}</small><br><a href='{html.escape(item.get('webUrl') or '', quote=True)}'>open in OneDrive</a></td>"
            f"<td><img src='{before_src}'></td><td><img src='{now_src}'>"
            f"{'' if now.ok else '<br>preview unavailable (' + str(now.status_code) + ')'}</td>"
            f"<td><img src='{b64(buf.getvalue())}'></td></tr>"
        )
    print()
    page = ("<!doctype html><meta charset=utf-8><title>Rotation check</title>"
            "<style>body{font:14px system-ui;margin:20px}td{padding:8px;vertical-align:top;border-bottom:1px solid #ddd}"
            "img{max-width:260px;max-height:260px}</style>"
            "<table><tr><th>Photo</th><th>OneDrive preview before</th><th>OneDrive preview now</th>"
            "<th>The file as it should show</th></tr>" + "".join(rows) + "</table>")
    path = os.path.join(OUT, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    print("Report:", path)
    webbrowser.open("file:///" + path.replace("\\", "/"))


if __name__ == "__main__":
    main()
