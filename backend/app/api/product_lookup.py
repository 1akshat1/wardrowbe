"""Find an item online: read a product link, AI lookups, and apply the user's picks."""

import logging
import uuid
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from arq import create_pool
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select

from app.api.items import MAX_ADDITIONAL_IMAGES
from app.config import get_settings
from app.database import DbSession
from app.models.item import ClothingItem, ItemImage
from app.models.user import User
from app.schemas.item import ItemResponse
from app.services.image_service import ImageService
from app.services.item_service import ItemService
from app.services.product_lookup import (
    Candidate,
    ProductInfo,
    download_image,
    fetch_product,
    load_state,
    new_state,
    save_state,
)
from app.services.render_service import PENDING, READY, RENDER_PATH_FIELDS
from app.utils.auth import get_current_user
from app.utils.errors import CodedHTTPException
from app.utils.rate_limit import rate_limit_by_user
from app.utils.safe_fetch import FetchError, UnsafeURLError, check_public_url, require_http_url
from app.workers.queues import TAGGING_QUEUE
from app.workers.settings import get_redis_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/items", tags=["Items"])

CurrentUser = Annotated[User, Depends(get_current_user)]
Url = Annotated[str, Field(min_length=8, max_length=1000)]


class LinkRequest(BaseModel):
    url: Url


class AILookupRequest(BaseModel):
    mode: Literal["guess", "read"]
    url: Url | None = None

    @model_validator(mode="after")
    def _read_needs_url(self):
        if self.mode == "read" and not self.url:
            raise ValueError("url is required to read a page")
        return self


class AILookupState(BaseModel):
    status: Literal["none", "pending", "ready", "failed"]
    mode: Literal["guess", "read"] | None = None
    url: str | None = None
    error: str | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    product: ProductInfo | None = None


class ApplyRequest(BaseModel):
    _http_only = field_validator("product_url", "display_image_url")(require_http_url)

    # Only fields present in the request are written; send null to clear one.
    name: str | None = Field(None, max_length=100)
    brand: str | None = Field(None, max_length=100)
    purchase_price: Decimal | None = Field(None, ge=0, lt=100000)
    notes: str | None = Field(None, max_length=5000)
    product_url: Url | None = None
    image_urls: list[Url] = Field(default_factory=list, max_length=MAX_ADDITIONAL_IMAGES)
    display_image_url: Url | None = None


class ApplyResponse(BaseModel):
    item: ItemResponse
    images_added: int = 0
    images_failed: int = 0
    display_set: bool = False


async def _owned_item(db: DbSession, item_id: UUID, user: User) -> ClothingItem:
    item = await ItemService(db).get_by_id(item_id, user.id)
    if not item:
        raise CodedHTTPException(status.HTTP_404_NOT_FOUND, "ITEM_NOT_FOUND", "Item not found")
    return item


def _bad_url(error: UnsafeURLError) -> CodedHTTPException:
    return CodedHTTPException(status.HTTP_400_BAD_REQUEST, "UNSAFE_URL", str(error))


@router.post("/{item_id}/lookup/link", response_model=ProductInfo)
async def lookup_link(
    item_id: UUID, request: LinkRequest, db: DbSession, current_user: CurrentUser
) -> ProductInfo:
    """Read a product page and return what it says. Writes nothing."""
    await rate_limit_by_user(current_user.id, "lookup-link", max_requests=20, window_seconds=60)
    await _owned_item(db, item_id, current_user)
    try:
        return await fetch_product(request.url)
    except UnsafeURLError as e:
        raise _bad_url(e) from None


@router.post(
    "/{item_id}/lookup/ai", response_model=AILookupState, status_code=status.HTTP_202_ACCEPTED
)
async def start_ai_lookup(
    item_id: UUID, request: AILookupRequest, db: DbSession, current_user: CurrentUser
) -> AILookupState:
    """Queue an AI web lookup for the item; poll GET for the result. A new one replaces
    any lookup still running for the item."""
    await rate_limit_by_user(current_user.id, "lookup-ai", max_requests=10, window_seconds=300)
    if not get_settings().product_ai_enabled:
        raise CodedHTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "LOOKUP_DISABLED", "AI lookup is not set up"
        )
    await _owned_item(db, item_id, current_user)
    if request.url:
        # Claude's web fetch runs on the bridge host, which can reach the LAN and tailnet.
        try:
            await check_public_url(request.url)
        except UnsafeURLError as e:
            raise _bad_url(e) from None
    job_id = f"lookup-{uuid.uuid4().hex}"
    state = new_state(request.mode, job_id, request.url)
    try:
        redis = await create_pool(get_redis_settings())
    except Exception as e:
        logger.error(f"Failed to connect to Redis for product lookup: {e}")
        raise CodedHTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "JOB_QUEUE_UNAVAILABLE", "Failed to queue"
        ) from None
    try:
        await save_state(redis, str(item_id), state)
        job = await redis.enqueue_job(
            "product_lookup_job",
            str(item_id),
            request.mode,
            request.url,
            _job_id=job_id,
            _queue_name=TAGGING_QUEUE,
        )
        if job is None:
            raise RuntimeError("enqueue_job returned None")
    except Exception as e:
        logger.error(f"Failed to queue product lookup for {item_id}: {e}")
        await redis.delete(f"product-lookup:{item_id}")
        raise CodedHTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "JOB_QUEUE_UNAVAILABLE", "Failed to queue"
        ) from None
    finally:
        await redis.aclose()
    return AILookupState(status="pending", mode=request.mode, url=request.url)


