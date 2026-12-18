from fastapi import APIRouter, HTTPException, Depends, Request, UploadFile, File, Form
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import List, Optional
import os
import logging
from datetime import datetime
import shutil
import uuid
import asyncio
import subprocess

from backend.database.session import get_db, SessionLocal
from backend.database.models.clip import Clip
from backend.database.models.streamer import Streamer
from backend.core.taste import extract_tags, extract_tags_from_text, update_taste_profile, score_clip
from backend.core.export import queue_short_form_export
from backend.core.auth import get_current_user, get_streamer_id_for_user, verify_agent_token
from backend.core.event_store import insert_stream_event
from backend.api.agent_protocol import AGENT_INGEST_ENDPOINT
from backend.api.models.clip_models import (
	StreamClipRequest,
	ClipReviewRequest,
	ClipUpdateRequest,
	ClipCreateRequest,
	ClipExportRequest,
)
from backend.core.security import ValidationError

logger = logging.getLogger(__name__)

router = APIRouter()

# ==============================================================================
# CLIP NORMALIZATION - Convert to browser-playable MP4/H.264/AAC
# ==============================================================================

def transcode_clip_to_mp4(input_path: str, output_path: str = None) -> bool:
	"""
	Transcode clip to browser-safe MP4 with H.264 video + AAC audio.
	Adds +faststart to move moov atom to front (enables progressive download).
	Returns True if successful, False if ffmpeg not available or transcode failed.
	"""
	import subprocess

	if output_path is None:
		output_path = input_path

	try:
		# Check if ffmpeg is available
		subprocess.run(["ffmpeg", "-version"], capture_output=True, check=True, timeout=5)
	except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
		logger.warning("[TRANSCODE] ffmpeg not found, skipping normalization")
		return False

	try:
		cmd = [
			"ffmpeg",
			"-i", input_path,
			"-c:v", "libx264",  # H.264 video codec
			"-c:a", "aac",      # AAC audio codec
			"-movflags", "+faststart",  # moov atom at front
			"-y",               # Overwrite output
			output_path
		]

		result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)

		if result.returncode == 0:
			logger.info(f"[TRANSCODE] ✅ Successfully transcoded to MP4: {output_path}")
			return True
		else:
			logger.error(f"[TRANSCODE] ffmpeg error: {result.stderr}")
			return False

	except subprocess.TimeoutExpired:
		logger.error(f"[TRANSCODE] ffmpeg timeout (5min)")
		return False
	except Exception as e:
		logger.error(f"[TRANSCODE] error: {e}")
		return False


def _resolve_stream_session_id(db: Session, streamer_id: int) -> int:
	"""
	The streamer's current stream session: reuse one started in the last 12h that
	hasn't ended, otherwise open a new one. (Ingest used to hardcode session 1,
	which breaks on a fresh database and mixes every streamer into one session.)
	"""
	from datetime import timedelta, timezone as _tz
	from backend.database.models.stream_session import StreamSession

	cutoff = datetime.now(_tz.utc) - timedelta(hours=12)
	session = (
		db.query(StreamSession)
		.filter(StreamSession.streamer_id == streamer_id, StreamSession.end_time.is_(None),
		        StreamSession.start_time >= cutoff)
		.order_by(StreamSession.id.desc())
		.first()
	)
	if session is None:
		session = StreamSession(streamer_id=streamer_id, status="live")
		db.add(session)
		db.flush()
	return session.id


async def _push_live(streamer_id: int, event_type: str, data: dict) -> None:
	"""Best-effort push to the streamer's open dashboards; never breaks the request."""
	try:
		from backend.api.routes.moment_detection import push_to_streamer
		await push_to_streamer(streamer_id, event_type, data)
	except Exception as e:
		logger.debug(f"[LIVE WS] push failed: {e}")


def probe_duration_seconds(file_path: str) -> float:
	"""Clip duration via ffprobe; 0 if unavailable."""
	try:
		result = subprocess.run(
			["ffprobe", "-v", "error", "-show_entries", "format=duration",
			 "-of", "default=noprint_wrappers=1:nokey=1", file_path],
			capture_output=True, text=True, timeout=10,
		)
		return round(float(result.stdout.strip()), 2) if result.returncode == 0 else 0.0
	except Exception:
		return 0.0


