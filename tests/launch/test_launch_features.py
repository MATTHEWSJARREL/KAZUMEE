import asyncio
import hashlib
import hmac
import io
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from backend.core import plans
from backend.core.crypto import decrypt_token, encrypt_token
from backend.database.models.clip import Clip
from backend.database.models.platform_connection import PlatformConnection
from backend.database.models.stream_event import StreamEvent
from backend.database.models.streamer import Streamer
from backend.database.session import SessionLocal
from backend.integrations import youtube_oauth as yt


def _db():
    return SessionLocal()


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

class TestPlans:
    def test_three_tiers_with_prices(self):
        p = plans.get_plans()
        assert [p["free"].price_usd, p["creator"].price_usd, p["pro"].price_usd] == [0, 9, 19]
        assert p["pro"].unlimited

    def test_expired_subscription_falls_back_to_free(self):
        s = Streamer(subscription_tier="pro", subscription_status="expired")
        assert plans.effective_tier(s) == "free"
        s.subscription_status = "cancelled"  # cancelled = still active until ends_at
        assert plans.effective_tier(s) == "pro"
        s.subscription_tier = "nonsense"
        assert plans.effective_tier(s) == "free"

    def test_variant_mapping(self):
        assert plans.variant_to_tier(111) == "creator"
        assert plans.variant_to_tier("222") == "pro"
        assert plans.variant_to_tier(999) is None


# ---------------------------------------------------------------------------
# Billing
# ---------------------------------------------------------------------------

def _sign(body: bytes) -> str:
    return hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()


def _sub_event(name, streamer_id, *, status="active", variant=111, sub_id="sub_1", cancelled=False):
    return {
        "meta": {"event_name": name, "custom_data": {"streamer_id": str(streamer_id)}},
        "data": {
            "type": "subscriptions",
            "id": sub_id,
            "attributes": {
                "status": status,
                "variant_id": variant,
                "customer_id": 555,
                "cancelled": cancelled,
                "renews_at": "2027-01-16T10:00:00.000000Z",
                "ends_at": None,
                "urls": {"customer_portal": "https://kazumee.lemonsqueezy.com/billing?x=1"},
            },
        },
    }


class TestBilling:
    def test_overview_defaults_to_free(self, client, streamer):
        res = client.get("/api/billing", headers=streamer["headers"])
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["current_tier"] == "free"
        assert body["usage"]["clips_used"] == 0
        assert {p["tier"] for p in body["plans"]} == {"free", "creator", "pro"}

    def test_billing_requires_auth(self, client):
        assert client.get("/api/billing").status_code in (401, 403)

    def test_webhook_rejects_bad_signature(self, client, streamer):
        body = json.dumps(_sub_event("subscription_created", streamer["streamer_id"])).encode()
        res = client.post("/api/billing/webhook", content=body, headers={"X-Signature": "nope"})
        assert res.status_code == 401

    def test_full_subscription_lifecycle(self, client, streamer):
        sid = streamer["streamer_id"]

        def send(evt):
            raw = json.dumps(evt).encode()
            r = client.post("/api/billing/webhook", content=raw, headers={"X-Signature": _sign(raw), "Content-Type": "application/json"})
            assert r.status_code == 200, r.text
            return r.json()

        assert send(_sub_event("subscription_created", sid, sub_id=f"sub_{sid}"))["streamer_id"] == sid
        body = client.get("/api/billing", headers=streamer["headers"]).json()
        assert body["current_tier"] == "creator"
        assert body["subscription"]["portal_url"].startswith("https://")
        assert body["usage"]["plan"]["monthly_clips"] == 300

        # Upgrade to Pro (found by subscription id even without custom data)
        evt = _sub_event("subscription_updated", sid, variant=222, sub_id=f"sub_{sid}")
        evt["meta"]["custom_data"] = {}
        send(evt)
        assert client.get("/api/billing", headers=streamer["headers"]).json()["current_tier"] == "pro"

        # Cancel → keeps access until period end
        send(_sub_event("subscription_cancelled", sid, variant=222, status="cancelled", cancelled=True, sub_id=f"sub_{sid}"))
        body = client.get("/api/billing", headers=streamer["headers"]).json()
        assert body["current_tier"] == "pro" and body["subscription"]["will_cancel"] is True

        # Expire → free
        send(_sub_event("subscription_expired", sid, variant=222, status="expired", sub_id=f"sub_{sid}"))
        assert client.get("/api/billing", headers=streamer["headers"]).json()["current_tier"] == "free"

    def test_checkout_creates_hosted_checkout(self, client, streamer, monkeypatch):
        captured = {}

        class FakeResp:
            status_code = 201

            def json(self):
                return {"data": {"attributes": {"url": "https://kazumee.lemonsqueezy.com/checkout/custom/abc"}}}

        class FakeClient:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def post(self, url, json=None, headers=None):
                captured["url"], captured["json"] = url, json
                return FakeResp()

        import backend.api.routes.billing as billing
        monkeypatch.setattr(billing.httpx, "AsyncClient", FakeClient)
        res = client.post("/api/billing/checkout", json={"tier": "pro"}, headers=streamer["headers"])
        assert res.status_code == 200, res.text
        assert res.json() == {"url": "https://kazumee.lemonsqueezy.com/checkout/custom/abc", "kind": "checkout"}
        attrs = captured["json"]["data"]["attributes"]
        assert attrs["checkout_data"]["custom"]["streamer_id"] == str(streamer["streamer_id"])
        assert attrs["checkout_data"]["email"] == streamer["email"]
        assert captured["json"]["data"]["relationships"]["variant"]["data"]["id"] == "222"

    def test_checkout_rejects_unknown_tier(self, client, streamer):
        assert client.post("/api/billing/checkout", json={"tier": "free"}, headers=streamer["headers"]).status_code == 400


