"""Queue workers (arq). Run as many copies as you like:  arq app.worker.WorkerSettings

Two kinds of work:
  * ingest_all (cron, every FEED_TTL): RSS -> rank -> Redis -> publish on news:updates
  * decode_story (queued on demand): previous news leads -> Groq (via the balancer) -> Redis,
    publishing progress on decode:<id> so the app sees it live.
The cron runs on every worker, but a Redis lock lets only one of them ingest each category."""
from __future__ import annotations

import json
import logging

from arq import cron, func
from arq.connections import RedisSettings

from . import news
from .balancer import Balancer, LLMError
from .config import settings
from .explain import build_messages, validate
from .langs import norm, story_key
from .store import allow_images, decode_channel, get_json, ingest, redis_client, set_status

log = logging.getLogger("worker")


async def startup(ctx):
    ctx["r"] = redis_client()
    ctx["bal"] = Balancer(ctx["r"])
    await ctx["bal"].discover()
    log.info("worker ready with %d model lanes", len(ctx["bal"].lanes))


async def shutdown(ctx):
    await ctx["bal"].http.aclose()
    await ctx["r"].aclose()


async def decode_story(ctx, story_id: str, lang: str = "en") -> str:
    r = ctx["r"]
    lang = norm(lang)
    sk = story_key(story_id, lang)                  # one cache entry per story per language
    done = await r.get(f"explain2:{sk}")
    if done:
        await r.publish(decode_channel(sk), json.dumps({"stage": "ready", "result": json.loads(done)}))
        return "cached"
    story = await get_json(r, f"story:{story_id}")
    if not story:
        await set_status(r, sk, "error:This story has expired. Pull down to refresh.", ttl=60)
        return "missing"
    try:
        await set_status(r, sk, "finding")
        leads = await news.previous_leads(story)
        await set_status(r, sk, "writing", leads=len(leads))
        raw, model = await ctx["bal"].chat_json(build_messages(story, leads, lang), min_weight=3 if lang != "en" else 0)
        result = validate(raw)
    except LLMError as e:          # every model busy or out of quota: friendly, retryable
        log.warning("decode busy for %s: %s", sk, e)
        await set_status(r, sk, "error:busy: Decoding is busy right now. Try again in a few minutes.", ttl=30)
        return "busy"
    except Exception as e:  # noqa: BLE001 — any other failure becomes a readable status
        log.exception("decode failed for %s", sk)
        await set_status(r, sk, "error:Couldn't decode this story right now.", ttl=60)
        return "error"
    # Every earlier report becomes a story of its own, so the app can open and decode it in place
    lead_out = []
    for l in leads:
        lid = news.story_id(l["title"])
        lead_story = {"id": lid, "title": l["title"], "summary": l.get("summary", ""), "published": l["published"],
                      "outlets": 1, "category": story.get("category", ""),
                      "image": (l.get("image") or "").replace("http://", "https://", 1),
                      "image_credit": l["source"] if l.get("image") else "",
                      "sources": [{"name": l["source"], "url": l["url"], "title": l["title"]}]}
        await r.set(f"story:{lid}", json.dumps(lead_story), ex=7 * 24 * 3600, nx=True)
        await allow_images(r, [lead_story])
        lead_out.append({"id": lid, **{k: l[k] for k in ("title", "source", "url", "published")}})
    if not story.get("image") and not settings.news_mock:      # a photo for stories opened from earlier coverage
        try:
            from .images import add_missing_images
            if await add_missing_images([story], r):
                await r.set(f"story:{story_id}", json.dumps(story), ex=7 * 24 * 3600)
                await allow_images(r, [story])
        except Exception:  # noqa: BLE001
            pass
    result.update({"id": story_id, "lang": lang, "model": model, "story": story, "leads": lead_out})
    await r.set(f"explain2:{sk}", json.dumps(result), ex=settings.explain_ttl)
    await r.delete(f"explain2:{sk}:status")
    await r.publish(decode_channel(sk), json.dumps({"stage": "ready", "result": result}))
    return "ok"


async def ingest_all(ctx):
    for cat in news.ALL_FEEDS:
        await ingest(ctx["r"], cat)
        if settings.prewarm and cat in news.CATEGORIES:   # decoding ahead costs Groq quota: main topics only
            for s in await get_json(ctx["r"], f"feed:{cat}") or []:
                await ctx["redis"].enqueue_job("decode_story", s["id"], _job_id=f"decode:{s['id']}")


async def push_tick(ctx):
    """Story alert for web-app subscribers, when one is due (at most one per ~3 hours, daytime IST)."""
    from . import push
    return await push.run_round(ctx["r"], ctx["bal"], settings.push_subject)


async def refresh_category(ctx, category: str):
    """Pull-to-refresh: archive the current top 5 and bring in the next unseen stories."""
    return (await ingest(ctx["r"], category, rotate=True)).get("result")


class WorkerSettings:
    functions = [func(decode_story, keep_result=0, timeout=180, max_tries=2),
                 func(ingest_all, keep_result=0, timeout=300),
                 func(refresh_category, keep_result=0, timeout=120)]
    cron_jobs = [cron(ingest_all, minute=set(range(0, 60, max(1, settings.feed_ttl // 60))),
                      run_at_startup=True, unique=True),
                 cron(push_tick, minute=set(range(5, 60, 10)), unique=True)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.worker_concurrency