def get_clip_codec_info(file_path: str) -> dict:
	"""
	Get video codec info from a clip file using ffprobe.
	Returns {"container": "...", "video_codec": "...", "audio_codec": "..."} or empty dict if ffprobe unavailable.
	"""
	import subprocess
	import json

	try:
		cmd = [
			"ffprobe",
			"-v", "quiet",
			"-print_format", "json",
			"-show_format",
			"-show_streams",
			file_path
		]

		result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)

		if result.returncode == 0:
			data = json.loads(result.stdout)
			format_name = data.get("format", {}).get("format_name", "unknown")

			video_codec = None
			audio_codec = None
			for stream in data.get("streams", []):
				if stream.get("codec_type") == "video" and not video_codec:
					video_codec = stream.get("codec_name", "unknown")
				elif stream.get("codec_type") == "audio" and not audio_codec:
					audio_codec = stream.get("codec_name", "unknown")

			return {
				"container": format_name,
				"video_codec": video_codec or "none",
				"audio_codec": audio_codec or "none"
			}
		else:
			logger.warning(f"[FFPROBE] failed: {result.stderr}")
			return {}

	except FileNotFoundError:
		logger.warning("[FFPROBE] ffprobe not found")
		return {}
	except Exception as e:
		logger.error(f"[FFPROBE] error: {e}")
		return {}


def extract_thumbnail(video_path: str, output_path: str) -> bool:
	"""
	Extract first frame (~1s in) as thumbnail using ffmpeg.
	Returns True if successful, False otherwise.
	"""
	import subprocess

	try:
		cmd = [
			"ffmpeg",
			"-ss", "1",  # Seek to 1 second in
			"-i", video_path,
			"-vframes", "1",  # Extract exactly 1 frame
			"-q:v", "3",  # Quality (1-31, lower=better)
			"-y",  # Overwrite output
			output_path
		]

		result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)

		if result.returncode == 0:
			logger.info(f"[THUMBNAIL] ✅ Extracted thumbnail: {output_path}")
			return True
		else:
			logger.warning(f"[THUMBNAIL] ffmpeg failed: {result.stderr}")
			return False

	except FileNotFoundError:
		logger.warning("[THUMBNAIL] ffmpeg not found, skipping thumbnail")
		return False
	except subprocess.TimeoutExpired:
		logger.warning("[THUMBNAIL] ffmpeg timeout")
		return False
	except Exception as e:
		logger.error(f"[THUMBNAIL] error: {e}")
		return False


# base dir allowed for opening files (prevent arbitrary access)
# CRITICAL: Railway Volume mounted at /app/data/clips for persistence across redeploys
# Use env var CLIPS_STORAGE_PATH for override; default to Railway mount path
BASE_CLIPS_DIR = os.getenv("CLIPS_STORAGE_PATH", "/app/data/clips")
os.makedirs(BASE_CLIPS_DIR, exist_ok=True)

# For local development, fallback to relative path if /app doesn't exist
if not os.path.exists(os.path.dirname(BASE_CLIPS_DIR)):
	BASE_CLIPS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "clips"))
	os.makedirs(BASE_CLIPS_DIR, exist_ok=True)
	logger.warning(f"[STORAGE] /app/data/clips not found, using local path: {BASE_CLIPS_DIR}")

BASE_EXPORT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "exports"))


# ==============================================================================
# LITERAL ROUTES (no path parameters) - MUST COME FIRST
# ==============================================================================

@router.get("/")
def get_clips(limit: int = 50, request: Request = None, db: Session = Depends(get_db)):
	"""Get clips for current user's streamer (all statuses: pending, approved, etc)"""
	if request:
		user = get_current_user(request, required=True)
		streamer_id = get_streamer_id_for_user(user)
		if not streamer_id:
			raise HTTPException(status_code=403, detail="Not a streamer")
	else:
		raise HTTPException(status_code=401, detail="Authentication required")

	# Include all non-deleted clips (pending, approved, processing, etc)
	clips = db.query(Clip).filter(
		Clip.streamer_id == streamer_id,
		Clip.status != "deleted"  # Exclude only deleted clips
	).order_by(Clip.created_at.desc()).limit(limit).all()

	return {
		"clips": [
			{
				"id": clip.id,
				"title": clip.title,
				"description": clip.description,
				"file_path": clip.file_path,
				"thumbnail_path": clip.thumbnail_path,
				"status": clip.status,
				"requested_by_type": clip.requested_by_type,
				"requested_by_name": clip.requested_by_name,
				"created_at": clip.created_at.isoformat(),
				"approved_at": clip.approved_at.isoformat() if clip.approved_at else None,
				"quality_score": clip.quality_score,
				"tags": clip.tags,
				"duration_seconds": clip.duration_seconds,
				"export_status": clip.export_status,
				"export_preset": clip.export_preset,
				"export_path": clip.export_path,
				"export_updated_at": clip.export_updated_at.isoformat() if clip.export_updated_at else None,
				"notes": clip.notes,
				# Add playable URLs
				"urls": {
					"stream": f"{request.base_url}api/clips/stream/{clip.id}" if clip.file_path and os.path.exists(clip.file_path) else None,
					"download": f"{request.base_url}api/clips/download/{clip.id}" if clip.file_path and os.path.exists(clip.file_path) else None,
					"thumbnail": f"{request.base_url}api/clips/thumbnail/{clip.id}" if clip.thumbnail_path and os.path.exists(clip.thumbnail_path) else None,
				}
			}
			for clip in clips
		]
	}


