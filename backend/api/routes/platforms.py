"""
Platform connections — "Connect YouTube" for streamers.

    GET    /api/platforms                     list this streamer's connections + live state
    GET    /api/platforms/youtube/connect     -> {"url": <Google consent URL>}
    GET    /api/platforms/youtube/callback    Google redirects here (no auth header; uses signed state)
    DELETE /api/platforms/youtube             disconnect + revoke
"""

from __future__ import annotations

import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from backend.api.dependencies import get_current_streamer
from backend.core.crypto import decrypt_token, encrypt_token
from backend.database.models.platform_connection import PlatformConnection
from backend.database.models.streamer import Streamer
from backend.database.session import get_db
from backend.integrations import youtube_oauth as yt

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/platforms", tags=["Platforms"])


def _serialize(conn: PlatformConnection) -> dict:
    meta = conn.meta or {}
    return {
        "platform": conn.platform,
        "connected": True,
        "channel_id": meta.get("channel_id"),
        "channel_title": meta.get("channel_title"),
        "channel_thumbnail": meta.get("channel_thumbnail"),
        "is_live": bool(meta.get("is_live")),
        "broadcast_title": meta.get("broadcast_title") if meta.get("is_live") else None,
        "needs_reauth": bool(meta.get("needs_reauth")),
        "auto_poll": meta.get("auto_poll", True) is not False,
        "last_polled_at": meta.get("last_polled_at"),
        "last_error": meta.get("last_error"),
        "connected_at": conn.created_at.isoformat() if conn.created_at else None,
    }


@router.get("")
async def list_connections(streamer: Streamer = Depends(get_current_streamer), db: Session = Depends(get_db)):
    conns = db.query(PlatformConnection).filter(PlatformConnection.streamer_id == streamer.id).all()
    return {
        "connections": [_serialize(c) for c in conns],
        "youtube_available": yt.is_configured(),
    }


@router.get("/youtube/connect")
async def youtube_connect(streamer: Streamer = Depends(get_current_streamer)):
    if not yt.is_configured():
        raise HTTPException(
            status_code=503,
            detail="YouTube connection isn't configured on the server (YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REDIRECT_URI).",
        )
    return {"url": yt.build_auth_url(streamer.id)}


def _back_to_dashboard(**params) -> RedirectResponse:
    return RedirectResponse(f"{yt.frontend_url()}/settings?{urlencode(params)}", status_code=302)


@router.get("/youtube/callback")
async def youtube_callback(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    if q.get("error"):
        # User clicked "Cancel" on Google's consent screen, etc.
        return _back_to_dashboard(youtube="cancelled")

    streamer_id = yt.read_state(q.get("state") or "")
    if not streamer_id:
        return _back_to_dashboard(youtube="error", reason="expired")

    code = q.get("code")
    if not code:
        return _back_to_dashboard(youtube="error", reason="missing_code")

    streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
    if not streamer:
        return _back_to_dashboard(youtube="error", reason="unknown_streamer")

    try:
        tokens = await yt.exchange_code(code)
        if "youtube" not in (tokens.get("scope") or ""):
            return _back_to_dashboard(youtube="error", reason="scope_denied")
        channel = await yt.get_my_channel(tokens["access_token"])
    except Exception as e:
        logger.error(f"[YOUTUBE CONNECT] streamer {streamer_id}: {e}")
        reason = "no_channel" if "no YouTube channel" in str(e) else "exchange_failed"
        return _back_to_dashboard(youtube="error", reason=reason)

    conn = (
        db.query(PlatformConnection)
        .filter(PlatformConnection.streamer_id == streamer_id, PlatformConnection.platform == "youtube")
        .first()
    )
    if conn is None:
        conn = PlatformConnection(streamer_id=streamer_id, platform="youtube")
        db.add(conn)

    old_refresh = conn.refresh_token
    conn.access_token = encrypt_token(tokens["access_token"])
    # Google only returns a refresh token on first consent; keep the old one otherwise.
    conn.refresh_token = encrypt_token(tokens["refresh_token"]) if tokens.get("refresh_token") else old_refresh
    conn.token_expires_at = tokens["expires_at"]
    conn.meta = {
        "channel_id": channel["channel_id"],
        "channel_title": channel["channel_title"],
        "channel_thumbnail": channel.get("thumbnail"),
        "auto_poll": True,
        "needs_reauth": False,
        "is_live": False,
        "live_chat_id": None,
        "next_page_token": None,
    }
    db.commit()
    logger.info(f"[YOUTUBE CONNECT] streamer {streamer_id} connected channel '{channel['channel_title']}'")
    return _back_to_dashboard(youtube="connected")


@router.delete("/youtube")
async def youtube_disconnect(streamer: Streamer = Depends(get_current_streamer), db: Session = Depends(get_db)):
    conn = (
        db.query(PlatformConnection)
        .filter(PlatformConnection.streamer_id == streamer.id, PlatformConnection.platform == "youtube")
        .first()
    )
    if not conn:
        return {"status": "ok", "disconnected": False}

    for enc in (conn.refresh_token, conn.access_token):
        if enc:
            try:
                await yt.revoke(decrypt_token(enc))
                break
            except Exception:
                continue

    db.delete(conn)
    db.commit()
    logger.info(f"[YOUTUBE CONNECT] streamer {streamer.id} disconnected YouTube")
    return {"status": "ok", "disconnected": True}
