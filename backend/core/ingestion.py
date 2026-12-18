import asyncio
import os
from datetime import datetime, timedelta, timezone
import httpx
import logging
from collections import defaultdict
from sqlalchemy import func

from backend.database.session import SessionLocal
from backend.database.models.platform_connection import PlatformConnection
from backend.database.models.stream_event import StreamEvent
from backend.core.event_store import insert_stream_event
from backend.core.crypto import decrypt_token, encrypt_token

logger = logging.getLogger(__name__)

YOUTUBE_POLL_INTERVAL = int(os.getenv("YOUTUBE_POLL_INTERVAL", "15"))
# While NOT live, how often to check whether a broadcast has started (1 quota unit per check).
YOUTUBE_DISCOVERY_INTERVAL = int(os.getenv("YOUTUBE_DISCOVERY_INTERVAL", "60"))
CHAT_POLLER_INTERVAL = int(os.getenv("CHAT_POLLER_INTERVAL", "2"))  # Poll stream_events every 2s
CHAT_POLLER_BATCH = int(os.getenv("CHAT_POLLER_BATCH", "5000"))

# Global high-water mark: highest stream_events.id already fed to the detector.
# Only rows above it are ever read (previously the whole table was loaded every 2s).
_chat_poller_last_id: dict[int, int] = {}   # per-streamer marker, kept for logs/diagnostics
_chat_poller_global_last_id: int = 0
_chat_poller_initialized = False


async def _initialize_chat_poller_markers() -> None:
	"""
	Skip pre-existing backlog on startup: start the high-water mark at the
	current MAX(stream_events.id) so only messages arriving after boot are fed
	to the detector (prevents junk moments from stale chat on every redeploy).
	"""
	global _chat_poller_global_last_id, _chat_poller_initialized
	if _chat_poller_initialized:
		return

	db = SessionLocal()
	try:
		max_id = db.query(func.max(StreamEvent.id)).scalar() or 0
		_chat_poller_global_last_id = int(max_id)
		_chat_poller_initialized = True
		logger.info(f"[CHAT→POLLER] Cold-start backlog skip enabled (starting after id {max_id})")
	finally:
		db.close()


# ==========================================================================
# YOUTUBE — token refresh, live-chat auto-discovery, message polling
# ==========================================================================

def _save_conn(conn_id: int, *, meta_updates: dict | None = None, **fields) -> None:
	db = SessionLocal()
	try:
		fresh = db.query(PlatformConnection).filter(PlatformConnection.id == conn_id).first()
		if not fresh:
			return
		for k, v in fields.items():
			setattr(fresh, k, v)
		if meta_updates is not None:
			fresh.meta = {**(fresh.meta or {}), **meta_updates}
		db.commit()
	finally:
		db.close()


def _aware(dt):
	if dt is None:
		return None
	return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _youtube_access_token(conn: PlatformConnection) -> str | None:
	"""Return a valid access token, refreshing it if it expires within 5 minutes."""
	from backend.integrations import youtube_oauth as yt

	meta = conn.meta or {}
	if meta.get("needs_reauth"):
		return None

	expires_at = _aware(conn.token_expires_at)
	needs_refresh = expires_at is None or expires_at - datetime.now(timezone.utc) < timedelta(minutes=5)
	if not needs_refresh:
		return decrypt_token(conn.access_token)

	if not conn.refresh_token:
		# Legacy manually-inserted row (no refresh token): use it until it fails.
		return decrypt_token(conn.access_token) if conn.access_token else None

	try:
		fresh = await yt.refresh_access_token(decrypt_token(conn.refresh_token))
	except yt.YouTubeAuthError as e:
		logger.warning(f"[YOUTUBE] Streamer {conn.streamer_id}: refresh token rejected ({e}) — needs reconnect")
		_save_conn(conn.id, meta_updates={"needs_reauth": True, "live_chat_id": None, "next_page_token": None})
		return None

	_save_conn(conn.id, access_token=encrypt_token(fresh["access_token"]), token_expires_at=fresh["expires_at"])
	logger.info(f"[YOUTUBE] Streamer {conn.streamer_id}: access token refreshed")
	return fresh["access_token"]


def _agent_online(streamer_id: int) -> bool:
	try:
		from backend.api.routes.agent import connected_agents
		return int(streamer_id) in connected_agents
	except Exception:
		return True  # never block ingestion on a registry import problem


