"""Serves the Decoded web app (iPhone home-screen app and browsers) from this server.

GitHub Actions builds the web app and attaches it to the "latest" release as web.zip. This module
fetches that zip (through the same read-only token as app updates, so the repo can be private),
keeps a copy in Redis so a server waking from sleep can serve it straight away, and checks for a
new build every few minutes. Files are held in memory: the whole app is well under a megabyte.
"""
from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import posixpath
import time
import zipfile

import httpx

from . import releases
from .config import settings

log = logging.getLogger("webapp")
ASSET = "web.zip"
MAX_ZIP = 8_000_000
MAX_FILES = 300
CHECK_S = 300

_files: dict[str, bytes] = {}
_state = {"version": "", "checked": 0.0}
_lock = asyncio.Lock()

TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".webmanifest": "application/manifest+json",
         ".png": "image/png", ".svg": "image/svg+xml", ".woff2": "font/woff2", ".woff": "font/woff", ".json": "application/json"}


def _unpack(blob: bytes) -> dict[str, bytes]:
    if len(blob) > MAX_ZIP:
        raise ValueError("web.zip too large")
    out, total = {}, 0
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > MAX_FILES:
            raise ValueError("too many files")
        for i in infos:
            name = posixpath.normpath(i.filename.replace("\\", "/")).lstrip("/")
            if name.startswith("..") or "/../" in f"/{name}/" or name.startswith("."):
                continue                          # nothing outside the app folder, no dotfiles
            total += i.file_size
            if total > 4 * MAX_ZIP:
                raise ValueError("unpacked too large")
            out[name] = z.read(i)
    if "index.html" not in out:
        raise ValueError("no index.html")
    return out


async def _fetch(client: httpx.AsyncClient) -> tuple[str, bytes] | None:
    """(version, zip bytes) of the release's web.zip, or None when it hasn't changed."""
    if settings.github_token:
        r = await client.get(f"{releases.API}/repos/{settings.github_repo}/releases/tags/latest",
                             headers=releases._gh_headers(), timeout=10)
        if r.status_code != 200:
            raise releases.Unavailable(f"release {r.status_code}")
        asset = next((a for a in r.json().get("assets", []) if a["name"] == ASSET), None)
        if not asset:
            raise releases.Unavailable("no web.zip")
        version = f'{asset["id"]}:{asset.get("updated_at", "")}'
        if version == _state["version"]:
            return None
        link = await releases._asset_link(client, asset["id"])
    else:
        link = f"https://github.com/{settings.github_repo}/releases/download/latest/{ASSET}"
        head = await client.head(link, timeout=10, follow_redirects=True)
        version = head.headers.get("etag") or head.headers.get("last-modified") or ""
        if head.status_code != 200:
            raise releases.Unavailable(f"web.zip {head.status_code}")
        if version and version == _state["version"]:
            return None
    r = await client.get(link, timeout=30, follow_redirects=True)
    if r.status_code != 200 or len(r.content) > MAX_ZIP:
        raise releases.Unavailable(f"download {r.status_code}")
    return version or str(len(r.content)), r.content


async def refresh(r, client: httpx.AsyncClient, force: bool = False) -> bool:
    """Make sure the newest web app is loaded. Returns True if something is being served."""
    if not force and _files and time.time() - _state["checked"] < CHECK_S:
        return True
    async with _lock:
        if not force and _files and time.time() - _state["checked"] < CHECK_S:
            return True
        _state["checked"] = time.time()
        if not _files:                                   # just woke up: start from the saved copy
            try:
                saved, ver = await r.get("web:zip:raw"), await r.get("web:zip:ver")
                if saved:
                    _files.update(_unpack(bytes.fromhex(saved))); _state["version"] = ver or ""
            except Exception as e:
                log.warning("saved web app unusable: %s", e)
        try:
            got = await _fetch(client)
            if got:
                version, blob = got
                files = _unpack(blob)
                _files.clear(); _files.update(files); _state["version"] = version
                await r.set("web:zip:raw", blob.hex()); await r.set("web:zip:ver", version)
                log.info("web app loaded: %s (%d files)", version, len(files))
        except Exception as e:
            log.warning("web app check failed: %s", e)
        return bool(_files)


def file_for(path: str) -> tuple[bytes, str, str] | None:
    """(body, content type, cache-control) for a request path, or None."""
    name = posixpath.normpath(path.lstrip("/")) if path.strip("/") else "index.html"
    if name in (".", ""):
        name = "index.html"
    if name.startswith("..") or "\\" in path:
        return None
    body = _files.get(name)
    if body is None:
        if "." in posixpath.basename(name):
            return None                                   # a missing file stays missing
        name, body = "index.html", _files.get("index.html")   # the app's own routes
        if body is None:
            return None
    ext = posixpath.splitext(name)[1].lower()
    ctype = TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype in ("application/manifest+json", "image/svg+xml", "application/json"):
        ctype += "; charset=utf-8"
    cache = "public, max-age=31536000, immutable" if name.startswith("assets/") else "no-cache"
    return body, ctype, cache