# ---------------------------------------------------------------------------
# YouTube connect
# ---------------------------------------------------------------------------

class TestYouTubeConnect:
    def test_state_roundtrip_and_tamper(self):
        st = yt.make_state(42)
        assert yt.read_state(st) == 42
        body, sig = st.split(".")
        assert yt.read_state(body + "." + sig[:-2] + "xx") is None
        assert yt.read_state("garbage") is None

    def test_connect_returns_google_url(self, client, streamer):
        res = client.get("/api/platforms/youtube/connect", headers=streamer["headers"])
        assert res.status_code == 200, res.text
        url = urlparse(res.json()["url"])
        q = parse_qs(url.query)
        assert url.netloc == "accounts.google.com"
        assert q["access_type"] == ["offline"]
        assert "youtube.readonly" in q["scope"][0]
        assert yt.read_state(q["state"][0]) == streamer["streamer_id"]

    def test_callback_with_bad_state_redirects_with_error(self, client):
        res = client.get("/api/platforms/youtube/callback?code=x&state=forged", follow_redirects=False)
        assert res.status_code == 302
        assert "youtube=error" in res.headers["location"]

    def test_callback_user_cancelled(self, client):
        res = client.get("/api/platforms/youtube/callback?error=access_denied", follow_redirects=False)
        assert "youtube=cancelled" in res.headers["location"]

    def test_full_connect_and_disconnect(self, client, streamer, monkeypatch):
        async def fake_exchange(code):
            assert code == "good-code"
            return {"access_token": "ya29.ACCESS", "refresh_token": "1//REFRESH",
                    "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
                    "scope": "https://www.googleapis.com/auth/youtube.readonly"}

        async def fake_channel(token):
            return {"channel_id": "UC123", "channel_title": "Jarrel Plays", "thumbnail": None}

        revoked = []

        async def fake_revoke(token):
            revoked.append(token)

        monkeypatch.setattr(yt, "exchange_code", fake_exchange)
        monkeypatch.setattr(yt, "get_my_channel", fake_channel)
        monkeypatch.setattr(yt, "revoke", fake_revoke)

        state = yt.make_state(streamer["streamer_id"])
        res = client.get(f"/api/platforms/youtube/callback?code=good-code&state={state}", follow_redirects=False)
        assert res.status_code == 302 and "youtube=connected" in res.headers["location"]

        db = _db()
        try:
            conn = db.query(PlatformConnection).filter_by(streamer_id=streamer["streamer_id"], platform="youtube").one()
            assert conn.access_token != "ya29.ACCESS"  # encrypted at rest
            assert decrypt_token(conn.access_token) == "ya29.ACCESS"
            assert decrypt_token(conn.refresh_token) == "1//REFRESH"
            assert conn.meta["auto_poll"] is True
        finally:
            db.close()

        listing = client.get("/api/platforms", headers=streamer["headers"]).json()
        yt_conn = [c for c in listing["connections"] if c["platform"] == "youtube"][0]
        assert yt_conn["channel_title"] == "Jarrel Plays" and yt_conn["is_live"] is False

        assert client.delete("/api/platforms/youtube", headers=streamer["headers"]).json()["disconnected"] is True
        assert revoked == ["1//REFRESH"]
        assert client.get("/api/platforms", headers=streamer["headers"]).json()["connections"] == []

    def test_other_streamer_cannot_see_connection(self, client, streamer, other_streamer):
        db = _db()
        try:
            db.add(PlatformConnection(streamer_id=streamer["streamer_id"], platform="youtube",
                                      access_token=encrypt_token("t"), meta={"channel_title": "Mine"}))
            db.commit()
        finally:
            db.close()
        assert client.get("/api/platforms", headers=other_streamer["headers"]).json()["connections"] == []


