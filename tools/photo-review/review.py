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
import duplicates
import fixer
import rehome
import scanner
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
        if origin and origin.split("//")[-1].split(":")[0] not in ("localhost", "127.0.0.1"):
            abort(403)
        # Browsers can only send JSON to another site after asking permission first, which
        # this server never gives, so requiring JSON blocks forged requests from other pages.
        if not (request.content_type or "").startswith("application/json"):
            abort(415)

# ---- Background jobs (one at a time) ----

job = {"name": None, "message": "", "error": None, "result": None, "done": None, "total": None}
job_lock = threading.Lock()


def run_job(name, fn):
    with job_lock:
        if job["name"]:
            return False
        job.update(name=name, message="Starting…", error=None, result=None, done=None, total=None)

    def progress(msg, done=None, total=None):
        job["message"] = msg
        job["done"], job["total"] = done, total

    def worker():
        try:
            job["result"] = fn(progress)
            job["message"] = "Done"
        except NotSignedIn:
            job["error"] = "Not signed in to OneDrive. Sign in and try again."
        except ValueError as e:  # a plain-English refusal from one of the tools
            job["error"] = str(e)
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
        done=job["done"],
        total=job["total"],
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


# ---- Tidy-up tools ----
# Each tool works in two steps: a check that plans what would change (and writes a report),
# then, if you go ahead, the change itself, carried out from that same plan.

tools_state = {}
PLAN_LIFETIME = 30 * 60  # a plan older than this must be checked again before acting on it
REPORTS = {"duplicates": duplicates.REPORT, "rehome": rehome.REPORT, "sort": sort_by_year.REPORT}


def _clean_list(values):
    return [v.strip() for v in (values or []) if v and v.strip()]


def _fresh_plan(tool):
    state = tools_state.get(tool)
    if not state or time.time() - state["at"] > PLAN_LIFETIME:
        return None
    return state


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
        return jsonify(error="Please run the check again first: the last one is more than 30 minutes old."), 400
    body = request.get_json(silent=True) or {}
    chosen = set(body.get("folders") or [])
    folders = [s for s in state["result"]["safe"] if s["id"] in chosen]
    clean = state["result"]["clean"] if body.get("files", True) else []

    def work(progress):
        # Check again just before deleting, in case anything changed in OneDrive since the
        # check (a kept copy moved or deleted elsewhere): only delete what is still safe.
        o = state["options"]
        root_id, pics_id, all_folders, items = duplicates.list_drive(od, o["everywhere"],
                                                                     lambda m, *a: progress("Re-checking before deleting… " + m.split("… ")[-1]))
        fresh = duplicates.analyse(root_id, pics_id, all_folders, items, o["keep"], o["clean"], o["everywhere"])
        still_safe = {s["id"] for s in fresh["safe"]}
        go_folders = [f for f in folders if f["id"] in still_safe]
        go_files = [c for c in fresh["clean"] if c["id"] in {x["id"] for x in clean}] if clean else []
        skipped = (len(folders) - len(go_folders)) + (len(clean) - len(go_files))
        r = duplicates.delete_files(od, go_files, progress, go_folders)
        r["skipped"] = skipped
        tools_state.pop("duplicates", None)
        return {"tool": "duplicates", "stage": "deleted", "summary": r}

    return jsonify(started=run_job("Deleting duplicates", work))


@app.post("/api/tool/rehome")
def api_tool_rehome():
    body = request.get_json(silent=True) or {}
    folder, clean = (body.get("folder") or "").strip(), _clean_list(body.get("clean"))
    if not folder:
        return jsonify(error="Choose the folder to empty first."), 400

    def work(progress):
        root_id, pics_id, folders, items = duplicates.list_drive(od, False, progress)
        progress("Working out where each photo should go…")
        p = rehome.plan(root_id, pics_id, folders, items, folder, clean)
        if p is None:
            raise ValueError(f'No folder in Pictures matches "{folder}".')
        rehome.write_report(p)
        tools_state["rehome"] = {"at": time.time(), "plan": p, "root": root_id, "folders": folders}
        return {"tool": "rehome", "stage": "checked", "summary": {
            "moves": len(p["moves"]), "total": p["total"], "sources": p["sources"],
            "bytes": sum(m["size"] for m in p["moves"]), "destinations": len({m["to"] for m in p["moves"]})}}

    return jsonify(started=run_job("Planning moves", work))


@app.post("/api/tool/rehome/move")
def api_tool_rehome_move():
    state = _fresh_plan("rehome")
    if not state:
        return jsonify(error="Please plan the moves again first: the last plan is more than 30 minutes old."), 400

    def work(progress):
        r = rehome.move_files(od, state["root"], state["folders"], state["plan"]["moves"], progress)
        tools_state.pop("rehome", None)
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
            raise ValueError("Couldn't find the folders to sort: " + ", ".join(sources))
        sort_by_year.write_report(p)
        tools_state["sort"] = {"at": time.time(), "plan": p, "root": root_id, "folders": folders}
        years = {}
        for m in p["moves"]:
            years[m["year"]] = years.get(m["year"], 0) + 1
        hows = {}
        for m in p["moves"]:
            hows[m["why"]] = hows.get(m["why"], 0) + 1
        return {"tool": "sort", "stage": "checked", "summary": {
            "moves": len(p["moves"]), "sources": p["sources"], "base": p["base"],
            "bytes": sum(m["size"] for m in p["moves"]), "years": dict(sorted(years.items())), "how": hows}}

    return jsonify(started=run_job("Planning the sort", work))


@app.post("/api/tool/sort/move")
def api_tool_sort_move():
    state = _fresh_plan("sort")
    if not state:
        return jsonify(error="Please plan the sort again first: the last plan is more than 30 minutes old."), 400

    def work(progress):
        r = rehome.move_files(od, state["root"], state["folders"], state["plan"]["moves"], progress)
        tools_state.pop("sort", None)
        return {"tool": "sort", "stage": "moved", "summary": r}

    return jsonify(started=run_job("Sorting photos", work))


@app.post("/api/tool/verify")
def api_tool_verify():
    def work(progress):
        return {"tool": "verify", "stage": "checked", "summary": verify.run_verify(od, store, progress)}

    return jsonify(started=run_job("Checking turned photos", work))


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
    url = f"http://localhost:{config['port']}/"
    print(f"\nPhoto review is running at {url}\nKeep this window open while you use it; close it to stop.\n")
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=config["port"], debug=False, threaded=True)