@router.get("/check-generated")
def check_clips_generated(request: Request):
	"""Check clips for current user's streamer (dev test endpoint)"""
	user = get_current_user(request, required=True)
	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	try:
		db = SessionLocal()
		clip_count = db.query(Clip).filter(Clip.streamer_id == streamer_id).count()
		latest_clips = db.query(Clip).filter(Clip.streamer_id == streamer_id).order_by(Clip.created_at.desc()).limit(3).all()
		db.close()

		return {
			"status": "ok",
			"total_clips_in_db": clip_count,
			"latest_clips": [
				{
					"id": c.id,
					"title": c.title,
					"created_at": c.created_at.isoformat() if c.created_at else None,
					"file_path": c.file_path
				}
				for c in latest_clips
			]
		}
	except Exception as e:
		logger.error(f"Error in check_clips_generated: {e}", exc_info=True)
		raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/test-create")
def test_create_clip(request: Request):
	"""Simple test endpoint to create a clip directly (dev only)"""
	user = get_current_user(request, required=True)
	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	try:
		db = SessionLocal()
		clip = Clip(
			file_path="backend/data/test_videos/test_stream.mp4",
			requested_by_type="auto_detection",
			requested_by_name="Test Generator",
			title="AUTO: Test Moment Clip",
			description="Auto-generated test clip",
			stream_session_id=1,
			streamer_id=streamer_id,
			status="pending",
			quality_score=0.85,
			duration_seconds=45,
		)
		db.add(clip)
		db.commit()
		db.refresh(clip)
		db.close()

		return {
			"status": "ok",
			"clip_id": clip.id,
			"message": f"Test clip created with ID {clip.id}"
		}
	except Exception as e:
		logger.error(f"Error creating test clip: {e}", exc_info=True)
		raise HTTPException(status_code=500, detail="Failed to create test clip")


@router.get("/pending")
def get_pending_clips(request: Request):
	"""Get pending clips for current user's streamer"""
	user = get_current_user(request, required=True)
	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	db = SessionLocal()
	try:
		# Return only pending clips for this streamer
		clips = db.query(Clip).filter(Clip.status == "pending", Clip.streamer_id == streamer_id).order_by(Clip.created_at.desc()).limit(100).all()

		return {
			"clips": [
				{
					"id": clip.id,
					"title": clip.title,
					"description": clip.description,
					"file_path": clip.file_path,
					"requested_by_type": clip.requested_by_type,
					"requested_by_name": clip.requested_by_name,
					"created_at": clip.created_at.isoformat(),
					"duration_seconds": clip.duration_seconds,
					"quality_score": clip.quality_score,
					"sentiment_score": clip.sentiment_score,
					"export_status": clip.export_status,
					"export_preset": clip.export_preset,
					"export_path": clip.export_path,
					"export_updated_at": clip.export_updated_at.isoformat() if clip.export_updated_at else None,
					"notes": clip.notes
				}
				for clip in clips
			],
			"count": len(clips)
		}
	except Exception as e:
		logger.error(f"Error in get_pending_clips: {e}", exc_info=True)
		return {"clips": [], "error": str(e)}
	finally:
		db.close()


@router.get("/recent")
def get_recent_clips(request: Request, limit: int = 10, db: Session = Depends(get_db)):
	"""Get recent approved clips for current user's streamer"""
	user = get_current_user(request, required=True)
	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	streamer = db.query(Streamer).filter(Streamer.id == streamer_id).first()
	if not streamer:
		raise HTTPException(status_code=404, detail="No streamer found")

	# Only show clips for this streamer
	clips = db.query(Clip).filter(
		Clip.streamer_id == streamer.id,
		Clip.status == "approved"
	).order_by(Clip.created_at.desc()).limit(limit).all()

	return {
		"clips": [
			{
				"id": clip.id,
				"title": clip.title,
				"description": clip.description,
				"file_path": clip.file_path,
				"thumbnail_path": clip.thumbnail_path,
				"requested_by_name": clip.requested_by_name,
				"created_at": clip.created_at.isoformat(),
				"approved_at": clip.approved_at.isoformat() if clip.approved_at else None,
				"quality_score": clip.quality_score,
				"tags": clip.tags,
				"export_status": clip.export_status,
				"export_preset": clip.export_preset,
				"export_path": clip.export_path,
				"export_updated_at": clip.export_updated_at.isoformat() if clip.export_updated_at else None,
				"notes": clip.notes
			}
			for clip in clips
		]
	}


