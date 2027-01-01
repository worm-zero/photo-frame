"""Photo review: a quick visual pass over your OneDrive photos.

Run it with run.bat (Windows) or `python review.py`, then use the page it opens in
your browser. Everything runs on this computer.
"""

import hashlib
import json
import logging
import os
import threading
import time
import traceback
import webbrowser
from urllib.parse import quote

import requests
from flask import Flask, abort, jsonify, request, send_file, send_from_directory

import ai
import duplicates
import fixer
import rehome
import scanner
import filedates
import framedates
import captions
import events
import organise
import sort_by_year
import verify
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
BIG = os.path.join(DATA, "big")  # large previews for the full-screen viewer, kept for a while
if store.get_meta("hidden_sent") is None:
    # Before this version the list was only sent by Apply, which has been used: assume what's
    # chosen now is what the frame has, so "not sent yet" only appears after a new change.
    store.set_meta("hidden_sent", fixer.hidden_fingerprint(store.hidden_ids()))
if not os.path.exists(os.path.join(DATA, captions.FILE)) and store.query("SELECT 1 FROM photos LIMIT 1"):
    captions.build(store, DATA)   # first start with event names: suggest them straight away
app = Flask(__name__, static_folder=None)


@app.before_request
def only_this_page():
    """Accept requests only from this tool's own page. Without this, a web page open in
    another tab could send commands to localhost (or reach it by a DNS trick)."""
    host = (request.host or "").split(":")[0]
    if host not in ("localhost", "127.0.0.1"):
        abort(403)
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin.rstrip("/") not in (f"http://localhost:{config['port']}", f"http://127.0.0.1:{config['port']}"):
            abort(403)
        # Browsers can only send JSON to another site after asking permission first, which
        # this server never gives, so requiring JSON blocks forged requests from other pages.
        if not (request.content_type or "").startswith("application/json"):
            abort(415)

# ---- Background jobs (one at a time) ----

job = {"name": None, "message": "", "error": None, "result": None, "done": None, "total": None}
job_lock = threading.Lock()


def keep_awake(on: bool):
    """Stops Windows sleeping (and turning the screen off) while a job runs, so a long job
    isn't paused or slowed to a crawl. Does nothing on other systems."""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:  # noqa: BLE001
        pass


def tool_version() -> str:
    """The tool's version: the time of its newest file. GitHub's download stamps every file with
    the time it was published, so this shows at a glance whether an update took."""
    newest = 0.0
    for folder in (HERE, os.path.join(HERE, "static")):
        try:
            for name in os.listdir(folder):
                if name.endswith((".py", ".html", ".bat")):
                    newest = max(newest, os.path.getmtime(os.path.join(folder, name)))
        except OSError:
            pass
    return time.strftime("%d %b %Y %H:%M", time.localtime(newest)) if newest else "unknown"


VERSION = tool_version()


