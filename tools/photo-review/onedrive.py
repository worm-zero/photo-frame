"""OneDrive access for the review tool: device-code sign-in and Microsoft Graph calls."""

import hashlib
import json
import os
import threading
import time
import urllib.parse

import requests
import requests.adapters

AUTH = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
GRAPH = "https://graph.microsoft.com/v1.0"
# Read and write: the tool fixes rotation tags and saves the frame's hidden list.
SCOPE = "Files.ReadWrite offline_access"


class NotSignedIn(Exception):
    pass


def q(item_id: str) -> str:
    """URL-encodes a OneDrive item id."""
    return urllib.parse.quote(item_id, safe="")


class OneDrive:
    def __init__(self, client_id: str, token_path: str):
        self.client_id = client_id
        self.token_path = token_path
        self.lock = threading.Lock()
        self.s = requests.Session()
        # Enough reusable connections for the parallel steps (each new one over Starlink costs
        # a fresh secure handshake).
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=24)
        self.s.mount("https://", adapter)
        self.pause_until = 0.0  # when OneDrive asks us to slow down, every thread waits
        self.tok = {}
        if os.path.exists(token_path):
            try:
                with open(token_path, encoding="utf-8") as f:
                    self.tok = json.load(f)
            except (OSError, ValueError):
                self.tok = {}

    # ---- Sign-in ----

    @property
    def signed_in(self) -> bool:
        return bool(self.tok.get("refresh_token"))

    def start_device_code(self) -> dict:
        r = self.s.post(f"{AUTH}/devicecode", data={"client_id": self.client_id, "scope": SCOPE}, timeout=30)
        r.raise_for_status()
        return r.json()

    def poll(self, device_code: str) -> str:
        """Returns "done", "authorization_pending", "slow_down", or another error code."""
        r = self.s.post(
            f"{AUTH}/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": self.client_id,
                "device_code": device_code,
            },
            timeout=30,
        )
        j = r.json()
        if r.ok:
            self._store(j)
            return "done"
        return j.get("error", "error")

    def sign_out(self):
        self.tok = {}
        if os.path.exists(self.token_path):
            os.remove(self.token_path)

    def _store(self, j: dict):
        self.tok = {
            "access_token": j["access_token"],
            "expires_at": time.time() + int(j.get("expires_in", 3600)) - 120,
            "refresh_token": j.get("refresh_token") or self.tok.get("refresh_token"),
        }
        with open(self.token_path, "w", encoding="utf-8") as f:
            json.dump(self.tok, f)

    def token(self, force: bool = False) -> str:
        with self.lock:
            if not self.signed_in:
                raise NotSignedIn()
            if not force and self.tok.get("access_token") and time.time() < self.tok.get("expires_at", 0):
                return self.tok["access_token"]
            r = self.s.post(
                f"{AUTH}/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.client_id,
                    "refresh_token": self.tok["refresh_token"],
                    "scope": SCOPE,
                },
                timeout=30,
            )
            if not r.ok:
                try:
                    error = r.json().get("error")
                except ValueError:
                    error = None
                if error == "invalid_grant":
                    self.sign_out()
                    raise NotSignedIn()
                r.raise_for_status()
            self._store(r.json())
            return self.tok["access_token"]

    # ---- Graph ----

    def request(self, method: str, url: str, headers=None, **kw) -> requests.Response:
        """A Graph call, retrying on throttling, server errors and expired tokens. Raises
        requests.ConnectionError if OneDrive couldn't be reached at all for about five minutes."""
        if not url.startswith("http"):
            url = GRAPH + url
        force = False
        r, last_error = None, None
        for attempt in range(10):
            wait = self.pause_until - time.time()
            if wait > 0:
                time.sleep(wait)
            try:
                # Getting a fresh sign-in token can hit a dropped connection too.
                h = dict(headers or {})
                h["Authorization"] = "Bearer " + self.token(force)
                force = False
                r, last_error = self.s.request(method, url, headers=h, timeout=180, **kw), None
            except requests.RequestException as e:
                # Wi-Fi blips, sleep and so on: keep trying for about five minutes.
                last_error = e
                time.sleep(min(5 * (attempt + 1), 60))
                continue
            if r.status_code == 401:
                force = True
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                wait = r.headers.get("Retry-After")
                pause = min(int(wait) if wait and wait.isdigit() else 5 * (attempt + 1), 120)
                if r.status_code in (429, 503):
                    # OneDrive is asking us to slow down: hold every thread, not just this one.
                    self.pause_until = max(self.pause_until, time.time() + pause)
                time.sleep(pause)
                continue
            return r
        if r is None or last_error is not None:
            raise requests.ConnectionError(f"Couldn't reach OneDrive for five minutes ({url})")
        return r

    def get_json(self, url: str) -> dict:
        r = self.request("GET", url)
        r.raise_for_status()
        return r.json()

    def download(self, url: str) -> bytes:
        # Graph redirects to the file itself; requests drops the sign-in header on that hop.
        r = self.request("GET", url, allow_redirects=True)
        r.raise_for_status()
        return r.content

    def replace_content(self, item_id: str, data: bytes, file_info: dict | None = None) -> dict:
        """Replaces a file's contents in place, keeping the same item (and OneDrive's version
        history) and its file dates, all in one step. Copes with dropped connections part-way,
        and if it can't tell whether the upload finished, checks the file in OneDrive."""
        item = {"@microsoft.graph.conflictBehavior": "replace"}
        dates = {k: v for k, v in (file_info or {}).items() if k in ("createdDateTime", "lastModifiedDateTime") and v}
        if dates:
            item["fileSystemInfo"] = dates
        session = self.request("POST", f"/me/drive/items/{q(item_id)}/createUploadSession", json={"item": item})
        session.raise_for_status()
        upload_url = session.json()["uploadUrl"]
        chunk = 320 * 1024 * 10  # must be a multiple of 320 KiB
        pos, total, tries = 0, len(data), 0
        while pos < total:
            end = min(pos + chunk, total)
            try:
                # The upload URL is pre-authorised: no sign-in header.
                r = self.s.put(upload_url, data=data[pos:end], timeout=300,
                               headers={"Content-Range": f"bytes {pos}-{end - 1}/{total}", "Content-Length": str(end - pos)})
                if r.status_code in (200, 201):
                    return r.json()
                if r.status_code == 202:
                    nxt = (r.json().get("nextExpectedRanges") or [f"{end}-"])[0]
                    pos, tries = int(nxt.split("-")[0]), 0
                    continue
            except (requests.ConnectionError, requests.Timeout):
                r = None
            # A blip, or an odd reply (e.g. 416, 404, 409 after a reply went missing): ask the
            # session where it got to and carry on from there.
            tries += 1
            if tries > 8:
                break
            time.sleep(min(5 * tries, 60))
            try:
                status = self.s.get(upload_url, timeout=60)
            except requests.RequestException:
                continue
            if status.status_code == 200:
                nxt = status.json().get("nextExpectedRanges") or []
                if nxt:
                    pos = int(nxt[0].split("-")[0])
                    continue
            if status.status_code == 404 and end >= total:
                break  # the session is gone after the last piece: it may well have finished
        # Not sure whether it finished: look at the file itself.
        if self._has_content(item_id, data):
            return {}
        raise requests.ConnectionError("Couldn't finish uploading to OneDrive")

    def _has_content(self, item_id: str, data: bytes) -> bool:
        """Whether the file in OneDrive is exactly these bytes (by size and SHA-1)."""
        try:
            meta = self.get_json(f"/me/drive/items/{q(item_id)}?$select=size,file")
        except requests.RequestException:
            return False
        if meta.get("size") != len(data):
            return False
        sha1 = ((meta.get("file") or {}).get("hashes") or {}).get("sha1Hash")
        if sha1:
            return sha1.upper() == hashlib.sha1(data).hexdigest().upper()
        try:  # no fingerprint offered: compare the file itself
            return self.download(f"/me/drive/items/{q(item_id)}/content") == data
        except requests.RequestException:
            return False

    def write_text(self, folder: str, name: str, text: str):
        """Saves a small text file at /<folder>/<name> in OneDrive, creating the folder if needed."""
        made = self.request(
            "POST",
            "/me/drive/root/children",
            json={"name": folder, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"},
        )
        if made.status_code not in (200, 201, 409):
            made.raise_for_status()
        path = urllib.parse.quote(f"{folder}/{name}")
        r = self.request(
            "PUT",
            f"/me/drive/root:/{path}:/content",
            data=text.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        )
        r.raise_for_status()