@router.post("/save-now")
async def save_clip_now(request: Request):
	"""Manually trigger clip save from OBS replay buffer (voice or button)"""
	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamers only")

	# Import executor (late binding to avoid circular imports)
	from backend.commands.executor import executor

	if not executor or not executor.obs:
		raise HTTPException(status_code=503, detail="OBS not connected")

	# Execute replay buffer save
	result = await executor.execute("save_replay_buffer", {})

	return {
		"status": "ok",
		"message": "Clip saved" if result.status == "ok" else f"Error: {result.message}",
		"data": result.data if hasattr(result, "data") else {},
	}


@router.post("/create")
def create_clip(req: ClipCreateRequest, db: Session = Depends(get_db)):
	"""Create a new clip record (shadow save for viewer clips)"""
	streamer_id = None
	if req.stream_session_id:
		try:
			from backend.database.models.stream_session import StreamSession
			session = db.query(StreamSession).filter(StreamSession.id == req.stream_session_id).first()
			if session:
				streamer_id = session.streamer_id
		except Exception:
			streamer_id = None
	tags = extract_tags_from_text(f"{req.title or ''} {req.description or ''}")
	clip = Clip(
		file_path=req.file_path,
		requested_by_type=req.requested_by_type,
		requested_by_id=req.requested_by_id,
		requested_by_name=req.requested_by_name,
		title=req.title,
		description=req.description,
		stream_session_id=req.stream_session_id,
		streamer_id=streamer_id,
		tags=tags,
		status="pending" if req.requested_by_type == "viewer" else "approved",
		is_public=req.requested_by_type != "viewer"  # Auto-approve streamer clips
	)

	db.add(clip)
	db.refresh(clip)
	if streamer_id:
		insert_stream_event(
			db,
			streamer_id=streamer_id,
			platform="kazumi_ai",
			event_type="clip_created",
			event_id=f"clip_created:{clip.id}",
			user_id=req.requested_by_id,
			username=req.requested_by_name,
			message=f"Clip created: {clip.title or f'Clip #{clip.id}'}",
			payload={
				"clip_id": clip.id,
				"title": clip.title,
				"url": clip.file_path,
				"thumbnail_url": clip.thumbnail_path,
				"moment_label": (clip.tags[0] if isinstance(clip.tags, list) and clip.tags else None),
				"status": clip.status,
			},
		)
	db.commit()

	return {"status": "success", "clip_id": clip.id, "message": "Clip created successfully"}


@router.post("/review")
def review_clip(req: ClipReviewRequest, request: Request, db: Session = Depends(get_db)):
	"""Approve or reject a clip. Use DELETE endpoint to delete clips."""
	from backend.core.logger import log_event, EventType

	try:
		user = get_current_user(request, required=True)
		if user.role != "streamer":
			raise HTTPException(status_code=403, detail="Streamer role required")

		streamer_id = get_streamer_id_for_user(user)
		if not streamer_id:
			raise HTTPException(status_code=403, detail="Not a streamer")

		clip = db.query(Clip).filter(Clip.id == req.clip_id, Clip.streamer_id == streamer_id).first()
		if not clip:
			raise HTTPException(status_code=404, detail="Clip not found")
	except ValidationError as e:
		raise HTTPException(status_code=400, detail=f"Validation error: {str(e)}")

	if req.action == "approve":
		clip.status = "approved"
		clip.is_public = True
		clip.approved_at = datetime.utcnow()
		clip.notes = req.notes
		if clip.streamer_id:
			streamer = db.query(Streamer).filter(Streamer.id == clip.streamer_id).first()
			if streamer:
				tags = extract_tags(clip.tags)
				streamer.taste_profile = update_taste_profile(
					streamer.taste_profile,
					tags,
					approved=True,
					duration_seconds=clip.duration_seconds,
				)
				clip.quality_score = score_clip(streamer.taste_profile, tags, duration_seconds=clip.duration_seconds)

		log_event(
			EventType.CLIP_APPROVED,
			str(streamer_id),
			f"Clip approved: {clip.title}",
			clip_id=req.clip_id,
			metadata={"notes": req.notes}
		)

	elif req.action == "reject":
		clip.status = "rejected"
		clip.notes = req.notes
		if clip.streamer_id:
			streamer = db.query(Streamer).filter(Streamer.id == clip.streamer_id).first()
			if streamer:
				tags = extract_tags(clip.tags)
				streamer.taste_profile = update_taste_profile(
					streamer.taste_profile,
					tags,
					approved=False,
					duration_seconds=clip.duration_seconds,
				)

		log_event(
			EventType.CLIP_REJECTED,
			str(streamer_id),
			f"Clip rejected: {clip.title}",
			clip_id=req.clip_id,
			metadata={"notes": req.notes}
		)

	else:
		raise HTTPException(status_code=400, detail="Invalid action. Use 'approve' or 'reject'. For delete, use DELETE /api/clips/{clip_id}")

	db.commit()

	return {"status": "success", "message": f"Clip {req.action}d successfully"}


