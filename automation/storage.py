"""Where backups go: Google Drive in real use, a local folder for offline testing."""
import hashlib
import os
import shutil
from pathlib import Path

import requests
from django.conf import settings

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
UPLOAD_CHUNK = 8 * 1024 * 1024  # must be a multiple of 256 KB
TIMEOUT = 60


class StorageError(Exception):
    pass


def md5_of(path):
    h = hashlib.md5()  # Drive reports MD5; used only to prove the copy is identical
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class LocalTarget:
    """A folder on disk that behaves like Drive. Used offline and in tests."""

    name = "Local folder"

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def ensure_folder(self, name, parent=None):
        rel = Path(parent or "") / name
        (self.root / rel).mkdir(parents=True, exist_ok=True)
        return str(rel)

    def upload(self, path, name, folder):
        rel = Path(folder) / name
        shutil.copyfile(path, self.root / rel)
        return {"id": str(rel), "md5": md5_of(self.root / rel), "size": os.path.getsize(self.root / rel)}

    def list(self, folder, prefix=""):
        out = []
        for p in sorted((self.root / folder).glob(f"{prefix}*")):
            if p.is_file():
                out.append({"id": str(Path(folder) / p.name), "name": p.name, "md5": md5_of(p), "size": p.stat().st_size})
        return out

    def delete(self, file_id):
        (self.root / file_id).unlink(missing_ok=True)

    def download(self, file_id):
        return (self.root / file_id).read_bytes()


class DriveTarget:
    name = "Google Drive"

    def __init__(self, client_id, client_secret, refresh_token):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._token = None
        self.session = requests.Session()

    # auth
    def _access_token(self):
        if self._token:
            return self._token
        r = self.session.post(TOKEN_URL, data={
            "client_id": self.client_id, "client_secret": self.client_secret,
            "refresh_token": self.refresh_token, "grant_type": "refresh_token",
        }, timeout=TIMEOUT)
        if r.status_code != 200:
            raise StorageError(f"Google sign-in failed ({r.status_code}). Reconnect Google Drive on the System page.")
        self._token = r.json()["access_token"]
        return self._token

    def _h(self, extra=None):
        h = {"Authorization": f"Bearer {self._access_token()}"}
        h.update(extra or {})
        return h

    def _check(self, r, what):
        if r.status_code >= 400:
            raise StorageError(f"Drive {what} failed ({r.status_code}): {r.text[:200]}")
        return r

    # operations
    def ensure_folder(self, name, parent=None):
        q = f"name = '{name}' and mimeType = '{FOLDER_MIME}' and trashed = false"
        if parent:
            q += f" and '{parent}' in parents"
        r = self._check(self.session.get(f"{API}/files", headers=self._h(),
                                         params={"q": q, "fields": "files(id,name)"}, timeout=TIMEOUT), "search")
        files = r.json().get("files", [])
        if files:
            return files[0]["id"]
        meta = {"name": name, "mimeType": FOLDER_MIME}
        if parent:
            meta["parents"] = [parent]
        r = self._check(self.session.post(f"{API}/files", headers=self._h(), json=meta,
                                          params={"fields": "id"}, timeout=TIMEOUT), "create folder")
        return r.json()["id"]

    def upload(self, path, name, folder):
        size = os.path.getsize(path)
        r = self._check(self.session.post(
            f"{UPLOAD_API}/files", params={"uploadType": "resumable", "fields": "id"},
            headers=self._h({"X-Upload-Content-Type": "application/octet-stream",
                             "X-Upload-Content-Length": str(size)}),
            json={"name": name, "parents": [folder]}, timeout=TIMEOUT), "start upload")
        session_url = r.headers["Location"]
        sent = 0
        result = None
        with open(path, "rb") as f:
            if size == 0:
                result = self._check(self.session.put(session_url, data=b"", headers={"Content-Length": "0"},
                                                      timeout=TIMEOUT), "upload").json()
            while sent < size:
                block = f.read(UPLOAD_CHUNK)
                end = sent + len(block) - 1
                r = self.session.put(session_url, data=block, timeout=TIMEOUT * 5, headers={
                    "Content-Length": str(len(block)), "Content-Range": f"bytes {sent}-{end}/{size}"})
                if r.status_code in (200, 201):
                    result = r.json()
                elif r.status_code != 308:
                    self._check(r, "upload")
                sent = end + 1
        if not result:
            raise StorageError("Drive upload did not finish.")
        meta = self._check(self.session.get(f"{API}/files/{result['id']}", headers=self._h(),
                                            params={"fields": "id,md5Checksum,size"}, timeout=TIMEOUT), "check").json()
        return {"id": meta["id"], "md5": meta.get("md5Checksum", ""), "size": int(meta.get("size", 0))}

    def list(self, folder, prefix=""):
        q = f"'{folder}' in parents and trashed = false"
        if prefix:
            q += f" and name contains '{prefix}'"
        out, page = [], None
        while True:
            params = {"q": q, "fields": "nextPageToken,files(id,name,md5Checksum,size)", "pageSize": 1000,
                      "orderBy": "name"}
            if page:
                params["pageToken"] = page
            r = self._check(self.session.get(f"{API}/files", headers=self._h(), params=params, timeout=TIMEOUT), "list")
            data = r.json()
            for f in data.get("files", []):
                if f["name"].startswith(prefix):
                    out.append({"id": f["id"], "name": f["name"], "md5": f.get("md5Checksum", ""),
                                "size": int(f.get("size", 0))})
            page = data.get("nextPageToken")
            if not page:
                return out

    def delete(self, file_id):
        r = self.session.delete(f"{API}/files/{file_id}", headers=self._h(), timeout=TIMEOUT)
        if r.status_code not in (204, 404):
            self._check(r, "delete")

    def download(self, file_id):
        r = self._check(self.session.get(f"{API}/files/{file_id}", headers=self._h(),
                                         params={"alt": "media"}, timeout=TIMEOUT * 5), "download")
        return r.content


def get_target(cfg=None):
    """The configured backup target, or None if nothing is set up yet."""
    local = os.environ.get("BACKUP_LOCAL_DIR") or getattr(settings, "BACKUP_LOCAL_DIR", None)
    if local:
        return LocalTarget(local)
    from .models import SystemSettings
    cfg = cfg or SystemSettings.load()
    if cfg.drive_connected:
        return DriveTarget(cfg.drive_client_id, cfg.drive_client_secret, cfg.drive_refresh_token)
    return None
