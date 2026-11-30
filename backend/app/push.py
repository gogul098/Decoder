"""Web Push story alerts for the web app (iPhone home-screen app, desktop and Android browsers).

The server makes its own VAPID key pair on first start and keeps it in Redis, so there is nothing
to configure. Phones subscribe through /api/push/subscribe; every 3 hours or so during the day
(08:00–22:30 IST) one top story goes out, rotating through the topics. A tick can come from the
worker's cron while the server is awake, or from a scheduled GitHub Action that also wakes a
sleeping Render server; either way at most one alert goes out per window.

Redis:
  push:vapid          JSON {private_pem, public}            the server's key pair
  push:subs           hash sha1(endpoint) -> JSON subscription + lang
  push:last           when the last round went out
  push:cat            rotation counter
  push:sent           set of story ids already sent (30 days)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import redis.asyncio as aioredis

from .langs import LABELS, norm

log = logging.getLogger("push")
IST = timezone(timedelta(hours=5, minutes=30))
GAP_S = 3 * 3600 - 15 * 60          # a GitHub schedule a little early still counts
MAX_SUBS = 20000
CATS = ["tech", "india", "markets", "world", "oil", "security"]
# only real browser push services: the server never sends requests anywhere else
PUSH_HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com",
              "push.services.mozilla.com", "notify.windows.com", "android.googleapis.com")


class BadSubscription(ValueError):
    pass


async def keys(r: aioredis.Redis) -> dict:
    raw = await r.get("push:vapid")
    if raw:
        return json.loads(raw)
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid01
    v = Vapid01(); v.generate_keys()
    pem = v.private_pem().decode()
    pub = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    data = {"private_pem": pem, "public": base64.urlsafe_b64encode(pub).rstrip(b"=").decode()}
    if not await r.set("push:vapid", json.dumps(data), nx=True):     # another process won the race
        return json.loads(await r.get("push:vapid"))
    return data


def _check(sub: dict) -> dict:
    try:
        ep = str(sub["endpoint"]); k = sub["keys"]; p256, auth = str(k["p256dh"]), str(k["auth"])
    except (KeyError, TypeError):
        raise BadSubscription("missing fields")
    u = urlparse(ep)
    host = (u.hostname or "").lower()
    if u.scheme != "https" or len(ep) > 1000 or not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS):
        raise BadSubscription("not a browser push service")
    if not (20 < len(p256) < 200 and 8 < len(auth) < 64):
        raise BadSubscription("bad keys")
    return {"endpoint": ep, "keys": {"p256dh": p256, "auth": auth}}


def _sid(endpoint: str) -> str:
    return hashlib.sha1(endpoint.encode()).hexdigest()


async def subscribe(r: aioredis.Redis, sub: dict, lang: str) -> None:
    clean = _check(sub)
    sid = _sid(clean["endpoint"])
    if not await r.hexists("push:subs", sid) and await r.hlen("push:subs") >= MAX_SUBS:
        raise BadSubscription("full")
    clean["lang"] = norm(lang)
    await r.hset("push:subs", sid, json.dumps(clean))


async def unsubscribe(r: aioredis.Redis, endpoint: str) -> None:
    await r.hdel("push:subs", _sid(str(endpoint)))


def _send_one(sub: dict, payload: str, vapid: dict, subject: str):
    from py_vapid import Vapid01
    from pywebpush import WebPushException, webpush
    try:
        webpush({"endpoint": sub["endpoint"], "keys": sub["keys"]}, payload,
                vapid_private_key=Vapid01.from_pem(vapid["private_pem"].encode()), vapid_claims={"sub": subject},
                ttl=4 * 3600, headers={"Urgency": "normal"}, timeout=10)
        return "ok"
    except WebPushException as e:
        code = getattr(e.response, "status_code", 0)
        return "gone" if code in (404, 410) else f"err {code}"
    except Exception as e:  # network trouble: keep the subscription
        return f"err {type(e).__name__}"


def window_open(now: float | None = None) -> bool:
    t = datetime.fromtimestamp(now or time.time(), IST)
    return (8, 0) <= (t.hour, t.minute) <= (22, 30)


async def round_due(r: aioredis.Redis, now: float | None = None) -> bool:
    now = now or time.time()
    return window_open(now) and now - float(await r.get("push:last") or 0) >= GAP_S


async def pick_story(r: aioredis.Redis) -> dict | None:
    from .store import get_json
    start = int(await r.incr("push:cat"))
    for i in range(len(CATS)):
        cat = CATS[(start + i) % len(CATS)]
        for s in (await get_json(r, f"feed:{cat}") or [])[:3]:
            if not await r.sismember("push:sent", s["id"]):
                return dict(s, category=cat)
    return None


async def run_round(r: aioredis.Redis, bal, subject: str, force: bool = False) -> dict:
    """Send one alert to every subscriber, at most once per window (a Redis lock stops doubles)."""
    if not force and not await round_due(r):
        return {"sent": 0, "reason": "not due"}
    if not await r.set("push:lock", "1", nx=True, ex=600):
        return {"sent": 0, "reason": "busy"}
    try:
        subs = {k: json.loads(v) for k, v in (await r.hgetall("push:subs")).items()}
        await r.set("push:last", str(time.time()))
        if not subs:
            return {"sent": 0, "reason": "no subscribers"}
        story = await pick_story(r)
        if not story:
            return {"sent": 0, "reason": "no new story"}
        await r.sadd("push:sent", story["id"]); await r.expire("push:sent", 30 * 86400)
        vapid = await keys(r)
        titles = {"en": story["title"]}
        for lang in {s.get("lang", "en") for s in subs.values()} - {"en"}:
            try:
                from .translate import titles as tr
                titles[lang] = (await tr(r, bal, lang, [story])).get(story["id"], story["title"])
            except Exception:
                titles[lang] = story["title"]
        loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(16)

        async def one(sid, sub):
            lang = sub.get("lang", "en")
            payload = json.dumps({"title": "Decoded · " + LABELS.get(lang, LABELS["en"]).get(story["category"], ""),
                                  "body": titles.get(lang, story["title"]), "url": f"#/s/{story['id']}",
                                  "tag": "decoded-" + story["category"]}, ensure_ascii=False)
            async with sem:
                res = await loop.run_in_executor(None, _send_one, sub, payload, vapid, subject)
            if res == "gone":
                await r.hdel("push:subs", sid)
            return res

        results = await asyncio.gather(*(one(k, v) for k, v in subs.items()))
        ok = results.count("ok")
        log.info("push round: %s to %d of %d", story["id"], ok, len(subs))
        return {"sent": ok, "of": len(subs), "story": story["id"]}
    finally:
        await r.delete("push:lock")