async def poll_youtube_once(conn: PlatformConnection) -> None:
	from backend.integrations import youtube_oauth as yt

	meta = conn.meta or {}
	if meta.get("auto_poll") is False:
		return

	now = datetime.now(timezone.utc)
	next_poll_after = meta.get("next_poll_after")
	if next_poll_after:
		try:
			if datetime.fromisoformat(next_poll_after) > now:
				return
		except ValueError:
			pass

	# Quota guard: clips can only be captured by the streamer's agent, so don't
	# spend YouTube quota (1 unit per live check, 5 per chat read) while it's offline.
	if not _agent_online(conn.streamer_id):
		if meta.get("live_chat_id") and not meta.get("skip_backlog"):
			# Paused mid-stream: when the agent returns, skip chat that piled up meanwhile
			_save_conn(conn.id, meta_updates={"skip_backlog": True, "agent_paused_at": now.isoformat()})
		return

	token = await _youtube_access_token(conn)
	if not token:
		return

	live_chat_id = meta.get("live_chat_id")

	# ---- Not live (or chat ended): discover the active broadcast ----------
	if not live_chat_id:
		last_discovery = meta.get("last_discovery_at")
		if last_discovery:
			try:
				if (now - datetime.fromisoformat(last_discovery)).total_seconds() < YOUTUBE_DISCOVERY_INTERVAL:
					return
			except ValueError:
				pass
		try:
			broadcast = await yt.find_active_broadcast(token)
		except yt.YouTubeAuthError:
			_save_conn(conn.id, token_expires_at=None)  # force refresh next tick
			return
		updates = {"last_discovery_at": now.isoformat()}
		if not broadcast:
			updates["is_live"] = False
			_save_conn(conn.id, meta_updates=updates)
			return

		# New stream: fresh detector baseline + skip the chat's history page.
		from backend.core.moment_detector import get_detector
		get_detector().forget(conn.streamer_id)
		updates.update({
			"is_live": True,
			"live_chat_id": broadcast["live_chat_id"],
			"broadcast_id": broadcast["broadcast_id"],
			"broadcast_title": broadcast.get("title"),
			"live_started_seen_at": now.isoformat(),
			"next_page_token": None,
			"skip_backlog": True,
		})
		_save_conn(conn.id, meta_updates=updates)
		logger.info(f"[YOUTUBE] Streamer {conn.streamer_id}: LIVE detected — '{broadcast.get('title')}' chat={broadcast['live_chat_id'][:12]}…")
		meta = {**meta, **updates}
		live_chat_id = broadcast["live_chat_id"]

	# ---- Live: pull new chat messages --------------------------------------
	status, data = await yt.list_chat_messages(token, live_chat_id, meta.get("next_page_token"))

	if status == 401:
		_save_conn(conn.id, token_expires_at=None)
		return
	if status in (403, 404):
		reason = ""
		try:
			reason = data.get("error", {}).get("errors", [{}])[0].get("reason", "")
		except Exception:
			pass
		if reason in ("quotaExceeded", "rateLimitExceeded"):
			logger.warning(f"[YOUTUBE] Streamer {conn.streamer_id}: API quota/rate limit hit ({reason}); backing off 5 min")
			_save_conn(conn.id, meta_updates={"next_poll_after": (now + timedelta(minutes=5)).isoformat(), "last_error": reason})
			return
		logger.info(f"[YOUTUBE] Streamer {conn.streamer_id}: chat ended ({reason or status}) — back to discovery")
		_save_conn(conn.id, meta_updates={"live_chat_id": None, "next_page_token": None, "is_live": False, "last_error": None})
		return
	if status >= 300:
		logger.warning(f"[YOUTUBE] Streamer {conn.streamer_id}: liveChat/messages {status}")
		return

	items = data.get("items", [])
	skip_backlog = bool(meta.get("skip_backlog"))
	inserted = 0

	if not skip_backlog and items:
		db = SessionLocal()
		try:
			for item in items:
				snippet = item.get("snippet", {})
				author = item.get("authorDetails", {})
				if insert_stream_event(
					db,
					streamer_id=conn.streamer_id,
					platform="youtube",
					event_type="chat_message",
					event_id=item.get("id"),
					user_id=author.get("channelId"),
					username=author.get("displayName"),
					message=snippet.get("displayMessage"),
					payload={"id": item.get("id"), "publishedAt": snippet.get("publishedAt")},
				):
					inserted += 1
			db.commit()
		finally:
			db.close()

	interval_ms = int(data.get("pollingIntervalMillis") or 0)
	updates = {
		"next_page_token": data.get("nextPageToken"),
		"last_polled_at": now.isoformat(),
		"skip_backlog": False,
		"last_error": None,
	}
	if interval_ms / 1000 > YOUTUBE_POLL_INTERVAL:
		updates["next_poll_after"] = (now + timedelta(milliseconds=interval_ms)).isoformat()
	else:
		updates["next_poll_after"] = None
	_save_conn(conn.id, meta_updates=updates)

	if skip_backlog:
		logger.info(f"[YOUTUBE] Streamer {conn.streamer_id}: skipped {len(items)} pre-existing chat messages")
	elif inserted:
		logger.info(f"[YOUTUBE] Streamer {conn.streamer_id}: stored {inserted} chat messages")


