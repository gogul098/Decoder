import json
from datetime import datetime

import fakeredis
import pytest

from app import push

SUB = {"endpoint": "https://web.push.apple.com/QGx1Zz-abc", "keys": {"p256dh": "B" * 87, "auth": "a" * 22}}


def ist(h, m=0):
    return datetime(2026, 11, 30, h, m, tzinfo=push.IST).timestamp()


@pytest.mark.asyncio
async def test_keys_made_once_and_kept():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    k1 = await push.keys(r); k2 = await push.keys(r)
    assert k1 == k2 and len(k1["public"]) == 87 and "PRIVATE KEY" in k1["private_pem"]


@pytest.mark.asyncio
async def test_only_real_push_services_accepted():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    await push.subscribe(r, SUB, "ta")
    assert json.loads(next(iter((await r.hgetall("push:subs")).values())))["lang"] == "ta"
    for ep in ["https://169.254.169.254/x", "http://web.push.apple.com/x", "https://evil.com/web.push.apple.com",
               "https://web.push.apple.com.evil.com/x"]:
        with pytest.raises(push.BadSubscription):
            await push.subscribe(r, dict(SUB, endpoint=ep), "en")
    with pytest.raises(push.BadSubscription):
        await push.subscribe(r, {"endpoint": SUB["endpoint"]}, "en")


def test_daytime_window():
    assert push.window_open(ist(8, 0)) and push.window_open(ist(22, 30))
    assert not push.window_open(ist(7, 59)) and not push.window_open(ist(23, 0))


@pytest.mark.asyncio
async def test_round_sends_once_per_window_and_drops_dead(monkeypatch):
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    await r.set("feed:tech", json.dumps([{"id": "a" * 12, "title": "Story A"}]))
    await r.set("feed:india", json.dumps([{"id": "b" * 12, "title": "Story B"}]))
    await push.subscribe(r, SUB, "en")
    await push.subscribe(r, dict(SUB, endpoint="https://fcm.googleapis.com/fcm/send/dead"), "en")
    sent = []
    def fake(sub, payload, vapid, subject):
        sent.append(json.loads(payload))
        return "gone" if "dead" in sub["endpoint"] else "ok"
    monkeypatch.setattr(push, "_send_one", fake)
    monkeypatch.setattr(push, "window_open", lambda now=None: True)
    res = await push.run_round(r, None, "https://example.com")
    assert res["sent"] == 1 and res["of"] == 2
    assert sent[0]["url"].startswith("#/s/") and sent[0]["title"].startswith("Decoded · ")
    assert await r.hlen("push:subs") == 1                     # dead subscription removed
    again = await push.run_round(r, None, "https://example.com")
    assert again["reason"] == "not due"                        # nothing more until ~3 hours later
    forced = await push.run_round(r, None, "https://example.com", force=True)
    assert forced["story"] != res["story"]                     # never the same story twice