def full_speed():
    """Asks Windows not to slow this program down when its window isn't in front (Windows 10
    and 11 'power throttling', which otherwise makes long jobs crawl in the background).
    Does nothing on other systems or older Windows."""
    try:
        import ctypes
        from ctypes import wintypes

        class ThrottlingState(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        PROCESS_POWER_THROTTLING = 4           # ProcessPowerThrottling
        EXECUTION_SPEED = 0x1                  # PROCESS_POWER_THROTTLING_EXECUTION_SPEED
        state = ThrottlingState(1, EXECUTION_SPEED, 0)  # we decide, and the answer is "don't throttle"
        k32 = ctypes.windll.kernel32
        k32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetProcessInformation.restype = wintypes.BOOL
        return bool(k32.SetProcessInformation(k32.GetCurrentProcess(), PROCESS_POWER_THROTTLING,
                                              ctypes.byref(state), ctypes.sizeof(state)))
    except Exception:  # noqa: BLE001
        return False


def run_job(name, fn):
    with job_lock:
        if job["name"]:
            return False
        job.update(name=name, message="Starting…", error=None, result=None, done=None, total=None)

    def progress(msg, done=None, total=None):
        job["message"] = msg
        job["done"], job["total"] = done, total

    def worker():
        keep_awake(True)
        try:
            result = fn(progress)
            if isinstance(result, dict):
                result["at"] = time.time()
            job["result"] = result
            job["message"] = "Done"
        except NotSignedIn:
            job["error"] = "Not signed in to OneDrive. Sign in and try again."
        except duplicates.Refusal as e:  # a plain-English refusal from one of the tools
            job["error"] = str(e)
        except duplicates.CONNECTION_ERRORS:
            job["error"] = ("Couldn't reach OneDrive for several minutes, so this stopped. Each item was either "
                            "done completely or not at all. Check your internet connection and run it again.")
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            job["error"] = f"Something went wrong ({type(e).__name__}: {e}). Nothing more was changed."
        finally:
            keep_awake(False)
            job["name"] = None

    threading.Thread(target=worker, daemon=True).start()
    return True


def do_scan(progress):
    photos = scanner.list_pictures(od, progress, DATA)
    onedrive_undated = {p["id"] for p in photos if not p["taken"]}
    dates = filedates.fill(od, photos, DATA, progress)  # dates OneDrive missed, read from the files
    store.mark_all_unseen()
    progress(f"Saving the photo list ({len(photos):,} photos)…")
    store.upsert_many(photos)
    # If a lot of photos seem to have gone, make sure before forgetting them (and your
    # choices about them): read everything afresh rather than trusting the saved listing.
    missing = store.query("SELECT COUNT(*) AS n FROM photos WHERE seen = 0")[0]["n"]
    total = store.query("SELECT COUNT(*) AS n FROM photos")[0]["n"]
    if missing > max(20, total // 50):
        photos = scanner.list_pictures(od, progress, DATA, full=True)
        onedrive_undated = {p["id"] for p in photos if not p["taken"]}
        filedates.fill(od, photos, DATA, progress)
        store.mark_all_unseen()
        store.upsert_many(photos)
    gone = store.drop_unseen()
    # Dates for the frame, for photos OneDrive hasn't dated (sent with "Send choices to the frame").
    frame = framedates.build(photos, onedrive_undated, DATA)
    store.set_meta("dates_fp", frame["fingerprint"])
    caps = captions.build(store, DATA)   # event names from folder names (Tidy up, step 7)
    scanner.fetch_thumbnails(od, store, THUMBS, progress)
    ai.run(store, lambda pid: scanner.thumb_path(THUMBS, pid), MODELS, progress,
           spot_not_interesting=bool(config.get("spot_not_interesting", False)))
    store.set_meta("last_scan", time.strftime("%d %b %Y %H:%M"))
    return {"photos": len(photos), "removed": gone, "dated_from_files": dates["dated"],
            "dates_unread": dates["unread"], "undated_by_onedrive": len(onedrive_undated),
            "frame_dates": {k: v for k, v in frame.items() if k != "fingerprint"},
            "frame_captions": caps["photos"]}


def do_apply(progress, year=None):
    _changed()
    result = fixer.apply_all(od, store, BACKUPS, progress, lambda pid: scanner.thumb_path(THUMBS, pid), year=year)
    if not result.get("stopped"):
        result["dates_sent"] = framedates.send(od, store, DATA, progress)
        result["captions_sent"] = captions.send(od, store, DATA, progress)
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


def _light(result):
    """The last result for the status poll. The events list (with every photo) is large, so the
    page fetches it once from /api/tool/events/result instead of with every poll."""
    if isinstance(result, dict) and result.get("tool") == "events" and result.get("stage") == "checked":
        return {k: v for k, v in result.items() if k != "summary"} | {"fetch": "/api/tool/events/result"}
    return result


@app.get("/api/tool/events/result")
def api_tool_events_result():
    r = job["result"]
    return jsonify(r if isinstance(r, dict) and r.get("tool") == "events" and r.get("stage") == "checked" else {})


@app.get("/api/status")
def api_status():
    pending = store.pending_rotations()
    hidden = store.hidden_ids()
    year = request.args.get("year")
    return jsonify(
        year=year,
        to_rotate_year=len(store.pending_rotations(year)) if year else None,
        signed_in=od.signed_in,
        job=job["name"],
        message=job["message"],
        error=job["error"],
        result=_light(job["result"]),
        done=job["done"],
        total=job["total"],
        photos=store.query("SELECT COUNT(*) AS n FROM photos")[0]["n"],
        to_rotate=len(pending),
        to_hide=len(hidden),
        frame_unsent=(fixer.hidden_fingerprint(hidden) != store.get_meta("hidden_sent")
                      or (store.get_meta("dates_fp") or None) not in (None, store.get_meta("dates_sent"))
                      or (store.get_meta("captions_fp") or None) not in (None, store.get_meta("captions_sent"))),
        last_scan=store.get_meta("last_scan"),
        last_apply=store.get_meta("last_apply"),
        doc_model=store.get_meta("doc_model", "not run yet"),
        version=VERSION,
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


@app.post("/api/send_frame")
def api_send_frame():
    """Sends only your frame choices (the hidden list), without turning anything."""
    if not od.signed_in:
        return jsonify(error="Sign in first."), 400
    def work(progress):
        sent = fixer.save_hidden(od, store, progress)
        return {"sent": sent, "dates_sent": framedates.send(od, store, DATA, progress),
                "captions_sent": captions.send(od, store, DATA, progress)}

    return jsonify(started=run_job("Sending choices to the frame", work))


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


@app.post("/api/hide_many")
def api_hide_many():
    """Hides (or shows) many photos on the frame at once, e.g. a whole folder."""
    body = request.get_json(silent=True)
    ids = body.get("ids") if isinstance(body, dict) else None
    # hide: true (off the frame), false (on the frame), or null (back to the AI's suggestion).
    if (not isinstance(ids, list) or not isinstance(body, dict) or "hide" not in body
            or body["hide"] not in (True, False, None) or not all(isinstance(i, str) for i in ids) or len(ids) > 50000):
        return jsonify(error="That request wasn't understood. Reload the page and try again."), 400
    value = None if body["hide"] is None else (1 if body["hide"] else 0)
    store.executemany("UPDATE photos SET user_hide = ? WHERE id = ?", [(value, i) for i in ids])
    return jsonify(ok=True, count=len(ids))


@app.get("/big/<path:photo_id>")
def big(photo_id):
    """A large version of a photo, straight from OneDrive, for the full-screen viewer."""
    row = store.query("SELECT applied_rot, apply_note FROM photos WHERE id = ?", (photo_id,))
    if not row:
        abort(404)
    # Kept on disk, named by the photo and its turn, so a photo turned since is fetched afresh.
    key = hashlib.sha1(f"{photo_id}|{row[0]['applied_rot']}|{row[0]['apply_note']}".encode()).hexdigest()
    path = os.path.join(BIG, key + ".jpg")
    if not os.path.exists(path):
        if not od.signed_in:
            abort(401)
        try:
            r = od.request("GET", f"/me/drive/items/{quote(photo_id, safe='')}/thumbnails/0/c1280x1280/content",
                           allow_redirects=True)
        except Exception:  # noqa: BLE001 - shown as "couldn't load" in the viewer
            abort(502)
        if r.status_code != 200 or not r.content:
            abort(404)
        os.makedirs(BIG, exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(r.content)
        os.replace(tmp, path)
        _trim_big()
    resp = send_file(path, mimetype="image/jpeg", conditional=True)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


def _trim_big(keep: int = 1500):
    """Keeps the newest large previews (about 300 MB at most), deleting the oldest."""
    try:
        files = sorted((os.path.join(BIG, f) for f in os.listdir(BIG) if f.endswith(".jpg")), key=os.path.getmtime)
        for f in files[:-keep]:
            os.remove(f)
    except OSError:
        pass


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


# ---- Tidy-up tools ----
# Each tool works in two steps: a check that plans what would change (and writes a report),
# then, if you go ahead, the change itself, carried out from that same plan.

tools_state = {}
PLAN_LIFETIME = 30 * 60  # a plan older than this must be checked again before acting on it
REPORTS = {"duplicates": duplicates.REPORT, "rehome": rehome.REPORT, "sort": sort_by_year.REPORT,
           "organise": organise.REPORT}


def _clean_list(values):
    return [v.strip() for v in (values or []) if v and v.strip()]


STALE = ("Please run the check again first: the last one has expired, "
         "has already been used, or something has been changed since.")


def _fresh_plan(tool):
    state = tools_state.get(tool)
    # Organising takes a while to decide (and is re-checked in full before moving anyway).
    lifetime = 4 * 3600 if tool in ("organise", "events") else PLAN_LIFETIME
    if not state or time.time() - state["at"] > lifetime:
        return None
    return state


def _changed():
    """After anything changes OneDrive, every other plan is out of date."""
    tools_state.clear()


def _children(item_path):
    out, url = [], f"{item_path}/children?$select=id,name,folder&$top=999"
    while url:
        page = od.get_json(url)
        out += [c for c in page.get("value", []) if "folder" in c]
        url = page.get("@odata.nextLink")
    return out


@app.get("/api/folders")
def api_folders():
    """Folder names for the pickers: Pictures and two levels below it, plus the folders
    that hold year folders (2014, 2015 …)."""
    if not od.signed_in:
        return jsonify(folders=[], year_bases=[])
    pics = od.get_json("/me/drive/special/photos?$select=id,name")
    top = pics.get("name", "Pictures")
    folders, bases = [], []
    for c in _children(f"/me/drive/items/{pics['id']}"):
        path = f"{top}/{c['name']}"
        folders.append(path)
        kids = _children(f"/me/drive/items/{c['id']}") if c["folder"].get("childCount") else []
        folders += [f"{path}/{k['name']}" for k in kids]
        if any(k["name"].isdigit() and len(k["name"]) == 4 for k in kids):
            bases.append(path)
    folders = [f for f in folders if not (f.split("/")[-1].isdigit() and len(f.split("/")[-1]) == 4)]
    return jsonify(folders=sorted(folders, key=str.lower), year_bases=bases)


def _summary_duplicates(result):
    return {
        "files": result["files"], "scope": result["scope"],
        "safe": [{"id": s["id"], "path": s["path"], "files": s["files"], "bytes": s["bytes"],
                  "kept": [p for p, _ in s["copies"][:2]]} for s in result["safe"]],
        "clean": len(result["clean"]), "clean_bytes": sum(c["size"] for c in result["clean"]),
        "extras": result.get("same_folder_extras", 0), "albums": result.get("albums_kept", []),
        "cleaned": result["cleaned"], "held": [h["path"] for h in result["held"]],
        "partial": [{"path": p["path"], "unique": len(p["unique"]), "files": p["files"]} for p in result["partial"][:10]],
    }


@app.post("/api/tool/duplicates")
def api_tool_duplicates():
    body = request.get_json(silent=True) or {}
    keep, clean, everywhere = _clean_list(body.get("keep")), _clean_list(body.get("clean")), bool(body.get("everywhere"))

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(od, everywhere, progress)
        progress("Comparing files…")
        result = duplicates.analyse(root_id, pics_id, folders, items, keep, clean, everywhere)
        duplicates.write_report(result, keep)
        tools_state["duplicates"] = {"at": time.time(), "result": result,
                                     "options": {"keep": keep, "clean": clean, "everywhere": everywhere}}
        return {"tool": "duplicates", "stage": "checked", "summary": _summary_duplicates(result)}

    return jsonify(started=run_job("Finding duplicates", work))


@app.post("/api/tool/duplicates/delete")
def api_tool_duplicates_delete():
    state = _fresh_plan("duplicates")
    if not state:
        return jsonify(error=STALE), 400
    body = request.get_json(silent=True) or {}
    chosen = set(body.get("folders") or [])
    folders = [s for s in state["result"]["safe"] if s["id"] in chosen]
    clean = state["result"]["clean"] if body.get("files", True) else []

    def work(progress):
        # Check again just before deleting, in case anything changed in OneDrive since the
        # check (a kept copy moved or deleted elsewhere): only delete what is still safe.
        o = state["options"]
        # Deleting is the one step that reads everything afresh rather than just the changes.
        root_id, pics_id, all_folders, items = duplicates.list_drive(od, o["everywhere"],
                                                                     lambda m, *a: progress("Re-checking everything before deleting… " + m.split("… ")[-1]),
                                                                     full=True)
        fresh = duplicates.analyse(root_id, pics_id, all_folders, items, o["keep"], o["clean"], o["everywhere"])
        still_safe = {s["id"] for s in fresh["safe"]}
        go_folders = [f for f in folders if f["id"] in still_safe]
        go_files = [c for c in fresh["clean"] if c["id"] in {x["id"] for x in clean}] if clean else []
        skipped = (len(folders) - len(go_folders)) + (len(clean) - len(go_files))
        r = duplicates.delete_files(od, go_files, progress, go_folders)
        r["skipped"] = skipped
        # A photo you'd hidden from the frame stays hidden: pass that on to the copy kept.
        moved_hides = 0
        gone = set(r.pop("deleted_ids", []))
        for c in [c for c in go_files if c["id"] in gone]:
            row = store.query("SELECT user_hide FROM photos WHERE id = ?", (c["id"],))
            if row and row[0]["user_hide"] == 1 and c.get("kept_id"):
                store.decide(c["kept_id"], hide=True)
                moved_hides += 1
        r["hides_moved"] = moved_hides
        _changed()
        return {"tool": "duplicates", "stage": "deleted", "summary": r}

    return jsonify(started=run_job("Deleting duplicates", work))


@app.post("/api/tool/rehome")
def api_tool_rehome():
    body = request.get_json(silent=True) or {}
    folder, clean = (body.get("folder") or "").strip(), _clean_list(body.get("clean"))
    base = (body.get("base") or "").strip() or None
    if not folder:
        return jsonify(error="Choose the folder to empty first."), 400

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, progress)
        progress("Working out where each photo should go…")
        p = rehome.plan(root_id, pics_id, folders, items, folder, clean, base)
        if p is None:
            raise duplicates.Refusal(f'No folder in Pictures matches "{folder}". Check the spelling, or pick one from the list.')
        rehome.write_report(p)
        tools_state["rehome"] = {"at": time.time(), "plan": p, "options": (folder, clean, base)}
        return {"tool": "rehome", "stage": "checked", "summary": {
            "moves": len(p["moves"]), "total": p["total"], "sources": p["sources"],
            "bytes": sum(m["size"] for m in p["moves"]), "destinations": len({m["to"] for m in p["moves"]})}}

    return jsonify(started=run_job("Planning moves", work))


@app.post("/api/tool/rehome/move")
def api_tool_rehome_move():
    state = _fresh_plan("rehome")
    if not state:
        return jsonify(error=STALE), 400

    def work(progress):
        # Plan again just before moving, and only carry out moves that are still the same.
        folder, clean, base = state["options"]
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, lambda m, *a: progress("Re-checking before moving… " + m.split("… ")[-1]))
        fresh = rehome.plan(root_id, pics_id, folders, items, folder, clean, base) or {"moves": []}
        approved = {(m["id"], m["to"].lower()) for m in state["plan"]["moves"]}
        go = [m for m in fresh["moves"] if (m["id"], m["to"].lower()) in approved]
        r = rehome.move_files(od, root_id, folders, go, progress)
        r["skipped"] = len(approved) - len(go)
        _changed()
        return {"tool": "rehome", "stage": "moved", "summary": r}

    return jsonify(started=run_job("Moving photos", work))


@app.post("/api/tool/sort")
def api_tool_sort():
    body = request.get_json(silent=True) or {}
    sources = _clean_list(body.get("sources")) or sort_by_year.DEFAULT_SOURCES
    base, subfolder = (body.get("base") or "").strip() or None, (body.get("subfolder") or "").strip()

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, progress)
        progress("Working out the year of each photo…")
        p = sort_by_year.plan(root_id, pics_id, folders, items, sources, base, subfolder)
        if p is None:
            raise duplicates.Refusal("Couldn't find the folders to sort: " + ", ".join(sources))
        sort_by_year.write_report(p)
        tools_state["sort"] = {"at": time.time(), "plan": p, "options": (sources, base, subfolder)}
        years = {}
        for m in p["moves"]:
            years[m["year"]] = years.get(m["year"], 0) + 1
        hows = {}
        for m in p["moves"]:
            hows[m["why"]] = hows.get(m["why"], 0) + 1
        return {"tool": "sort", "stage": "checked", "summary": {
            "moves": len(p["moves"]), "sources": p["sources"], "base": p["base"],
            "bytes": sum(m["size"] for m in p["moves"]), "years": dict(sorted(years.items())), "how": hows,
            "skipped": p.get("skipped", {})}}

    return jsonify(started=run_job("Planning the sort", work))


@app.post("/api/tool/sort/move")
def api_tool_sort_move():
    state = _fresh_plan("sort")
    if not state:
        return jsonify(error=STALE), 400

    def work(progress):
        sources, base, subfolder = state["options"]
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, lambda m, *a: progress("Re-checking before moving… " + m.split("… ")[-1]))
        fresh = sort_by_year.plan(root_id, pics_id, folders, items, sources, base, subfolder) or {"moves": []}
        approved = {(m["id"], m["to"].lower()) for m in state["plan"]["moves"]}
        go = [m for m in fresh["moves"] if (m["id"], m["to"].lower()) in approved]
        r = rehome.move_files(od, root_id, folders, go, progress)
        r["skipped"] = len(approved) - len(go)
        _changed()
        return {"tool": "sort", "stage": "moved", "summary": r}

    return jsonify(started=run_job("Sorting photos", work))


