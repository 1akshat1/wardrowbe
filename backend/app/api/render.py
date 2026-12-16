"""Item AI renders ("Create clean image"): queue, show/hide, remove."""

import logging
import uuid
from typing import Annotated
from uuid import UUID

from arq import create_pool
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from app.api.items import _resolve_bulk_item_ids
from app.config import get_settings
from app.database import DbSession
from app.models.item import ClothingItem
from app.models.user import User
from app.schemas.item import BulkRenderRequest, BulkRenderResponse, ItemResponse
from app.services.image_service import ImageService
from app.services.item_service import ItemService
from app.services.render_service import PENDING, READY, RENDER_PATH_FIELDS
from app.utils.auth import get_current_user
from app.utils.errors import CodedHTTPException
from app.utils.rate_limit import rate_limit_by_user
from app.workers.queues import IMAGE_QUEUE
from app.workers.settings import get_redis_settings

logger = logging.getLogger(__name__)

_RENDER_ATTRS = [
    "render_path",
    "render_medium_path",
    "render_thumbnail_path",
    "render_status",
    "render_error",
    "render_job_id",
    "show_render",
    "render_source",
    "updated_at",
]

router = APIRouter(prefix="/items", tags=["Items"])

CurrentUser = Annotated[User, Depends(get_current_user)]


class RenderDisplayRequest(BaseModel):
    show: bool


async def _owned_item(db: DbSession, item_id: UUID, user: User) -> ClothingItem:
    item = await ItemService(db).get_by_id(item_id, user.id)
    if not item:
        raise CodedHTTPException(status.HTTP_404_NOT_FOUND, "ITEM_NOT_FOUND", "Item not found")
    return item


def _require_render_enabled() -> None:
    if not get_settings().render_enabled:
        raise CodedHTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "RENDER_DISABLED", "Image renders are not set up"
        )


async def _enqueue_renders(db: DbSession, items: list[ClothingItem]) -> list[ClothingItem]:
    """Mark items pending and queue one render job each, in order.

    Jobs run one at a time on IMAGE_QUEUE (image-worker concurrency 1, bridge lock).
    Returns the items whose enqueue failed; their previous render state is restored.
    """
    previous = {item.id: (item.render_status, item.render_error) for item in items}
    jobs: list[tuple[ClothingItem, str, str]] = []
    for item in items:
        job_id = f"render-{uuid.uuid4().hex}"
        jobs.append((item, str(item.id), job_id))
        item.render_status = PENDING
        item.render_error = None
        item.render_job_id = job_id
    await db.commit()

    failed: list[tuple[ClothingItem, str]] = []
    redis = None
    try:
        redis = await create_pool(get_redis_settings())
    except Exception as e:
        logger.error(f"Failed to connect to Redis for renders: {e}")
        failed = [(item, item_id) for item, item_id, _ in jobs]
    if redis is not None:
        try:
            for item, item_id, job_id in jobs:
                try:
                    job = await redis.enqueue_job(
                        "render_item_job", item_id, _job_id=job_id, _queue_name=IMAGE_QUEUE
                    )
                    if job is None:
                        raise RuntimeError("enqueue_job returned None")
                except Exception as e:
                    logger.error(f"Failed to queue render for {item_id}: {e}")
                    failed.append((item, item_id))
        finally:
            await redis.aclose()

    if failed:
        for item, item_id in failed:
            item.render_status, item.render_error = previous[UUID(item_id)]
            item.render_job_id = None
        await db.commit()
    return [item for item, _ in failed]


@router.post("/bulk/render", response_model=BulkRenderResponse)
async def bulk_queue_render(
    request: BulkRenderRequest, db: DbSession, current_user: CurrentUser
) -> BulkRenderResponse:
    """Queue renders for many items. Items that already have a render, are rendering or
    are archived are skipped, so a bulk run never spends Codex quota on a redo."""
    await rate_limit_by_user(current_user.id, "render-bulk", max_requests=10, window_seconds=60)
    _require_render_enabled()
    item_service = ItemService(db)
    item_ids, next_cursor, has_more = await _resolve_bulk_item_ids(
        item_service, current_user.id, request, "render"
    )

    to_queue: list[ClothingItem] = []
    skipped = already_done = failed = 0
    errors: list[str] = []
    for item_id in item_ids:
        item = await item_service.get_by_id(item_id, current_user.id)
        if item is None:
            failed += 1
            errors.append(f"Item {item_id} not found or not owned by user")
        elif item.render_status == READY and item.render_path:
            already_done += 1
        elif item.is_archived or item.render_status == PENDING:
            skipped += 1
        else:
            to_queue.append(item)

    enqueue_failed = await _enqueue_renders(db, to_queue) if to_queue else []
    if enqueue_failed:
        failed += len(enqueue_failed)
        errors.append("Failed to queue some renders")

    return BulkRenderResponse(
        queued=len(to_queue) - len(enqueue_failed),
        skipped=skipped,
        already_done=already_done,
        failed=failed,
        errors=errors,
        next_cursor=next_cursor,
        has_more=has_more,
    )


@router.post("/{item_id}/render", response_model=ItemResponse, status_code=status.HTTP_202_ACCEPTED)
async def queue_render(item_id: UUID, db: DbSession, current_user: CurrentUser) -> ItemResponse:
    await rate_limit_by_user(current_user.id, "render", max_requests=10, window_seconds=60)
    _require_render_enabled()
    item = await _owned_item(db, item_id, current_user)
    if item.is_archived:
        raise CodedHTTPException(status.HTTP_409_CONFLICT, "ITEM_ARCHIVED", "Item is archived")
    if item.render_status == PENDING:
        raise CodedHTTPException(
            status.HTTP_409_CONFLICT, "RENDER_IN_PROGRESS", "A render is already in progress"
        )

    if await _enqueue_renders(db, [item]):
        raise CodedHTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "JOB_QUEUE_UNAVAILABLE",
            "Failed to queue the render",
        )

    await db.refresh(item, attribute_names=_RENDER_ATTRS)
    return ItemResponse.model_validate(item)


@router.patch("/{item_id}/render/display", response_model=ItemResponse)
async def set_render_display(
    item_id: UUID, request: RenderDisplayRequest, db: DbSession, current_user: CurrentUser
) -> ItemResponse:
    item = await _owned_item(db, item_id, current_user)
    if request.show and (item.render_status != READY or not item.render_path):
        raise CodedHTTPException(status.HTTP_400_BAD_REQUEST, "NO_RENDER", "No render to show")
    item.show_render = request.show
    await db.commit()
    await db.refresh(item, attribute_names=_RENDER_ATTRS)
    return ItemResponse.model_validate(item)


@router.delete("/{item_id}/render", response_model=ItemResponse)
async def delete_render(item_id: UUID, db: DbSession, current_user: CurrentUser) -> ItemResponse:
    item = await _owned_item(db, item_id, current_user)
    paths = {field: getattr(item, field) for field in RENDER_PATH_FIELDS}
    # Clearing render_job_id orphans any running job; it then discards its own result.
    for field in RENDER_PATH_FIELDS:
        setattr(item, field, None)
    item.render_status = None
    item.render_error = None
    item.render_job_id = None
    item.render_source = None
    item.show_render = False
    await db.commit()
    ImageService().delete_images(paths)
    await db.refresh(item, attribute_names=_RENDER_ATTRS)
    return ItemResponse.model_validate(item)
