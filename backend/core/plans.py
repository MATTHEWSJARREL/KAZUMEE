"""
Kazumee subscription plans — single source of truth.

Tiers map onto the existing `streamers.subscription_tier` values used by
backend/api/dependencies.py (free / creator / pro).

    free     $0     limited autonomous clips per month
    creator  $9/mo  generous monthly clip allowance
    pro      $19/mo unlimited clips

Monthly clip limits can be tuned without a deploy via env vars:
    PLAN_FREE_MONTHLY_CLIPS, PLAN_CREATOR_MONTHLY_CLIPS, PLAN_PRO_MONTHLY_CLIPS
(use -1 for unlimited).

Lemon Squeezy variant IDs map a purchased variant back to a tier:
    LEMONSQUEEZY_VARIANT_CREATOR, LEMONSQUEEZY_VARIANT_PRO
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

UNLIMITED = -1

# Subscription statuses (Lemon Squeezy vocabulary) that still grant paid access.
ACTIVE_STATUSES = {"active", "on_trial", "past_due", "cancelled"}
# "cancelled" in Lemon Squeezy means "will not renew" — access continues until
# ends_at, at which point an `expired` event arrives and we drop to free.


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Plan:
    tier: str
    name: str
    price_usd: int
    monthly_clips: int
    features: tuple[str, ...]

    @property
    def unlimited(self) -> bool:
        return self.monthly_clips == UNLIMITED

    def to_dict(self) -> dict:
        return {
            "tier": self.tier,
            "name": self.name,
            "price_usd": self.price_usd,
            "monthly_clips": None if self.unlimited else self.monthly_clips,
            "unlimited": self.unlimited,
            "features": list(self.features),
        }


def get_plans() -> dict[str, Plan]:
    return {
        "free": Plan(
            tier="free",
            name="Free",
            price_usd=0,
            monthly_clips=_env_int("PLAN_FREE_MONTHLY_CLIPS", 20),
            features=(
                "Autonomous clipping from YouTube chat",
                "Manual Clip Now + Ctrl+Shift+C hotkey",
                "Clip downloads",
            ),
        ),
        "creator": Plan(
            tier="creator",
            name="Creator",
            price_usd=9,
            monthly_clips=_env_int("PLAN_CREATOR_MONTHLY_CLIPS", 300),
            features=(
                "Everything in Free",
                "300 clips per month",
                "Catch-up companion for viewers",
            ),
        ),
        "pro": Plan(
            tier="pro",
            name="Pro",
            price_usd=19,
            monthly_clips=_env_int("PLAN_PRO_MONTHLY_CLIPS", UNLIMITED),
            features=(
                "Everything in Creator",
                "Unlimited clips",
                "Priority support",
            ),
        ),
    }


def variant_to_tier(variant_id: Optional[object]) -> Optional[str]:
    """Map a Lemon Squeezy variant ID to a Kazumee tier."""
    if variant_id is None:
        return None
    vid = str(variant_id).strip()
    if not vid:
        return None
    if vid == (os.getenv("LEMONSQUEEZY_VARIANT_CREATOR") or "").strip():
        return "creator"
    if vid == (os.getenv("LEMONSQUEEZY_VARIANT_PRO") or "").strip():
        return "pro"
    return None


def tier_to_variant(tier: str) -> Optional[str]:
    env = {"creator": "LEMONSQUEEZY_VARIANT_CREATOR", "pro": "LEMONSQUEEZY_VARIANT_PRO"}.get(tier)
    if not env:
        return None
    value = (os.getenv(env) or "").strip()
    return value or None


def effective_tier(streamer) -> str:
    """The tier a streamer is actually entitled to right now."""
    tier = str(getattr(streamer, "subscription_tier", None) or "free").strip().lower()
    status = str(getattr(streamer, "subscription_status", None) or "inactive").strip().lower()
    if tier not in get_plans():
        return "free"
    if tier != "free" and status not in ACTIVE_STATUSES:
        return "free"
    return tier


def month_start_utc(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def clips_used_this_month(db: Session, streamer_id: int) -> int:
    from backend.database.models.clip import Clip

    return int(
        db.query(func.count(Clip.id))
        .filter(Clip.streamer_id == streamer_id, Clip.created_at >= month_start_utc())
        .scalar()
        or 0
    )


def usage_summary(db: Session, streamer) -> dict:
    plan = get_plans()[effective_tier(streamer)]
    used = clips_used_this_month(db, streamer.id)
    remaining = None if plan.unlimited else max(plan.monthly_clips - used, 0)
    return {
        "plan": plan.to_dict(),
        "clips_used": used,
        "clips_remaining": remaining,
        "limit_reached": (not plan.unlimited) and used >= plan.monthly_clips,
        "period_start": month_start_utc().isoformat(),
    }


def can_create_clip(db: Session, streamer_id: int) -> tuple[bool, dict]:
    """Return (allowed, usage). Fails open if the streamer can't be loaded."""
    from backend.database.models.streamer import Streamer

    streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
    if not streamer:
        return True, {}
    usage = usage_summary(db, streamer)
    return (not usage["limit_reached"]), usage