@app.post("/api/tool/organise")
def api_tool_organise():
    body = request.get_json(silent=True) or {}
    library = (body.get("library") or "").strip() or organise.DEFAULT_LIBRARY
    phone = (body.get("phone") or "").strip()

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, progress)
        progress("Working out the year of each folder and photo…")
        p = organise.plan(root_id, pics_id, folders, items, library, phone, data_dir=DATA)
        try:
            organise.write_report(p)
        except OSError:
            raise duplicates.Refusal("Couldn't write the plan: close organise-plan.csv (e.g. in Excel) and plan again.")
        tools_state["organise"] = {"at": time.time(), "plan": p, "options": (library, phone)}
        return {"tool": "organise", "stage": "checked", "summary": organise.summary(p)}

    return jsonify(started=run_job("Planning the organising", work))


@app.post("/api/tool/organise/move")
def api_tool_organise_move():
    state = _fresh_plan("organise")
    if not state:
        return jsonify(error=STALE), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("folders"), list):
        return jsonify(error="Nothing was moved: the request wasn't understood. Reload the page and plan again."), 400
    # The named folders you ticked, each with its year (only folders from this plan).
    names = {e["id"]: e["name"] for e in state["plan"]["named"]}
    choices, bad, unknown = {}, [], 0
    for c in body["folders"]:
        fid = c.get("id") if isinstance(c, dict) else None
        if not isinstance(fid, str) or fid not in names:
            unknown += 1
        elif not organise.valid_year(str(c.get("year", "")).strip()):
            bad.append(f"{names[fid]} (\"{c.get('year', '')}\")")
        else:
            choices[fid] = str(c["year"]).strip()
    if unknown:
        return jsonify(error="Nothing was moved: some ticked folders aren't in the current plan. Plan again first."), 400
    if bad:
        return jsonify(error="Nothing was moved. These need a year between 1900 and this year: " + "; ".join(bad[:10])), 400

    def work(progress):
        library, phone = state["options"]
        root_id, pics_id, folders, items = duplicates.list_drive(
            od, False, lambda m, *a: progress("Re-checking before moving… " + m.split("… ")[-1]))
        fresh = organise.plan(root_id, pics_id, folders, items, library, phone, choices, data_dir=DATA)
        old = state["plan"]
        # Only what you approved, and only if it would still go to the same place.
        ok_files = {(m["id"], m["to"].lower()) for m in old["moves"]}
        go = dict(fresh)
        go["moves"] = [m for m in fresh["moves"] if (m["id"], m["to"].lower()) in ok_files]
        go["emptied"] = [f for f in fresh["emptied"] if f in set(old["emptied"])]
        organise.mark_started(DATA, fresh["library_id"])  # so it can be planned again to retry or tick more
        try:
            organise.write_report(go, at_move=True)
        except OSError:
            pass  # e.g. the plan open in Excel: the move log still records everything
        r = organise.carry_out(od, root_id, folders, go, progress)
        r["skipped"] = (len(choices) - len(go["folders"])) + (len(ok_files) - len(go["moves"]))
        _changed()
        return {"tool": "organise", "stage": "moved", "summary": r}

    return jsonify(started=run_job("Organising by year", work))