@router.get("/{item_id}/lookup/ai", response_model=AILookupState)
async def get_ai_lookup(item_id: UUID, db: DbSession, current_user: CurrentUser) -> AILookupState:
    await _owned_item(db, item_id, current_user)
    redis = await create_pool(get_redis_settings())
    try:
        state = await load_state(redis, str(item_id))
    finally:
        await redis.aclose()
    if not state:
        return AILookupState(status="none")
    return AILookupState.model_validate(state)


async def _store_display(db: DbSession, item: ClothingItem, user: User, data: bytes) -> None:
    images = ImageService()
    stored = await images.process_and_store(user.id, data, "official.jpg")
    old = {field: getattr(item, field) for field in RENDER_PATH_FIELDS}
    item.render_path = stored["image_path"]
    item.render_medium_path = stored.get("medium_path")
    item.render_thumbnail_path = stored.get("thumbnail_path")
    item.render_status = READY
    item.render_error = None
    item.render_job_id = None
    item.render_source = "official"
    item.show_render = True
    await db.commit()
    images.delete_images(old)


@router.post("/{item_id}/lookup/apply", response_model=ApplyResponse)
async def apply_lookup(
    item_id: UUID, request: ApplyRequest, db: DbSession, current_user: CurrentUser
) -> ApplyResponse:
    """Write the fields and photos the user picked from a lookup."""
    await rate_limit_by_user(current_user.id, "lookup-apply", max_requests=20, window_seconds=60)
    item = await _owned_item(db, item_id, current_user)
    if request.display_image_url and item.render_status == PENDING:
        raise CodedHTTPException(
            status.HTTP_409_CONFLICT,
            "RENDER_IN_PROGRESS",
            "A clean image is being made; wait for it before choosing a display photo",
        )

    for field in ("name", "brand", "purchase_price", "notes", "product_url"):
        if field in request.model_fields_set:
            value = getattr(request, field)
            setattr(item, field, value.strip() or None if isinstance(value, str) else value)
    await db.commit()

    # Download every picked photo once, refusing private addresses at every hop.
    wanted = list(dict.fromkeys([*request.image_urls, *filter(None, [request.display_image_url])]))
    downloaded: dict[str, bytes] = {}
    failed = 0
    for url in wanted:
        try:
            downloaded[url] = await download_image(url)
        except (UnsafeURLError, FetchError) as e:
            logger.info(f"Lookup photo download failed: {e}")
            failed += 1

    added = 0
    if request.image_urls:
        count = (
            await db.execute(select(func.count()).where(ItemImage.item_id == item.id))
        ).scalar() or 0
        images = ImageService()
        for url in request.image_urls:
            if url not in downloaded:
                continue
            if count >= MAX_ADDITIONAL_IMAGES:
                failed += 1
                continue
            try:
                stored = await images.process_and_store(
                    current_user.id, downloaded[url], "photo.jpg"
                )
            except (ValueError, OSError) as e:  # not an image Pillow can open
                logger.info(f"Lookup photo rejected: {e}")
                failed += 1
                continue
            item.additional_images.append(
                ItemImage(
                    image_path=stored["image_path"],
                    thumbnail_path=stored.get("thumbnail_path"),
                    medium_path=stored.get("medium_path"),
                    position=count,
                )
            )
            count += 1
            added += 1
        await db.commit()

    display_set = False
    if request.display_image_url and request.display_image_url in downloaded:
        try:
            await _store_display(db, item, current_user, downloaded[request.display_image_url])
            display_set = True
        except (ValueError, OSError) as e:  # not an image Pillow can open
            logger.info(f"Lookup display photo rejected: {e}")
            failed += 1

    await db.refresh(item, attribute_names=["additional_images", "updated_at"])
    return ApplyResponse(
        item=ItemResponse.model_validate(item),
        images_added=added,
        images_failed=failed,
        display_set=display_set,
    )
