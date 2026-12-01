"""Redis layout shared by the ingester, the workers and the API.

  feed:<category>        latest top-5 for the category (JSON)        written by the ingester only
  feed:<category>:at     when it was written
  story:<id>             one story (JSON), kept 3 days
  explain:<id>           decoded story (JSON), kept 24 h
  explain:<id>:status    queued / finding / writing / error:...

Pub/sub channels
  news:updates           ingester -> {"category", "updated", "stories"} whenever a top-5 changes
  decode:<id>            worker   -> {"stage": ..., ...} progress of one story's decoding
"""
import json
import time

import redis.asyncio as aioredis

from . import news
from .config import settings

NEWS_CHANNEL = "news:updates"


def decode_channel(story_id: str) -> str:
    return f"decode:{story_id}"


def redis_client() -> aioredis.Redis:
    return aioredis.from_url(settings.redis_url, decode_responses=True)


async def get_json(r: aioredis.Redis, key: str):
    v = await r.get(key)
    return json.loads(v) if v else None


def _img_key(url: str) -> str:
    import hashlib
    return "imgok:" + hashlib.sha1(url.encode()).hexdigest()[:20]


async def allow_images(r: aioredis.Redis, stories: list[dict]) -> None:
    """Remember photo URLs the server attached to stories; only these may go through /api/img."""
    urls = [s.get("image", "") for s in stories if str(s.get("image", "")).startswith(("http://", "https://"))]
    if urls:
        pipe = r.pipeline()
        for u in urls:
            pipe.set(_img_key(u), "1", ex=8 * 24 * 3600)
        await pipe.execute()


async def image_allowed(r: aioredis.Redis, url: str) -> bool:
    return bool(await r.exists(_img_key(url)))


def _ist_day() -> str:
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")


def archive_key(category: str) -> str:
    return f"archive:{category}:{_ist_day()}"


def _brief(s: dict, now: float) -> dict:
    return {"id": s["id"], "title": s["title"], "published": s["published"], "outlets": s.get("outlets", 1),
            "source": (s.get("sources") or [{}])[0].get("name", ""), "category": s.get("category", ""), "archived": now}


def _seen(title: str, pool: list[dict]) -> bool:
    """Same event as anything in pool? (titles change between ingests, so compare words, not ids)"""
    tk = news.tokens(title)
    return any(p["id"] == news.story_id(title) or news.jaccard(tk, news.tokens(p["title"])) >= 0.34 for p in pool)


async def ingest(r: aioredis.Redis, category: str, rotate: bool = False) -> dict:
    """Pull RSS for one category and update its top 5.

    Stories that leave the top 5 go to today's archive (kept for the day, IST). Archived stories
    never come back into the top 5. With rotate=True (pull-to-refresh) the whole current top 5 is
    archived and replaced by the best stories not seen yet today. Only the ingester calls this,
    so opening the app never triggers RSS fetches by itself."""
    now = time.time()
    log = {"category": category, "at": now, "rotate": rotate, "feeds": []}
    if not await r.set(f"lock:ingest:{category}", "1", nx=True, ex=120):
        log["result"] = "skipped: another ingest is running"
        return log
    try:
        candidates = await news.top_stories(category, top=30, report=log["feeds"])
        log["candidates"] = len(candidates)
        old = await get_json(r, f"feed:{category}") or []
        archive = await get_json(r, archive_key(category)) or []
        pool = [c for c in candidates if not _seen(c["title"], archive)]
        if rotate:
            pool = [c for c in pool if not _seen(c["title"], old)]
        if not candidates:
            log["result"] = "no items from any feed (blocked or down); kept the old list"
            return log
        if rotate and not pool:
            log["result"] = "nothing new since the last refresh; kept the current list"
            await r.set(f"feed:{category}:at", str(now))
            return log
        new = pool[:5] if not rotate else pool[:5]
        if not rotate and len(new) < 5:          # keep current stories to fill the list when news is slow
            new += [o for o in old if not _seen(o["title"], new)][: 5 - len(new)]
        if not settings.news_mock:                # photos for stories whose feed item had none
            from .images import add_missing_images
            log["images_added"] = await add_missing_images(new, r)
        log["with_image"] = sum(1 for s in new if s.get("image"))
        await allow_images(r, new)
        retired = old if rotate else [o for o in old if not _seen(o["title"], new)]
        archive = [_brief(o, now) for o in retired if not _seen(o["title"], archive)] + archive
        # A story can sit in Markets and in a Markets chip (Stocks, SIP…): keep the most specific
        # label, and the first chip that claimed it, so its page doesn't flip between labels.
        prev = await r.mget([f"story:{s['id']}" for s in new]) if new else []
        pipe = r.pipeline()
        for s, raw in zip(new, prev):
            had = (json.loads(raw).get("category") if raw else "") or ""
            keep = s if not had or had == category or (had in news.CATEGORIES and category not in news.CATEGORIES) \
                else dict(s, category=had)
            pipe.set(f"story:{s['id']}", json.dumps(keep), ex=3 * 24 * 3600)
        pipe.set(f"feed:{category}", json.dumps(new))
        pipe.set(f"feed:{category}:at", str(now))
        pipe.set(archive_key(category), json.dumps(archive[:60]), ex=36 * 3600)
        await pipe.execute()
        changed = [(s["id"], s.get("image")) for s in new] != [(s["id"], s.get("image")) for s in old]
        log.update(new=[s["title"][:80] for s in new], archived=len(retired), archive_size=len(archive))
        if changed:
            receivers = await r.publish(NEWS_CHANNEL, json.dumps(
                {"category": category, "updated": now, "stories": new, "archive": archive[:60]}))
            log["result"] = f"published new top 5 to Redis ({receivers} API process(es) listening)"
        else:
            log["result"] = "same top 5 as before; nothing published"
        return log
    except Exception as e:  # noqa: BLE001
        log["result"] = f"error: {e}"
        return log
    finally:
        await r.delete(f"lock:ingest:{category}")
        await r.set(f"ingest:last:{category}", json.dumps(log), ex=7 * 24 * 3600)


async def snapshot(r: aioredis.Redis, category: str) -> dict:
    stories = await get_json(r, f"feed:{category}") or []
    archive = await get_json(r, archive_key(category)) or []
    return {"category": category, "updated": float(await r.get(f"feed:{category}:at") or 0),
            "stories": stories, "archive": archive}


async def set_status(r: aioredis.Redis, story_id: str, stage: str, ttl: int = 600, **extra) -> None:
    await r.set(f"explain2:{story_id}:status", stage, ex=ttl)
    await r.publish(decode_channel(story_id), json.dumps({"stage": stage, **extra}))
