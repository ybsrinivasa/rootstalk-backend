"""Crop Story generation — Celery task.

Triggered from the SA Portal "Generate" button via the POST endpoint
in crop_story/router.py. On-demand (no beat schedule). Each call maps
1:1 to a CropStoryVersion row which the orchestrator mutates from
PENDING → GENERATING → READY | FAILED.

Blocking Anthropic + S3 calls inside the orchestrator are off-loaded
to a thread (`asyncio.to_thread`) so the single-task worker slot isn't
held purely by I/O.
"""
from __future__ import annotations

import asyncio
import logging

from app.celery_app import celery_app
from app.database import AsyncSessionLocal
from app.services.crop_story_service import generate_crop_story


logger = logging.getLogger(__name__)


@celery_app.task(name="app.tasks.crop_story.generate_crop_story")
def generate_crop_story_task(version_id: str) -> dict:
    """Celery entrypoint. Returns a small status dict for the result
    backend; the authoritative status lives on the CropStoryVersion
    row (the UI polls that, not Celery)."""
    try:
        asyncio.run(_run(version_id))
        return {"version_id": version_id, "ok": True}
    except Exception as e:
        # The orchestrator persists FAILED on the row for any exception
        # — this catch is defensive against Celery-level failures only.
        logger.exception(
            "crop_story: top-level task failure for %s", version_id,
        )
        return {"version_id": version_id, "ok": False, "error": str(e)[:200]}


async def _run(version_id: str) -> None:
    async with AsyncSessionLocal() as db:
        await generate_crop_story(db, version_id)