@app.get("/api/captions")
def api_captions():
    """Every folder with photos, with its suggested and chosen event name for the frame."""
    return jsonify(folders=captions.folders(store, DATA))


@app.post("/api/captions")
def api_captions_save():
    """Saves changed event names: {"edits": {folder: caption, or null to go back to the suggestion}}."""
    body = request.get_json(silent=True) or {}
    changes = body.get("edits")
    if not isinstance(changes, dict) or not all(isinstance(k, str) and (v is None or isinstance(v, str))
                                                for k, v in changes.items()):
        return jsonify(error="Nothing to save."), 400
    if job["name"]:
        return jsonify(error="Wait for the current job to finish, then save again."), 409
    captions.update_edits(DATA, changes)
    built = captions.build(store, DATA)
    return jsonify(ok=True, photos=built["photos"], folders=captions.folders(store, DATA))


@app.post("/api/tool/events")
def api_tool_events():
    """Suggests events (trips, busy days) among photos in folders without an event name."""
    body = request.get_json(silent=True) or {}
    want_places = bool(body.get("places"))

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, progress)
        progress("Looking for trips and busy days…")
        libraries, counts, targets = events.candidates(root_id, folders, items, DATA)
        found = events.find(libraries)
        places = events.add_places(found, DATA, progress) if want_places else None
        tools_state["events"] = {"at": time.time(), "events": {e["key"]: e for e in found},
                                 "targets": {lib: set(t) for lib, t in targets.items()}}
        public = [{k: v for k, v in e.items() if k not in ("ids", "folders")} for e in found]
        import listing
        return {"tool": "events", "stage": "checked",
                "summary": {"events": public, "counts": dict(counts), "places": places,
                            "locations_refused": listing.locations_refused(DATA),
                            "libraries": sorted(libraries), "targets": dict(targets)}}

    return jsonify(started=run_job("Finding events", work))


