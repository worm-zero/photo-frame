"""Photo review: a quick visual pass over your OneDrive photos.

Run it with run.bat (Windows) or `python review.py`, then use the page it opens in
your browser. Everything runs on this computer.
"""

import json
import logging
import os
import threading
import time
import traceback
import webbrowser

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

import ai
import fixer
import scanner
from onedrive import NotSignedIn, OneDrive
from store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
THUMBS = os.path.join(DATA, "thumbs")
MODELS = os.path.join(DATA, "models")
BACKUPS = os.path.join(DATA, "backups")
for d in (DATA, THUMBS, MODELS, BACKUPS):
    os.makedirs(d, exist_ok=True)

# The Photo Frame app registration; it also works for this tool.
DEFAULT_CLIENT_ID = "e1b14af3-3bf7-4d63-a9e3-80ac0bdf6361"
CONFIG = os.path.join(DATA, "config.json")
config = {"client_id": DEFAULT_CLIENT_ID, "port": 8765}
if os.path.exists(CONFIG):
    with open(CONFIG, encoding="utf-8") as f:
        config.update(json.load(f))

od = OneDrive(config["client_id"], os.path.join(DATA, "token.json"))
store = Store(os.path.join(DATA, "review.db"))
app = Flask(__name__, static_folder=None)

# ---- Background jobs (one at a time) ----

job = {"name": None, "message": "", "error": None, "result": None}
job_lock = threading.Lock()


def run_job(name, fn):
    with job_lock:
        if job["name"]:
            return False
        job.update(name=name, message="Starting…", error=None, result=None)

    def progress(msg):
        job["message"] = msg

    def worker():
        try:
            job["result"] = fn(progress)
            job["message"] = "Done"
        except NotSignedIn:
            job["error"] = "Not signed in to OneDrive. Sign in and try again."
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            job["error"] = f"{type(e).__name__}: {e}"
        finally:
            job["name"] = None

    threading.Thread(target=worker, daemon=True).start()
    return True


def do_scan(progress):
    photos = scanner.list_pictures(od, progress)
    store.mark_all_unseen()
    for i, p in enumerate(photos, 1):
        store.upsert(p)
        if i % 500 == 0:
            progress(f"Saving the photo list… {i:,} of {len(photos):,}")
    gone = store.drop_unseen()
    scanner.fetch_thumbnails(od, store, THUMBS, progress)
    ai.run(store, lambda pid: scanner.thumb_path(THUMBS, pid), MODELS, progress,
           spot_not_interesting=bool(config.get("spot_not_interesting", False)))
    store.set_meta("last_scan", time.strftime("%d %b %Y %H:%M"))
    return {"photos": len(photos), "removed": gone}


def do_apply(progress, year=None):
    result = fixer.apply_all(od, store, BACKUPS, progress, lambda pid: scanner.thumb_path(THUMBS, pid), year=year)
    store.set_meta("last_apply", time.strftime("%d %b %Y %H:%M"))
    return result


# ---- Sign-in ----

signin = {"code": None, "url": None, "device_code": None, "expires": 0, "interval": 5, "next": 0, "error": None}


@app.post("/api/signin")
def api_signin_start():
    try:
        dc = od.start_device_code()
    except Exception as e:  # noqa: BLE001
        return jsonify(error=str(e)), 502
    signin.update(
        code=dc["user_code"],
        url=dc.get("verification_uri", "https://microsoft.com/link"),
        device_code=dc["device_code"],
        expires=time.time() + int(dc.get("expires_in", 900)),
        interval=int(dc.get("interval", 5)),
        next=0,
        error=None,
    )
    return jsonify(code=signin["code"], url=signin["url"])


@app.get("/api/signin")
def api_signin_poll():
    if od.signed_in:
        return jsonify(state="done")
    if not signin["device_code"]:
        return jsonify(state="idle")
    if time.time() > signin["expires"]:
        return jsonify(state="expired")
    if time.time() >= signin["next"]:
        result = od.poll(signin["device_code"])
        if result == "done":
            signin["device_code"] = None
            return jsonify(state="done")
        if result == "slow_down":
            signin["interval"] += 5
        elif result != "authorization_pending":
            signin["device_code"] = None
            return jsonify(state="error", error=result)
        signin["next"] = time.time() + signin["interval"]
    return jsonify(state="waiting", code=signin["code"], url=signin["url"])


@app.post("/api/signout")
def api_signout():
    od.sign_out()
    return jsonify(ok=True)


# ---- Status, scan, apply ----


@app.get("/api/status")
def api_status():
    pending = store.pending_rotations()
    year = request.args.get("year")
    return jsonify(
        year=year,
        to_rotate_year=len(store.pending_rotations(year)) if year else None,
        signed_in=od.signed_in,
        job=job["name"],
        message=job["message"],
        error=job["error"],
        result=job["result"],
        photos=store.query("SELECT COUNT(*) AS n FROM photos")[0]["n"],
        to_rotate=len(pending),
        to_hide=len(store.hidden_ids()),
        last_scan=store.get_meta("last_scan"),
        last_apply=store.get_meta("last_apply"),
        doc_model=store.get_meta("doc_model", "not run yet"),
    )


@app.post("/api/scan")
def api_scan():
    if not od.signed_in:
        return jsonify(error="Sign in first."), 400
    return jsonify(started=run_job("scan", do_scan))


@app.post("/api/apply")
def api_apply():
    if not od.signed_in:
        return jsonify(error="Sign in first."), 400
    year = (request.get_json(silent=True) or {}).get("year")
    return jsonify(started=run_job("apply", lambda progress: do_apply(progress, year)))


# ---- Gallery ----


@app.get("/api/years")
def api_years():
    return jsonify(store.years())


@app.get("/api/photos")
def api_photos():
    rows = store.photos_for_year(request.args.get("year", ""))
    for r in rows:
        # A version number for the preview, so a remade preview gets a new address and the
        # browser can't show an old copy.
        path = scanner.thumb_path(THUMBS, r["id"])
        r["tv"] = int(os.path.getmtime(path)) if os.path.exists(path) else 0
    return jsonify(rows)


@app.post("/api/decide")
def api_decide():
    body = request.get_json(force=True)
    store.decide(body["id"], rot=body.get("rot"), hide=body.get("hide"), reset=bool(body.get("reset")))
    return jsonify(ok=True)


@app.get("/thumb/<path:photo_id>")
def thumb(photo_id):
    path = scanner.thumb_path(THUMBS, photo_id)
    if not os.path.exists(path):
        abort(404)
    # Previews can be remade (e.g. after a corrupt tag is reset), so the browser must
    # check for a newer one each time rather than reuse what it has.
    resp = send_file(path, mimetype="image/jpeg", conditional=True)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/")
def index():
    return send_from_directory(os.path.join(HERE, "static"), "index.html")


if __name__ == "__main__":
    # Keep the window quiet: only problems are shown, not every page request.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    url = f"http://localhost:{config['port']}/"
    print(f"\nPhoto review is running at {url}\nKeep this window open while you use it; close it to stop.\n")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=config["port"], debug=False, threaded=True)