@router.put("/{clip_id:int}")
def update_clip(clip_id: int, req: ClipUpdateRequest, request: Request, db: Session = Depends(get_db)):
	"""Update clip metadata (title, description, notes, tags). Partial updates supported."""
	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip:
		raise HTTPException(status_code=404, detail="Clip not found")

	# Update only provided fields
	if req.title is not None:
		clip.title = req.title
	if req.description is not None:
		clip.description = req.description
	if req.notes is not None:
		clip.notes = req.notes
	if req.tags is not None:
		clip.tags = req.tags

	db.commit()

	return {
		"status": "success",
		"message": "Clip updated successfully",
		"clip_id": clip.id,
		"updated_fields": [k for k in req.dict().keys() if getattr(req, k) is not None]
	}


@router.get("/storage/stats")
def get_storage_stats(request: Request):
	"""Get clip storage statistics (admin/monitoring)"""
	from backend.core.clip_storage import get_clip_storage

	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	storage = get_clip_storage()
	stats = storage.get_storage_stats()

	return {
		"status": "ok",
		"storage": stats,
		"warning": "Storage growing - consider cleanup/archival if > 10GB" if stats["total_size_mb"] > 10000 else None
	}


# ==============================================================================
# PARAMETERIZED ROUTES (with {clip_id}, etc) - COME AFTER LITERAL ROUTES
# ==============================================================================


@router.post("/batch-export")
async def batch_export_clips(request: Request, db: Session = Depends(get_db)):
	"""Export multiple clips to platforms (TikTok, Shorts, Reels)"""
	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	try:
		body = await request.json()
	except:
		raise HTTPException(status_code=400, detail="Invalid request body")

	clip_ids = body.get("clip_ids", [])
	platforms = body.get("platforms", ["tiktok"])
	watermark_enabled = body.get("watermark", False)

	if not clip_ids:
		raise HTTPException(status_code=400, detail="No clips selected")

	# Get only clips belonging to this streamer
	clips = db.query(Clip).filter(Clip.id.in_(clip_ids), Clip.streamer_id == streamer_id).all()

	if not clips:
		raise HTTPException(status_code=404, detail="No clips found")

	# Process each clip for each platform
	export_jobs = []
	for clip in clips:
		for platform in platforms:
			preset = {
				"tiktok": "tiktok",
				"shorts": "youtube_shorts",
				"reels": "instagram_reels"
			}.get(platform, platform)

			clip.export_status = "queued"
			clip.export_preset = preset
			export_jobs.append({
				"clip_id": clip.id,
				"clip_title": clip.title,
				"platform": platform,
				"preset": preset
			})

	db.commit()

	return {
		"status": "success",
		"message": f"Queued {len(export_jobs)} export(s)",
		"export_jobs": export_jobs,
		"total_jobs": len(export_jobs),
		"clips_exported": len(clips),
		"platforms": list(set(platforms))
	}


