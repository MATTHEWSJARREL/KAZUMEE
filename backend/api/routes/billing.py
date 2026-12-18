"""
Billing — Lemon Squeezy (Merchant of Record; pays out directly to a Kenyan bank).

    GET  /api/billing            plans, current plan, this month's usage, portal link
    POST /api/billing/checkout   {"tier": "creator"|"pro"} -> {"url": hosted checkout}
    POST /api/billing/webhook    Lemon Squeezy subscription events (HMAC-signed)

Env
---
LEMONSQUEEZY_API_KEY            API key (Settings → API)
LEMONSQUEEZY_STORE_ID           numeric store id
LEMONSQUEEZY_VARIANT_CREATOR    variant id of the $9/mo product
LEMONSQUEEZY_VARIANT_PRO        variant id of the $19/mo product
LEMONSQUEEZY_WEBHOOK_SECRET     signing secret set on the webhook
FRONTEND_URL                    where checkout returns to
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.api.dependencies import get_current_streamer
from backend.core.plans import effective_tier, get_plans, tier_to_variant, usage_summary, variant_to_tier
from backend.database.models.streamer import Streamer
from backend.database.models.user import User
from backend.database.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/billing", tags=["Billing"])

LS_API = "https://api.lemonsqueezy.com/v1"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _frontend() -> str:
    return (_env("FRONTEND_URL") or "https://kazumee.vercel.app").rstrip("/")


def _billing_configured() -> bool:
    return bool(_env("LEMONSQUEEZY_API_KEY") and _env("LEMONSQUEEZY_STORE_ID")
                and _env("LEMONSQUEEZY_VARIANT_CREATOR") and _env("LEMONSQUEEZY_VARIANT_PRO"))


def _parse_dt(value) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------

@router.get("")
async def billing_overview(streamer: Streamer = Depends(get_current_streamer), db: Session = Depends(get_db)):
    usage = usage_summary(db, streamer)
    return {
        "configured": _billing_configured(),
        "plans": [p.to_dict() for p in get_plans().values()],
        "current_tier": effective_tier(streamer),
        "subscription": {
            "tier": streamer.subscription_tier or "free",
            "status": streamer.subscription_status or "inactive",
            "will_cancel": bool(streamer.subscription_will_cancel),
            "renews_at": streamer.subscription_renews_at.isoformat() if streamer.subscription_renews_at else None,
            "ends_at": streamer.subscription_ends_at.isoformat() if streamer.subscription_ends_at else None,
            "portal_url": streamer.ls_customer_portal_url,
        },
        "usage": usage,
    }


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------

class CheckoutRequest(BaseModel):
    tier: str


@router.post("/checkout")
async def create_checkout(
    body: CheckoutRequest,
    streamer: Streamer = Depends(get_current_streamer),
    db: Session = Depends(get_db),
):
    tier = body.tier.strip().lower()
    if tier not in ("creator", "pro"):
        raise HTTPException(status_code=400, detail="tier must be 'creator' or 'pro'")
    if not _billing_configured():
        raise HTTPException(status_code=503, detail="Billing isn't configured on the server yet")

    # Already paying → plan changes/cancellation happen in the Lemon Squeezy portal
    if effective_tier(streamer) != "free" and streamer.ls_customer_portal_url:
        return {"url": streamer.ls_customer_portal_url, "kind": "portal"}

    user = db.query(User).filter(User.id == streamer.user_id).first() if streamer.user_id else None
    checkout_data = {"custom": {"streamer_id": str(streamer.id)}}
    if user is not None and getattr(user, "email", None):
        checkout_data["email"] = user.email

    payload = {
        "data": {
            "type": "checkouts",
            "attributes": {
                "checkout_data": checkout_data,
                "product_options": {
                    "redirect_url": f"{_frontend()}/settings?billing=success",
                    "enabled_variants": [int(tier_to_variant(tier))],
                },
                "checkout_options": {"embed": False},
            },
            "relationships": {
                "store": {"data": {"type": "stores", "id": _env("LEMONSQUEEZY_STORE_ID")}},
                "variant": {"data": {"type": "variants", "id": tier_to_variant(tier)}},
            },
        }
    }
    async with httpx.AsyncClient(timeout=20) as client:
        res = await client.post(
            f"{LS_API}/checkouts",
            json=payload,
            headers={
                "Accept": "application/vnd.api+json",
                "Content-Type": "application/vnd.api+json",
                "Authorization": f"Bearer {_env('LEMONSQUEEZY_API_KEY')}",
            },
        )
    if res.status_code >= 300:
        logger.error(f"[BILLING] checkout create failed {res.status_code}: {res.text[:500]}")
        raise HTTPException(status_code=502, detail="Couldn't start checkout — try again in a minute")

    url = res.json().get("data", {}).get("attributes", {}).get("url")
    if not url:
        raise HTTPException(status_code=502, detail="Checkout URL missing from Lemon Squeezy response")
    logger.info(f"[BILLING] checkout created for streamer {streamer.id} tier={tier}")
    return {"url": url, "kind": "checkout"}


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------

def verify_webhook_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    if not secret or not signature:
        return False
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, signature.strip())


SUBSCRIPTION_EVENTS = {
    "subscription_created",
    "subscription_updated",
    "subscription_cancelled",
    "subscription_resumed",
    "subscription_expired",
    "subscription_paused",
    "subscription_unpaused",
    "subscription_payment_success",
    "subscription_payment_failed",
    "subscription_payment_recovered",
}


def apply_subscription_event(db: Session, event: dict) -> Optional[int]:
    """Apply a Lemon Squeezy subscription webhook to the right streamer. Returns streamer id."""
    meta = event.get("meta") or {}
    name = meta.get("event_name")
    data = event.get("data") or {}
    attrs = data.get("attributes") or {}

    if name not in SUBSCRIPTION_EVENTS:
        return None
    # Payment events carry a subscription-invoice; the subscription itself follows in subscription_updated.
    if data.get("type") != "subscriptions":
        return None

    sub_id = str(data.get("id") or "")
    custom = meta.get("custom_data") or {}
    streamer = None
    if custom.get("streamer_id"):
        try:
            streamer = db.query(Streamer).filter(Streamer.id == int(custom["streamer_id"])).first()
        except (TypeError, ValueError):
            streamer = None
    if streamer is None and sub_id:
        streamer = db.query(Streamer).filter(Streamer.ls_subscription_id == sub_id).first()
    if streamer is None:
        logger.warning(f"[BILLING] {name}: no streamer for subscription {sub_id} custom={custom}")
        return None

    tier = variant_to_tier(attrs.get("variant_id"))
    if tier:
        streamer.subscription_tier = tier
    elif name == "subscription_created":
        logger.warning(f"[BILLING] unknown variant {attrs.get('variant_id')} — check LEMONSQUEEZY_VARIANT_* env vars")

    streamer.subscription_status = str(attrs.get("status") or streamer.subscription_status or "inactive")
    streamer.subscription_will_cancel = bool(attrs.get("cancelled"))
    streamer.subscription_renews_at = _parse_dt(attrs.get("renews_at"))
    streamer.subscription_ends_at = _parse_dt(attrs.get("ends_at"))
    streamer.ls_subscription_id = sub_id or streamer.ls_subscription_id
    if attrs.get("customer_id"):
        streamer.ls_customer_id = str(attrs["customer_id"])
    portal = (attrs.get("urls") or {}).get("customer_portal")
    if portal:
        streamer.ls_customer_portal_url = portal

    db.commit()
    logger.info(
        f"[BILLING] {name}: streamer {streamer.id} tier={streamer.subscription_tier} "
        f"status={streamer.subscription_status} will_cancel={streamer.subscription_will_cancel}"
    )
    return streamer.id


@router.post("/webhook")
async def lemonsqueezy_webhook(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    secret = _env("LEMONSQUEEZY_WEBHOOK_SECRET")
    if not verify_webhook_signature(raw, request.headers.get("X-Signature", ""), secret):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    streamer_id = apply_subscription_event(db, event)
    return {"ok": True, "streamer_id": streamer_id}