@app.post("/api/tool/events/move")
def api_tool_events_move():
    """Files the events you named and ticked: {"events": [{"keys": [...], "name": "...",
    "target": "2019/Cornwall - August 2019" (an existing folder, instead of a name),
    "exclude": [photo ids you unticked]}]} (several keys = suggestions you joined)."""
    state = _fresh_plan("events")
    if not state:
        return jsonify(error=STALE), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("events"), list) or not body["events"]:
        return jsonify(error="Nothing was moved: nothing was ticked, or the request wasn't understood."), 400
    plan, chosen, seen, problems = state["events"], [], set(), []
    for c in body["events"]:
        keys = c.get("keys") if isinstance(c, dict) else None
        name = c.get("name") if isinstance(c, dict) else None
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in plan for k in keys):
            return jsonify(error="Nothing was moved: some events aren't in the current list. Find events again first."), 400
        if seen & set(keys) or len(set(keys)) != len(keys):
            return jsonify(error="Nothing was moved: an event was included twice. Reload the page and try again."), 400
        seen |= set(keys)
        group = sorted((plan[k] for k in keys), key=lambda e: e["start"])
        if len({e["library"] for e in group}) > 1:
            return jsonify(error="Nothing was moved: joined events must be from the same person's photos."), 400
        target = c.get("target") or None
        exclude = c.get("exclude") or []
        if target is not None and (not isinstance(target, str)
                                   or target not in state["targets"].get(group[0]["library"], set())):
            return jsonify(error="Nothing was moved: a chosen folder isn't one of that person's event folders. Find events again first."), 400
        if not isinstance(exclude, list) or not all(isinstance(i, str) for i in exclude):
            return jsonify(error="Nothing was moved: the request wasn't understood. Reload the page and try again."), 400
        if target is None and (not isinstance(name, str) or not events.folder_name(name, group[0]["start"])):
            problems.append(f"{group[0]['start']} (no name)")
            continue
        merged = dict(group[0])
        ex = set(exclude)
        keep = [(i, f) for e in group for i, f in zip(e["ids"], e["folders"]) if i not in ex]
        if not keep:
            problems.append(f"{group[0]['start']} (every photo unticked)")
            continue
        merged["ids"] = [i for i, _ in keep]
        merged["folders"] = [f for _, f in keep]
        # The folder's year and month come from the photos kept (as the page shows them).
        day_of = {it[0]: it[1] for e in group for it in e["items"]}
        merged["start"] = min(day_of.get(i, merged["start"]) for i in merged["ids"])
        chosen.append({"event": merged, "name": (name or "").strip(), "target": target})
    if problems:
        return jsonify(error="Nothing was moved. Give these a name (or a folder), or untick them: " + "; ".join(problems[:10])), 400

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(
            od, False, lambda m, *a: progress("Re-checking before moving… " + m.split("… ")[-1]))
        moves, skipped, missing = events.plan_moves(root_id, folders, items, chosen)
        r = rehome.move_files(od, root_id, folders, moves, progress) if moves else \
            {"done": 0, "failed": 0, "log": "", "stopped": False}
        r["skipped"] = skipped
        r["missing"] = missing
        r["events"] = len(chosen)
        r["folders"] = sorted({m["to"] for m in moves})
        _changed()
        return {"tool": "events", "stage": "moved", "summary": r}

    return jsonify(started=run_job("Filing events", work))