# ---------------------------------------------------------------------------
# YouTube ingestion: refresh, discovery, backlog skip, chat end
# ---------------------------------------------------------------------------

def _make_conn(streamer_id, *, expires_in_min=60, meta=None, refresh=True):
    db = _db()
    try:
        conn = PlatformConnection(
            streamer_id=streamer_id, platform="youtube",
            access_token=encrypt_token("ya29.OLD"),
            refresh_token=encrypt_token("1//R") if refresh else None,
            token_expires_at=datetime.now(timezone.utc) + timedelta(minutes=expires_in_min),
            meta={"auto_poll": True, **(meta or {})},
        )
        db.add(conn)
        db.commit()
        db.refresh(conn)
        return conn.id
    finally:
        db.close()


def _load(conn_id):
    db = _db()
    try:
        return db.query(PlatformConnection).get(conn_id)
    finally:
        db.close()


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


@pytest.fixture
def agent_online(monkeypatch):
    from backend.core import ingestion
    monkeypatch.setattr(ingestion, "_agent_online", lambda sid: True)


@pytest.mark.usefixtures("agent_online")
class TestYouTubeIngestion:
    def test_discovery_then_backlog_skip_then_store(self, streamer, monkeypatch):
        from backend.core import ingestion
        sid = streamer["streamer_id"]
        conn_id = _make_conn(sid)

        async def fake_find(token):
            return {"broadcast_id": "b1", "live_chat_id": "CHAT1", "title": "Ranked grind"}

        pages = iter([
            (200, {"items": [{"id": "old1", "snippet": {"displayMessage": "hi"}, "authorDetails": {}}], "nextPageToken": "P1", "pollingIntervalMillis": 1000}),
            (200, {"items": [{"id": f"m{i}", "snippet": {"displayMessage": "W"}, "authorDetails": {"displayName": "v"}} for i in range(3)], "nextPageToken": "P2"}),
            (403, {"error": {"errors": [{"reason": "liveChatEnded"}]}}),
        ])

        async def fake_list(token, chat_id, page_token):
            assert chat_id == "CHAT1"
            return next(pages)

        monkeypatch.setattr(yt, "find_active_broadcast", fake_find)
        monkeypatch.setattr(yt, "list_chat_messages", fake_list)

        _run(ingestion.poll_youtube_once(_load(conn_id)))
        meta = _load(conn_id).meta
        assert meta["is_live"] is True and meta["live_chat_id"] == "CHAT1"
        assert meta["next_page_token"] == "P1" and meta["skip_backlog"] is False

        db = _db()
        try:
            assert db.query(StreamEvent).filter_by(streamer_id=sid, platform="youtube").count() == 0  # backlog skipped
        finally:
            db.close()

        _run(ingestion.poll_youtube_once(_load(conn_id)))
        db = _db()
        try:
            assert db.query(StreamEvent).filter_by(streamer_id=sid, platform="youtube", event_type="chat_message").count() == 3
        finally:
            db.close()

        _run(ingestion.poll_youtube_once(_load(conn_id)))
        meta = _load(conn_id).meta
        assert meta["live_chat_id"] is None and meta["is_live"] is False

    def test_not_live_records_discovery_and_throttles(self, streamer, monkeypatch):
        from backend.core import ingestion
        conn_id = _make_conn(streamer["streamer_id"])
        calls = []

        async def fake_find(token):
            calls.append(1)
            return None

        monkeypatch.setattr(yt, "find_active_broadcast", fake_find)
        _run(ingestion.poll_youtube_once(_load(conn_id)))
        _run(ingestion.poll_youtube_once(_load(conn_id)))  # within 60s → throttled
        assert len(calls) == 1
        assert _load(conn_id).meta["is_live"] is False

    def test_expiring_token_is_refreshed(self, streamer, monkeypatch):
        from backend.core import ingestion
        conn_id = _make_conn(streamer["streamer_id"], expires_in_min=1)

        async def fake_refresh(rt):
            assert rt == "1//R"
            return {"access_token": "ya29.NEW", "expires_at": datetime.now(timezone.utc) + timedelta(hours=1)}

        seen = []

        async def fake_find(token):
            seen.append(token)
            return None

        monkeypatch.setattr(yt, "refresh_access_token", fake_refresh)
        monkeypatch.setattr(yt, "find_active_broadcast", fake_find)
        _run(ingestion.poll_youtube_once(_load(conn_id)))
        assert seen == ["ya29.NEW"]
        assert decrypt_token(_load(conn_id).access_token) == "ya29.NEW"

    def test_revoked_refresh_token_flags_reauth(self, client, streamer, monkeypatch):
        from backend.core import ingestion
        conn_id = _make_conn(streamer["streamer_id"], expires_in_min=-5)

        async def fake_refresh(rt):
            raise yt.YouTubeAuthError("invalid_grant")

        monkeypatch.setattr(yt, "refresh_access_token", fake_refresh)
        _run(ingestion.poll_youtube_once(_load(conn_id)))
        assert _load(conn_id).meta["needs_reauth"] is True
        listing = client.get("/api/platforms", headers=streamer["headers"]).json()
        assert listing["connections"][0]["needs_reauth"] is True

    def test_quota_exceeded_backs_off(self, streamer, monkeypatch):
        from backend.core import ingestion
        conn_id = _make_conn(streamer["streamer_id"], meta={"live_chat_id": "C", "is_live": True})

        async def fake_list(token, chat_id, page_token):
            return 403, {"error": {"errors": [{"reason": "quotaExceeded"}]}}

        monkeypatch.setattr(yt, "list_chat_messages", fake_list)
        _run(ingestion.poll_youtube_once(_load(conn_id)))
        meta = _load(conn_id).meta
        assert meta["live_chat_id"] == "C"  # still live, just backing off
        assert meta["last_error"] == "quotaExceeded" and meta["next_poll_after"]