async def auto_subscribe_twitch(conn: PlatformConnection) -> None:
    meta = conn.meta or {}
    if meta.get("auto_subscribe") is False:
        return
    if meta.get("eventsub_subscribed"):
        return
    broadcaster_id = meta.get("broadcaster_id")
    webhook_url = meta.get("webhook_url") or os.getenv("TWITCH_WEBHOOK_URL")
    if not broadcaster_id or not webhook_url:
        return

    client_id = os.getenv("TWITCH_CLIENT_ID")
    secret = os.getenv("TWITCH_WEBHOOK_SECRET") or ""
    if not client_id:
        return

    headers = {
        "Authorization": f"Bearer {decrypt_token(conn.access_token)}",
        "Client-Id": client_id,
        "Content-Type": "application/json",
    }
    body = {
        "type": "channel.chat.message",
        "version": "1",
        "condition": {"broadcaster_user_id": broadcaster_id, "user_id": broadcaster_id},
        "transport": {"method": "webhook", "callback": f"{webhook_url}?streamer_id={conn.streamer_id}", "secret": secret},
    }
    async with httpx.AsyncClient() as client:
        res = await client.post(
            "https://api.twitch.tv/helix/eventsub/subscriptions",
            json=body,
            headers=headers,
        )
    if res.status_code >= 300:
        return

    db = SessionLocal()
    try:
        fresh = db.query(PlatformConnection).filter(PlatformConnection.id == conn.id).first()
        if fresh:
            fresh.meta = {**(fresh.meta or {}), "eventsub_subscribed": True, "eventsub_subscribed_at": datetime.utcnow().isoformat()}
            db.commit()
    finally:
        db.close()


async def poll_chat_events(stop_event: asyncio.Event) -> None:
	"""
	Background task: feed NEW chat_message rows from stream_events to the detector.
	Runs every CHAT_POLLER_INTERVAL seconds and only reads rows above a global
	high-water mark, so cost is proportional to new chat, not table size.
	"""
	global _chat_poller_global_last_id

	await _initialize_chat_poller_markers()

	while not stop_event.is_set():
		try:
			db = SessionLocal()
			try:
				new_rows = (
					db.query(StreamEvent.id, StreamEvent.streamer_id, StreamEvent.platform, StreamEvent.message)
					.filter(StreamEvent.id > _chat_poller_global_last_id, StreamEvent.event_type == "chat_message")
					.order_by(StreamEvent.id.asc())
					.limit(CHAT_POLLER_BATCH)
					.all()
				)
				# Advance past non-chat rows too, so they're never rescanned.
				newest_any = db.query(func.max(StreamEvent.id)).scalar() or _chat_poller_global_last_id
			finally:
				db.close()

			if new_rows:
				from backend.core.moment_detector import get_detector
				detector = get_detector()
				by_streamer: dict[int, list] = defaultdict(list)
				for row in new_rows:
					by_streamer[row.streamer_id].append(row)

				for streamer_id, rows in by_streamer.items():
					before = _chat_poller_last_id.get(streamer_id)
					for row in rows:
						detector.add_chat_message(streamer_id=row.streamer_id, source=row.platform, message=row.message or "")
						_chat_poller_last_id[streamer_id] = row.id
					logger.info(f"[CHAT→POLLER] Streamer {streamer_id}: last_id={before}, found {len(rows)} new rows (marker now={_chat_poller_last_id[streamer_id]})")
					logger.info(f"[CHAT→DETECTOR] Streamer {streamer_id}: fed {len(rows)} messages")

				_chat_poller_global_last_id = new_rows[-1].id
				# If we hit the batch cap, loop again immediately to drain.
				if len(new_rows) >= CHAT_POLLER_BATCH:
					continue
			else:
				_chat_poller_global_last_id = max(_chat_poller_global_last_id, int(newest_any))

		except Exception as e:
			logger.error(f"[CHAT→DETECTOR] Poller error: {e}")

		await asyncio.sleep(CHAT_POLLER_INTERVAL)


async def ingestion_loop(stop_event: asyncio.Event) -> None:
	while not stop_event.is_set():
		db = SessionLocal()
		try:
			youtube_conns = db.query(PlatformConnection).filter(PlatformConnection.platform == "youtube").all()
			twitch_conns = db.query(PlatformConnection).filter(PlatformConnection.platform == "twitch").all()
		finally:
			db.close()

		for conn in youtube_conns:
			try:
				await poll_youtube_once(conn)
			except Exception as e:
				logger.error(f"[YOUTUBE] Streamer {conn.streamer_id}: poll error: {e}")

		for conn in twitch_conns:
			try:
				await auto_subscribe_twitch(conn)
			except Exception as e:
				logger.error(f"[TWITCH] Streamer {conn.streamer_id}: subscribe error: {e}")

		await asyncio.sleep(YOUTUBE_POLL_INTERVAL)