@app.post("/api/tool/verify")
def api_tool_verify():
    def work(progress):
        summary = verify.run_verify(od, store, progress, BACKUPS)
        tools_state["repair"] = {"at": time.time(), "items": summary.pop("damaged_items")}
        return {"tool": "verify", "stage": "checked", "summary": summary}

    return jsonify(started=run_job("Checking turned photos", work))


@app.post("/api/tool/repair")
def api_tool_repair():
    state = _fresh_plan("repair")
    if not state:
        return jsonify(error=STALE), 400

    def work(progress):
        r = fixer.repair(od, store, state["items"], progress)
        _changed()
        return {"tool": "repair", "stage": "done", "summary": r}

    return jsonify(started=run_job("Repairing photo details", work))


@app.get("/report/<name>")
def report(name):
    path = REPORTS.get(name)
    if not path or not os.path.exists(path):
        abort(404)
    resp = send_file(path, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/tidy")
def tidy():
    return send_from_directory(os.path.join(HERE, "static"), "tidy.html")


@app.get("/")
def index():
    return send_from_directory(os.path.join(HERE, "static"), "index.html")


if __name__ == "__main__":
    # Keep the window quiet: only problems are shown, not every page request.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    full_speed()
    url = f"http://localhost:{config['port']}/"
    print(f"\nPhoto review tool, version of {VERSION}\nRunning at {url}\nKeep this window open while you use it; close it to stop.\n")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=config["port"], debug=False, threaded=True)