# ---------------------------------------------------------------------------
# Per-streamer moment detection
# ---------------------------------------------------------------------------

class TestPerStreamerDetector:
    def test_streamers_have_isolated_state_and_cooldowns(self):
        from backend.core.moment_detector import MomentDetectorRegistry
        reg = MomentDetectorRegistry()
        fired = []
        reg.on_moment_detected(lambda m: fired.append(m.streamer_id))
        a, b = reg.for_streamer(1), reg.for_streamer(2)
        assert a is not b and a._callbacks is reg._callbacks

        # Force A into its 30s cooldown; B must be unaffected.
        a.last_moment_time = __import__("time").time()
        assert b.last_moment_time == 0.0

        reg.set_sensitivity(0.95, streamer_id=1)
        assert a.sensitivity == 0.95 and b.sensitivity != 0.95

    def test_moment_carries_correct_streamer(self):
        from backend.core.moment_detector import MomentDetectorRegistry
        reg = MomentDetectorRegistry()
        fired = []
        reg.on_moment_detected(lambda m: fired.append(m.streamer_id))
        det = reg.for_streamer(77)
        det.start_time -= 120  # past cold start
        det.hype_threshold = 0.0  # anything fires
        reg.add_chat_message(77, "youtube", "clip it W W W")
        assert fired == [77]
        # Streamer 78's chat never reaches 77's detector
        reg.add_chat_message(78, "youtube", "hello")
        assert 78 in reg._detectors and reg.for_streamer(77).message_history[-1]["message"] == "clip it w w w"


# ---------------------------------------------------------------------------
# Security: authed + scoped live socket, locked test endpoint
# ---------------------------------------------------------------------------

class TestLiveSocketAndSecurity:
    def test_unauthenticated_socket_is_rejected(self, client):
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/moments/ws/updates") as ws:
                ws.receive_text()

    def test_clip_events_only_reach_owner(self, client, streamer, other_streamer):
        from backend.api.routes.moment_detection import push_to_streamer
        with client.websocket_connect(f"/api/moments/ws/updates?token={streamer['token']}") as mine, \
             client.websocket_connect(f"/api/moments/ws/updates?token={other_streamer['token']}") as theirs:
            assert json.loads(mine.receive_text())["streamer_id"] == streamer["streamer_id"]
            json.loads(theirs.receive_text())
            sent = mine.portal.call(push_to_streamer, streamer["streamer_id"], "clip_created", {"id": 1})
            assert sent == 1
            msg = json.loads(mine.receive_text())
            assert msg == {"type": "clip_created", "data": {"id": 1}}

    def test_test_moment_requires_auth(self, client):
        assert client.post("/api/moments/test?streamer_id=1").status_code == 401

    def test_reset_requires_auth(self, client):
        assert client.post("/api/moments/reset").status_code == 401


