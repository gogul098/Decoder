import io
import zipfile

import fakeredis
import httpx
import pytest
import respx

from app import webapp
from app.config import settings


def make_zip(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


APP = {"index.html": "<html>app</html>", "assets/index-abc.js": "js", "sw.js": "sw", "manifest.webmanifest": "{}"}


@pytest.fixture(autouse=True)
def fresh():
    webapp._files.clear(); webapp._state.update(version="", checked=0.0)
    old = settings.github_token
    yield
    settings.github_token = old


def test_unpack_skips_escapes_and_needs_index():
    files = webapp._unpack(make_zip(dict(APP, **{"../evil.py": "x", ".env": "x", "a/../../b": "x"})))
    assert set(files) == set(APP)
    with pytest.raises(ValueError):
        webapp._unpack(make_zip({"x.js": "1"}))


def test_routes_and_cache_rules():
    webapp._files.update({k: v.encode() for k, v in APP.items()})
    assert webapp.file_for("")[0] == b"<html>app</html>"
    assert webapp.file_for("settings")[0] == b"<html>app</html>"           # app routes get the page
    body, ctype, cache = webapp.file_for("assets/index-abc.js")
    assert "javascript" in ctype and "immutable" in cache
    assert webapp.file_for("sw.js")[2] == "no-cache"
    assert "manifest+json" in webapp.file_for("manifest.webmanifest")[1]
    assert webapp.file_for("missing.png") is None
    assert webapp.file_for("../../etc/passwd") is None


@pytest.mark.asyncio
@respx.mock
async def test_loads_from_private_release_and_saves_copy():
    settings.github_token = "tok"
    repo = settings.github_repo
    respx.get(f"https://api.github.com/repos/{repo}/releases/tags/latest").mock(
        return_value=httpx.Response(200, json={"assets": [{"name": "web.zip", "id": 9, "updated_at": "t1"}]}))
    respx.get(f"https://api.github.com/repos/{repo}/releases/assets/9").mock(
        return_value=httpx.Response(302, headers={"location": "https://objects.githubusercontent.com/w?sig=1"}))
    dl = respx.get("https://objects.githubusercontent.com/w?sig=1").mock(return_value=httpx.Response(200, content=make_zip(APP)))
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    async with httpx.AsyncClient() as c:
        assert await webapp.refresh(r, c, force=True)
        assert await webapp.refresh(r, c, force=True)          # same version: not downloaded again
    assert dl.call_count == 1 and webapp.file_for("")[0] == b"<html>app</html>"
    # a server waking up with GitHub unreachable still serves the saved copy
    webapp._files.clear(); webapp._state.update(version="", checked=0.0)
    respx.get(f"https://api.github.com/repos/{repo}/releases/tags/latest").mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as c:
        assert await webapp.refresh(r, c, force=True)
    assert webapp.file_for("sw.js")[0] == b"sw"
