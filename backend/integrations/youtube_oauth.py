"""
YouTube OAuth + Live Chat helpers for "Connect YouTube".

Flow
----
1. Dashboard calls GET /api/platforms/youtube/connect (authenticated) and gets a
   Google consent URL whose `state` is an HMAC-signed, expiring blob carrying the
   streamer_id (so the callback can't be replayed or pointed at someone else).
2. Google redirects to YOUTUBE_REDIRECT_URI (the backend callback) with ?code&state.
3. Backend exchanges the code for access + refresh tokens, looks up the channel,
   stores everything encrypted in platform_connections, redirects to the dashboard.
4. ingestion_loop keeps the access token fresh, auto-discovers the active live
   chat each stream (liveBroadcasts.list, 1 quota unit) and polls messages.

Env
---
YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET   Google Cloud OAuth "Web application" client
YOUTUBE_REDIRECT_URI                       e.g. https://kazumee-api.fly.dev/api/platforms/youtube/callback
FRONTEND_URL                               e.g. https://kazumee.vercel.app
OAUTH_STATE_SECRET                         random string (falls back to TOKEN_ENCRYPTION_KEY)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
YT_API = "https://www.googleapis.com/youtube/v3"

# Read-only is all Kazumee needs: find the live broadcast + read its chat.
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.readonly"]

STATE_TTL_SECONDS = 600


class YouTubeAuthError(Exception):
    """Refresh token revoked/expired — the streamer must reconnect."""


def _client_id() -> str:
    return (os.getenv("YOUTUBE_CLIENT_ID") or "").strip()


def _client_secret() -> str:
    return (os.getenv("YOUTUBE_CLIENT_SECRET") or "").strip()


def redirect_uri() -> str:
    return (os.getenv("YOUTUBE_REDIRECT_URI") or "").strip()


def frontend_url() -> str:
    return (os.getenv("FRONTEND_URL") or "https://kazumee.vercel.app").strip().rstrip("/")


def is_configured() -> bool:
    return bool(_client_id() and _client_secret() and redirect_uri())


# --------------------------------------------------------------------------
# Signed OAuth state
# --------------------------------------------------------------------------

def _state_key() -> bytes:
    key = (os.getenv("OAUTH_STATE_SECRET") or os.getenv("TOKEN_ENCRYPTION_KEY") or "").strip()
    if not key:
        raise RuntimeError("OAUTH_STATE_SECRET (or TOKEN_ENCRYPTION_KEY) must be set")
    return key.encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def make_state(streamer_id: int) -> str:
    payload = {"sid": int(streamer_id), "exp": int(time.time()) + STATE_TTL_SECONDS, "n": secrets.token_urlsafe(8)}
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_state_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_state(state: str) -> Optional[int]:
    """Return streamer_id if the state is authentic and unexpired, else None."""
    try:
        body, sig = state.split(".", 1)
        expected = _b64(hmac.new(_state_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, sig):
            return None
        payload = json.loads(_unb64(body))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return int(payload["sid"])
    except Exception:
        return None


# --------------------------------------------------------------------------
# OAuth endpoints
# --------------------------------------------------------------------------

def build_auth_url(streamer_id: int) -> str:
    params = {
        "client_id": _client_id(),
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": " ".join(YOUTUBE_SCOPES),
        "access_type": "offline",          # we need a refresh token
        "prompt": "consent",               # force refresh token even on reconnect
        "include_granted_scopes": "true",
        "state": make_state(streamer_id),
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def _expiry(expires_in: Optional[int]) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=int(expires_in or 3600))


async def exchange_code(code: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": _client_id(),
                "client_secret": _client_secret(),
                "redirect_uri": redirect_uri(),
                "grant_type": "authorization_code",
            },
        )
    if res.status_code >= 300:
        raise RuntimeError(f"Token exchange failed ({res.status_code}): {res.text[:300]}")
    data = res.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_at": _expiry(data.get("expires_in")),
        "scope": data.get("scope", ""),
    }


async def refresh_access_token(refresh_token: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "refresh_token": refresh_token,
                "client_id": _client_id(),
                "client_secret": _client_secret(),
                "grant_type": "refresh_token",
            },
        )
    if res.status_code in (400, 401):
        err = (res.json() if res.headers.get("content-type", "").startswith("application/json") else {}).get("error")
        if err in ("invalid_grant", "unauthorized_client", "invalid_client"):
            raise YouTubeAuthError(err)
    if res.status_code >= 300:
        raise RuntimeError(f"Token refresh failed ({res.status_code}): {res.text[:300]}")
    data = res.json()
    return {"access_token": data["access_token"], "expires_at": _expiry(data.get("expires_in"))}


async def revoke(token: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(GOOGLE_REVOKE_URL, params={"token": token})
    except Exception as e:
        logger.warning(f"[YOUTUBE] revoke failed (ignored): {e}")


# --------------------------------------------------------------------------
# YouTube Data API
# --------------------------------------------------------------------------

async def get_my_channel(access_token: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.get(
            f"{YT_API}/channels",
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if res.status_code >= 300:
        raise RuntimeError(f"channels.list failed ({res.status_code}): {res.text[:300]}")
    items = res.json().get("items", [])
    if not items:
        raise RuntimeError("This Google account has no YouTube channel")
    ch = items[0]
    snippet = ch.get("snippet", {})
    return {
        "channel_id": ch.get("id"),
        "channel_title": snippet.get("title"),
        "thumbnail": ((snippet.get("thumbnails") or {}).get("default") or {}).get("url"),
    }


async def find_active_broadcast(access_token: str) -> Optional[dict]:
    """
    Return {"broadcast_id", "live_chat_id", "title"} for the channel's currently
    live broadcast, or None. liveBroadcasts.list costs 1 quota unit (search.list
    would cost 100).
    """
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.get(
            f"{YT_API}/liveBroadcasts",
            params={"part": "snippet,status", "broadcastStatus": "active", "broadcastType": "all", "maxResults": 5},
            headers={"Authorization": f"Bearer {access_token}"},
        )
    if res.status_code == 401:
        raise YouTubeAuthError("access token rejected")
    if res.status_code >= 300:
        raise RuntimeError(f"liveBroadcasts.list failed ({res.status_code}): {res.text[:300]}")
    for item in res.json().get("items", []):
        snippet = item.get("snippet", {})
        chat_id = snippet.get("liveChatId")
        if chat_id:
            return {"broadcast_id": item.get("id"), "live_chat_id": chat_id, "title": snippet.get("title")}
    return None


async def list_chat_messages(access_token: str, live_chat_id: str, page_token: Optional[str]) -> tuple[int, dict]:
    """Return (http_status, json). 403/404 typically mean the chat has ended."""
    params = {"liveChatId": live_chat_id, "part": "snippet,authorDetails", "maxResults": 2000}
    if page_token:
        params["pageToken"] = page_token
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.get(
            f"{YT_API}/liveChat/messages",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
        )
    try:
        data = res.json()
    except Exception:
        data = {}
    return res.status_code, data
