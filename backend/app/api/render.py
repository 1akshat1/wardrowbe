"""Item AI renders ("Create clean image"): queue, show/hide, remove."""

import logging
import uuid
from typing import Annotated
from uuid import UUID

from arq import create_pool
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from app.config import get_settings
from app.database import DbSession
from app.models.item import ClothingItem
from app.models.user import User
from app.schemas.item import ItemResponse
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


@router.post("/{item_id}/render", response_model=ItemResponse, status_code=status.HTTP_202_ACCEPTED)
async def queue_render(item_id: UUID, db: DbSession, current_user: CurrentUser) -> ItemResponse:
    await rate_limit_by_user(current_user.id, "render", max_requests=10, window_seconds=60)
    if not get_settings().render_enabled:
        raise CodedHTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "RENDER_DISABLED", "Image renders are not set up"
        )
    item = await _owned_item(db, item_id, current_user)
    if item.is_archived:
        raise CodedHTTPException(status.HTTP_409_CONFLICT, "ITEM_ARCHIVED", "Item is archived")
    if item.render_status == PENDING:
        raise CodedHTTPException(
            status.HTTP_409_CONFLICT, "RENDER_IN_PROGRESS", "A render is already in progress"
        )

    previous = (item.render_status, item.render_error)
    job_id = f"render-{uuid.uuid4().hex}"
    item.render_status = PENDING
    item.render_error = None
    item.render_job_id = job_id
    await db.commit()

    redis = None
    try:
        redis = await create_pool(get_redis_settings())
        job = await redis.enqueue_job(
            "render_item_job", str(item.id), _job_id=job_id, _queue_name=IMAGE_QUEUE
        )
        if job is None:
            raise RuntimeError("enqueue_job returned None")
    except Exception as e:
        logger.error(f"Failed to queue render for {item.id}: {e}")
        item.render_status, item.render_error = previous
        item.render_job_id = None
        await db.commit()
        raise CodedHTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "JOB_QUEUE_UNAVAILABLE",
            "Failed to queue the render",
        ) from None
    finally:
        if redis:
            await redis.aclose()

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
    item.show_render = False
    await db.commit()
    ImageService().delete_images(paths)
    await db.refresh(item, attribute_names=_RENDER_ATTRS)
    return ItemResponse.model_validate(item)