@router.get("/analytics/stream-summary")
def get_stream_analytics(request: Request, db: Session = Depends(get_db)):
	"""Get end-of-stream analytics: moments detected, clips generated, quality stats"""
	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	# Get all clips from today
	from datetime import datetime, timedelta
	today = datetime.utcnow().date()
	start_of_day = datetime.combine(today, datetime.min.time())

	clips = db.query(Clip).filter(
		Clip.streamer_id == streamer_id,
		Clip.created_at >= start_of_day
	).all()

	if not clips:
		return {
			"status": "no_data",
			"message": "No clips generated today",
			"moments_detected": 0,
			"clips_generated": 0,
			"total_duration": 0,
			"avg_quality_score": 0,
			"quality_distribution": {"high": 0, "medium": 0, "low": 0},
			"by_status": {"pending": 0, "approved": 0, "rejected": 0, "deleted": 0}
		}

	# Calculate statistics
	quality_scores = [c.quality_score or 0.5 for c in clips]
	quality_distribution = {
		"high": sum(1 for s in quality_scores if s >= 0.7),
		"medium": sum(1 for s in quality_scores if 0.4 <= s < 0.7),
		"low": sum(1 for s in quality_scores if s < 0.4)
	}

	by_status = {
		"pending": sum(1 for c in clips if c.status == "pending"),
		"approved": sum(1 for c in clips if c.status == "approved"),
		"rejected": sum(1 for c in clips if c.status == "rejected"),
		"deleted": sum(1 for c in clips if c.status == "deleted")
	}

	total_duration = sum(c.duration_seconds or 0 for c in clips)
	avg_quality = sum(quality_scores) / len(quality_scores) if quality_scores else 0

	return {
		"status": "success",
		"moments_detected": len(clips),
		"clips_generated": len(clips),
		"total_duration_seconds": total_duration,
		"total_duration_minutes": round(total_duration / 60, 1),
		"avg_quality_score": round(avg_quality, 2),
		"quality_distribution": quality_distribution,
		"by_status": by_status,
		"clips": [
			{
				"id": c.id,
				"title": c.title,
				"duration": c.duration_seconds,
				"quality_score": c.quality_score or 0.5,
				"status": c.status,
				"created_at": c.created_at.isoformat()
			}
			for c in clips
		]
	}



@router.delete("/{clip_id:int}")
def delete_clip(clip_id: int, request: Request, db: Session = Depends(get_db)):
	"""Delete a clip by marking it as deleted"""
	from backend.core.logger import log_event, EventType

	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip:
		raise HTTPException(status_code=404, detail="Clip not found")

	clip.status = "deleted"
	db.commit()

	log_event(
		EventType.CLIP_DELETED,
		str(streamer_id),
		f"Clip deleted: {clip.title}",
		clip_id=clip_id
	)

	return {"status": "success", "message": f"Clip {clip_id} deleted successfully"}


@router.get("/stream/{clip_id:int}")
def stream_clip(clip_id: int, request: Request, db: Session = Depends(get_db)):
	"""Stream a clip with HTTP Range support (for video player seeking)."""
	from fastapi.responses import FileResponse, StreamingResponse

	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip or not clip.file_path:
		raise HTTPException(status_code=404, detail="Clip not found")

	if not os.path.exists(clip.file_path):
		raise HTTPException(status_code=404, detail="Clip file not found on disk")

	file_size = os.path.getsize(clip.file_path)
	range_header = request.headers.get("range")

	# Handle Range requests (for seeking in video players)
	if range_header:
		try:
			# Parse range header (e.g., "bytes=0-1023")
			range_value = range_header.replace("bytes=", "")
			start, end = range_value.split("-")
			start = int(start) if start else 0
			end = int(end) if end else file_size - 1

			if start > end or start >= file_size:
				raise HTTPException(status_code=416, detail="Range Not Satisfiable")

			# Return 206 Partial Content with Range headers
			def file_iter(file_path: str, start: int, end: int, chunk_size: int = 65536):
				with open(file_path, "rb") as f:
					f.seek(start)
					remaining = end - start + 1
					while remaining > 0:
						chunk = f.read(min(chunk_size, remaining))
						if not chunk:
							break
						remaining -= len(chunk)
						yield chunk

			return StreamingResponse(
				file_iter(clip.file_path, start, end),
				status_code=206,
				media_type="video/mp4",
				headers={
					"Content-Range": f"bytes {start}-{end}/{file_size}",
					"Content-Length": str(end - start + 1),
					"Accept-Ranges": "bytes",
				},
			)
		except (ValueError, IndexError):
			pass  # Fall through to full file response

	# Return full file
	return FileResponse(
		clip.file_path,
		media_type="video/mp4",
		headers={"Accept-Ranges": "bytes"},
	)


@router.get("/download/{clip_id:int}")
def download_clip(clip_id: int, request: Request, db: Session = Depends(get_db)):
	"""Download a clip file as attachment (for saving to disk)."""
	from fastapi.responses import FileResponse

	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip or not clip.file_path:
		raise HTTPException(status_code=404, detail="Clip not found")

	if not os.path.exists(clip.file_path):
		raise HTTPException(status_code=404, detail="Clip file not found on disk")

	filename = (clip.title or f"clip_{clip_id}").replace(" ", "_") + ".mp4"
	return FileResponse(clip.file_path, media_type="video/mp4", filename=filename)


