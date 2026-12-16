"""AI garment renders ("Create clean image") via contrib/codex-bridge.

The render is stored next to the item's real photo in its own columns. Only the display
URLs swap to it (ItemResponse, when show_render); tagging, matching and image operations
keep reading image_path/medium_path/thumbnail_path. Render state never touches the item's
status or ai_job_id, so a failed render cannot mark the item as errored or race tagging.
"""

import asyncio
import base64
import logging
from io import BytesIO
from uuid import UUID

import httpx
from PIL import Image, ImageOps
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.item import ClothingItem
from app.services.image_service import ImageService
from app.utils.prompts import load_prompt

logger = logging.getLogger(__name__)

RENDER_PROMPT = load_prompt("garment_render")
INPUT_MAX_SIDE = 1024
PENDING, READY, FAILED = "pending", "ready", "failed"
RENDER_PATH_FIELDS = ("render_path", "render_medium_path", "render_thumbnail_path")


class RenderError(Exception):
    """A render that failed for a reason worth showing the user."""


class RenderQuotaError(RenderError):
    """Codex usage limit: every other queued render of this user would fail the same way."""


def prepare_input(image_path: str) -> bytes:
    """The real photo, upright and at most INPUT_MAX_SIDE px, as JPEG bytes."""
    source = ImageService().get_image_path(image_path)
    if not source.exists():
        raise RenderError("The item's photo is missing")
    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
        image.thumbnail((INPUT_MAX_SIDE, INPUT_MAX_SIDE), Image.Resampling.LANCZOS)
        out = BytesIO()
        image.save(out, format="JPEG", quality=90)
        return out.getvalue()


async def request_render(jpeg: bytes) -> bytes:
    settings = get_settings()
    if not settings.codex_bridge_url:
        raise RenderError("Image renders are not configured")
    headers = {"Content-Type": "application/json"}
    if settings.codex_bridge_token:
        headers["Authorization"] = f"Bearer {settings.codex_bridge_token}"
    body = {
        "image": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode(),
        "prompt": RENDER_PROMPT,
    }
    url = settings.codex_bridge_url.rstrip("/") + "/v1/render"
    try:
        async with httpx.AsyncClient(timeout=settings.render_timeout) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.TimeoutException as e:
        raise RenderError("The render timed out") from e
    except httpx.HTTPError as e:
        raise RenderError("The render service can't be reached") from e

    if response.status_code == 200 and response.headers.get("content-type", "").startswith(
        "image/"
    ):
        return response.content
    try:
        error = response.json().get("error", {})
    except ValueError:
        error = {}
    message = str(error.get("message") or f"Render service error {response.status_code}")
    if error.get("type") == "usage_limit":
        raise RenderQuotaError(f"Codex usage limit reached: {message}")
    raise RenderError(message)


async def _store_result(
    db: AsyncSession, item_id: UUID, job_id: str, user_id: UUID, png: bytes
) -> bool:
    images = ImageService()
    stored = await images.process_and_store(user_id, png, "render.png")
    new_paths = {
        "render_path": stored["image_path"],
        "render_medium_path": stored.get("medium_path"),
        "render_thumbnail_path": stored.get("thumbnail_path"),
    }
    old = (
        await db.execute(
            select(*(getattr(ClothingItem, f) for f in RENDER_PATH_FIELDS)).where(
                ClothingItem.id == item_id
            )
        )
    ).first()
    result = await db.execute(
        update(ClothingItem)
        .where(ClothingItem.id == item_id, ClothingItem.render_job_id == job_id)
        .values(
            **new_paths,
            render_status=READY,
            render_error=None,
            render_job_id=None,
            render_source="ai",
            show_render=True,
        )
    )
    await db.commit()
    if result.rowcount == 0:
        # Removed or re-queued meanwhile: this result is orphaned.
        images.delete_images(new_paths)
        return False
    if old is not None:
        images.delete_images(dict(zip(RENDER_PATH_FIELDS, old, strict=True)))
    return True


async def _mark_failed(db: AsyncSession, item_id: UUID, job_id: str, message: str) -> None:
    await db.execute(
        update(ClothingItem)
        .where(ClothingItem.id == item_id, ClothingItem.render_job_id == job_id)
        .values(render_status=FAILED, render_error=message[:500], render_job_id=None)
    )
    await db.commit()


async def _fail_pending_for_user(db: AsyncSession, user_id: UUID, message: str) -> int:
    """Fail every queued render of the user. Their jobs then see a job-id mismatch and
    exit without calling the bridge, so a bulk run stops spending quota at the limit."""
    result = await db.execute(
        update(ClothingItem)
        .where(ClothingItem.user_id == user_id, ClothingItem.render_status == PENDING)
        .values(render_status=FAILED, render_error=message[:500], render_job_id=None)
    )
    await db.commit()
    return result.rowcount


async def run_render(db: AsyncSession, item_id: UUID, job_id: str) -> dict:
    row = (
        await db.execute(
            select(ClothingItem.user_id, ClothingItem.image_path, ClothingItem.render_job_id).where(
                ClothingItem.id == item_id
            )
        )
    ).first()
    if row is None:
        return {"status": "error", "error": "Item not found"}
    if row.render_job_id != job_id:
        return {"status": "cancelled"}
    try:
        jpeg = await asyncio.to_thread(prepare_input, row.image_path)
        png = await request_render(jpeg)
        stored = await _store_result(db, item_id, job_id, row.user_id, png)
    except RenderQuotaError as e:
        logger.warning(f"Render quota reached at item {item_id}: {e}")
        await _mark_failed(db, item_id, job_id, str(e))
        stopped = await _fail_pending_for_user(db, row.user_id, str(e))
        if stopped:
            logger.info(f"Stopped {stopped} queued renders after the usage limit")
        return {"status": "error", "error": str(e)}
    except RenderError as e:
        logger.warning(f"Render failed for item {item_id}: {e}")
        await _mark_failed(db, item_id, job_id, str(e))
        return {"status": "error", "error": str(e)}
    except asyncio.CancelledError:
        # arq job timeout: record it so the item doesn't stay "pending" forever.
        await asyncio.shield(_mark_failed(db, item_id, job_id, "The render timed out"))
        raise
    except Exception as e:
        logger.exception(f"Render crashed for item {item_id}")
        await _mark_failed(db, item_id, job_id, f"Render failed: {e}")
        return {"status": "error", "error": str(e)}
    return {"status": "success" if stored else "cancelled"}
