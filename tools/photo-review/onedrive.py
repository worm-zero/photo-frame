"""OneDrive access for the review tool: device-code sign-in and Microsoft Graph calls."""

import json
import os
import threading
import time
import urllib.parse

import requests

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
        """A Graph call, retrying on throttling, server errors and expired tokens."""
        if not url.startswith("http"):
            url = GRAPH + url
        force = False
        r = None
        for attempt in range(10):
            try:
                # Getting a fresh sign-in token can hit a dropped connection too.
                h = dict(headers or {})
                h["Authorization"] = "Bearer " + self.token(force)
                force = False
                r = self.s.request(method, url, headers=h, timeout=180, **kw)
            except requests.RequestException:
                # Wi-Fi blips, sleep and so on: keep trying for about five minutes.
                time.sleep(min(5 * (attempt + 1), 60))
                continue
            if r.status_code == 401:
                force = True
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                wait = r.headers.get("Retry-After")
                time.sleep(min(int(wait) if wait and wait.isdigit() else 5 * (attempt + 1), 120))
                continue
            return r
        if r is None:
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

    def replace_content(self, item_id: str, data: bytes) -> dict:
        """Replaces a file's contents in place, keeping the same item (and OneDrive's version history)."""
        if len(data) < 4 * 1024 * 1024:
            r = self.request(
                "PUT",
                f"/me/drive/items/{q(item_id)}/content",
                data=data,
                headers={"Content-Type": "application/octet-stream"},
            )
            r.raise_for_status()
            return r.json()

        session = self.request(
            "POST",
            f"/me/drive/items/{q(item_id)}/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
        )
        session.raise_for_status()
        upload_url = session.json()["uploadUrl"]
        chunk = 320 * 1024 * 10  # must be a multiple of 320 KiB
        pos, total, r = 0, len(data), None
        while pos < total:
            end = min(pos + chunk, total)
            # The upload URL is pre-authorised: no sign-in header.
            r = self.s.put(
                upload_url,
                data=data[pos:end],
                headers={"Content-Range": f"bytes {pos}-{end - 1}/{total}", "Content-Length": str(end - pos)},
                timeout=300,
            )
            if r.status_code not in (200, 201, 202):
                r.raise_for_status()
            pos = end
        return r.json() if r is not None else {}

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