@router.get("/thumbnail/{clip_id:int}")
def get_thumbnail(clip_id: int, request: Request, db: Session = Depends(get_db)):
	"""Get thumbnail image for a clip (auth-gated)."""
	from fastapi.responses import FileResponse

	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip or not clip.thumbnail_path:
		raise HTTPException(status_code=404, detail="Thumbnail not found")

	if not os.path.exists(clip.thumbnail_path):
		raise HTTPException(status_code=404, detail="Thumbnail file not found on disk")

	return FileResponse(clip.thumbnail_path, media_type="image/jpeg")


@router.get("/{clip_id:int}/preview-vertical")
def get_vertical_preview(clip_id: int, request: Request, db: Session = Depends(get_db)):
	"""Get vertical (9:16) preview data for a clip"""
	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip:
		raise HTTPException(status_code=404, detail="Clip not found")

	return {
		"id": clip.id,
		"title": clip.title,
		"duration_seconds": clip.duration_seconds,
		"thumbnail_path": clip.thumbnail_path,
		"file_path": clip.file_path,
		"aspect_ratio": "9:16",
		"preview_info": {
			"platform": "mobile",
			"format": "vertical",
			"recommended_aspect": "9:16",
			"message": "This is how your clip will look on TikTok, Instagram Reels, and YouTube Shorts"
		}
	}


@router.get("/{clip_id:int}")
def get_clip(clip_id: int, request: Request, db: Session = Depends(get_db)):
	"""Get detailed clip information with streaming/download URLs"""
	from backend.core.clip_storage import get_clip_storage

	user = get_current_user(request, required=True)
	if user.role != "streamer":
		raise HTTPException(status_code=403, detail="Streamer role required")

	streamer_id = get_streamer_id_for_user(user)
	if not streamer_id:
		raise HTTPException(status_code=403, detail="Not a streamer")

	clip = db.query(Clip).filter(Clip.id == clip_id, Clip.streamer_id == streamer_id).first()
	if not clip:
		raise HTTPException(status_code=404, detail="Clip not found")

	# Get storage info
	storage = get_clip_storage()
	file_exists = storage.verify_clip_exists(clip.file_path)
	file_size = storage.get_clip_size(clip.file_path) if file_exists else 0

	# Get base URL for streaming
	base_url = f"{request.base_url}".rstrip("/")

	return {
		"id": clip.id,
		"title": clip.title,
		"description": clip.description,
		"file_path": clip.file_path,
		"file_exists": file_exists,
		"file_size": file_size,
		"file_size_mb": round(file_size / 1024 / 1024, 2) if file_size else 0,
		"thumbnail_path": clip.thumbnail_path,
		"status": clip.status,
		"is_public": clip.is_public,
		"requested_by_type": clip.requested_by_type,
		"requested_by_name": clip.requested_by_name,
		"approved_by": clip.approved_by,
		"approved_at": clip.approved_at.isoformat() if clip.approved_at else None,
		"created_at": clip.created_at.isoformat(),
		"updated_at": clip.updated_at.isoformat(),
		"duration_seconds": clip.duration_seconds,
		"content_analysis": clip.content_analysis,
		"quality_score": clip.quality_score,
		"sentiment_score": clip.sentiment_score,
		"tags": clip.tags,
		"notes": clip.notes,
		"export_status": clip.export_status,
		"export_preset": clip.export_preset,
		"export_path": clip.export_path,
		"export_updated_at": clip.export_updated_at.isoformat() if clip.export_updated_at else None,
		# URLs for media access
		"urls": {
			"stream": f"{base_url}api/clips/stream/{clip.id}" if file_exists else None,
			"download": f"{base_url}api/clips/download/{clip.id}" if file_exists else None,
		}
	}


# ==============================================================================
# AGENT CLIP INGEST - Autonomous agent uploads raw clips
# ==============================================================================