# ---------------------------------------------------------------------------
# Quota enforcement on ingest
# ---------------------------------------------------------------------------

class TestQuota:
    def test_free_plan_limit_blocks_ingest_and_clip_now(self, client, streamer):
        from backend.core.auth import create_agent_token
        sid = streamer["streamer_id"]
        from backend.api.routes.clips import _resolve_stream_session_id
        db = _db()
        try:
            session_id = _resolve_stream_session_id(db, sid)
            assert _resolve_stream_session_id(db, sid) == session_id  # reused, not duplicated
            for i in range(2):  # PLAN_FREE_MONTHLY_CLIPS=2 in tests
                db.add(Clip(streamer_id=sid, stream_session_id=session_id, title=f"c{i}", status="pending", file_path=f"/tmp/c{i}.mp4", requested_by_type="ai", requested_by_name="Kazumee Agent"))
            db.commit()
        finally:
            db.close()

        usage = client.get("/api/billing", headers=streamer["headers"]).json()["usage"]
        assert usage["limit_reached"] is True and usage["clips_remaining"] == 0

        agent_token = create_agent_token(sid)
        res = client.post(
            "/api/clips/ingest",
            headers={"Authorization": f"Bearer {agent_token}"},
            data={"ts": "1.0", "source": "auto"},
            files={"clip": ("c.mp4", io.BytesIO(b"\x00" * 64), "video/mp4")},
        )
        assert res.status_code == 402, res.text
        assert res.json()["detail"]["code"] == "CLIP_LIMIT_REACHED"

        res = client.post("/api/moments/capture", headers=streamer["headers"])
        assert res.status_code == 402


# ---------------------------------------------------------------------------
# Real ingest: transcode, duration, own stream session, live push to dashboard
# ---------------------------------------------------------------------------

@pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="ffmpeg not installed")
class TestIngestHappyPath:
    def test_agent_upload_lands_and_pushes_live(self, client, streamer, tmp_path, monkeypatch):
        import subprocess
        import backend.api.routes.clips as clips_mod
        from backend.core.auth import create_agent_token

        monkeypatch.setattr(clips_mod, "BASE_CLIPS_DIR", str(tmp_path))
        src = tmp_path / "obs_replay.mkv"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3", "-c:v", "libx264", "-preset", "ultrafast",
             "-c:a", "aac", str(src)],
            check=True,
        )
        sid = streamer["streamer_id"]
        agent_token = create_agent_token(sid)

        with client.websocket_connect(f"/api/moments/ws/updates?token={streamer['token']}") as ws:
            json.loads(ws.receive_text())  # connection_established
            with open(src, "rb") as f:
                res = client.post(
                    "/api/clips/ingest",
                    headers={"Authorization": f"Bearer {agent_token}"},
                    data={"ts": "1.0", "source": "auto"},
                    files={"clip": ("replay.mkv", f, "video/x-matroska")},
                )
            assert res.status_code == 200, res.text
            clip_id = res.json()["id"]
            pushed = json.loads(ws.receive_text())

        assert pushed["type"] == "clip_created" and pushed["data"]["id"] == clip_id
        assert 2.5 <= pushed["data"]["duration_seconds"] <= 3.5

        db = _db()
        try:
            clip = db.query(Clip).get(clip_id)
            from backend.database.models.stream_session import StreamSession
            assert db.query(StreamSession).get(clip.stream_session_id).streamer_id == sid
            assert clip.thumbnail_path and __import__("os").path.exists(clip.thumbnail_path)
        finally:
            db.close()

        listing = client.get("/api/clips/", headers=streamer["headers"]).json()
        ids = [c["id"] for c in listing.get("clips", [])]
        assert clip_id in ids


class TestQuotaGuard:
    def test_no_youtube_calls_while_agent_offline(self, streamer, monkeypatch):
        from backend.core import ingestion
        monkeypatch.setattr(ingestion, "_agent_online", lambda sid: False)
        conn_id = _make_conn(streamer["streamer_id"], meta={"live_chat_id": "C", "is_live": True})

        async def boom(*a, **k):
            raise AssertionError("YouTube API must not be called while the agent is offline")

        monkeypatch.setattr(yt, "find_active_broadcast", boom)
        monkeypatch.setattr(yt, "list_chat_messages", boom)
        _run(ingestion.poll_youtube_once(_load(conn_id)))
        assert _load(conn_id).meta["skip_backlog"] is True  # resume without replaying piled-up chat