@router.post("/ingest")
async def ingest_clip(
	clip: UploadFile = File(...),
	ts: float = Form(...),
	source: str = Form(default="auto"),
	request: Request = None,
	db: Session = Depends(get_db)
):
	"""
	Agent uploads a raw clip file via agent token.

	The agent (running on streamer's PC) sends:
	- clip: multipart file (MP4/WebM from OBS replay buffer)
	- ts: timestamp when clip was detected
	- source: "auto" (autonomous) or "manual"
	- Authorization: Bearer <agent_token>

	Returns: {"id": clip_id, "status": "processing"}
	"""
	try:
		# Authenticate via agent token (Bearer header or query param)
		token = None
		auth_header = request.headers.get("Authorization", "")
		if auth_header.startswith("Bearer "):
			token = auth_header[7:].strip()

		if not token:
			token = request.query_params.get("token")

		if not token:
			raise HTTPException(status_code=401, detail="No agent token provided")

		streamer_id = verify_agent_token(token)
		if not streamer_id:
			raise HTTPException(status_code=401, detail="Invalid or expired agent token")

		# Plan quota (authoritative check — moment/manual paths also pre-check)
		from backend.core.plans import can_create_clip
		allowed, usage = can_create_clip(db, streamer_id)
		if not allowed:
			logger.info(f"[INGEST] Streamer {streamer_id} hit monthly clip limit; rejecting upload")
			await _push_live(streamer_id, "quota_reached", usage)
			raise HTTPException(
				status_code=402,
				detail={"code": "CLIP_LIMIT_REACHED", "usage": usage},
			)

		# Validate file
		if not clip.filename or not clip.content_type or "video" not in clip.content_type:
			raise HTTPException(status_code=400, detail="Invalid video file")

		# Create storage path
		os.makedirs(BASE_CLIPS_DIR, exist_ok=True)
		file_uuid = str(uuid.uuid4())
		file_path = os.path.join(BASE_CLIPS_DIR, f"{file_uuid}.mp4")

		# Save uploaded file
		with open(file_path, "wb") as f:
			shutil.copyfileobj(clip.file, f)

		file_size_orig = os.path.getsize(file_path)
		logger.info(f"[INGEST] Saved raw file {file_uuid} ({file_size_orig} bytes) for streamer {streamer_id}")

		# Check original codec
		codec_info = await asyncio.to_thread(get_clip_codec_info, file_path)
		logger.info(f"[INGEST] Original codec: container={codec_info.get('container')}, "
		           f"video={codec_info.get('video_codec')}, audio={codec_info.get('audio_codec')}")

		# Transcode to browser-safe MP4/H.264/AAC (+faststart for streaming)
		transcode_success = await asyncio.to_thread(transcode_clip_to_mp4, file_path)

		if transcode_success:
			file_size = os.path.getsize(file_path)
			logger.info(f"[INGEST] Transcoded to MP4: {file_size} bytes (was {file_size_orig} bytes)")
		else:
			file_size = file_size_orig
			logger.warning(f"[INGEST] ⚠️ Transcode failed, using original file (may not be browser-playable)")

		# Extract thumbnail (first frame at ~1s)
		thumbnail_path = None
		thumbnail_file = os.path.join(BASE_CLIPS_DIR, f"{file_uuid}_thumb.jpg")
		if await asyncio.to_thread(extract_thumbnail, file_path, thumbnail_file):
			thumbnail_path = thumbnail_file
			logger.info(f"[INGEST] Thumbnail created: {thumbnail_path}")
		else:
			logger.debug(f"[INGEST] Thumbnail extraction skipped or failed (using placeholder)")

		# Create DB record (minimal, will be enriched by processing pipeline)
		new_clip = Clip(
			stream_session_id=_resolve_stream_session_id(db, streamer_id),
			streamer_id=streamer_id,
			title=f"Auto-detected clip {file_uuid[:8]}",
			description="Clip detected by autonomous agent",
			status="pending",
			requested_by_type="ai",
			requested_by_name="Kazumee Agent",
			file_path=file_path,
			thumbnail_path=thumbnail_path,  # Set thumbnail path if extracted
			duration_seconds=await asyncio.to_thread(probe_duration_seconds, file_path),
			quality_score=0.5,  # Default; will be updated
		)
		db.add(new_clip)
		db.commit()
		db.refresh(new_clip)

		logger.info(f"[INGEST] ✅ Created DB record: clip_id={new_clip.id}, "
		           f"streamer_id={streamer_id}, status=pending, file_size={file_size} bytes")

		# Log event
		insert_stream_event(
			db=db,
			streamer_id=streamer_id,
			platform="kazumee_agent",
			event_type="EXTRACTION_STARTED",
			payload={"clip_id": str(new_clip.id), "source": source}
		)

		# Live-refresh: tell this streamer's open dashboards a clip landed
		await _push_live(streamer_id, "clip_created", {
			"id": new_clip.id,
			"title": new_clip.title,
			"status": new_clip.status,
			"duration_seconds": new_clip.duration_seconds,
			"requested_by_type": new_clip.requested_by_type,
			"source": source,
			"created_at": new_clip.created_at.isoformat() if new_clip.created_at else None,
		})

		return {
			"id": new_clip.id,
			"status": "processing",
			"file_size": file_size,
		}

	except HTTPException:
		raise
	except Exception as e:
		logger.error(f"Clip ingest failed: {e}")
		raise HTTPException(status_code=500, detail=f"Ingest failed: {str(e)}")
