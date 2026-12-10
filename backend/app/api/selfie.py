"""Log an outfit from a mirror selfie.

`analyze` stores the selfie, finds the garments in it and proposes, for each one, either the
owned item it is or "new". It writes no items or outfits. `confirm` takes the user's reviewed
choices: it creates an item only for each garment confirmed as new, then saves one worn outfit
with every item, which updates wear counts and feeds learning like any worn outfit.

Between the two calls the selfie is remembered in Redis for a day, keyed by user, so a
confirm can only ever use the caller's own selfie.
"""

import asyncio
import json
import logging
import uuid
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.items import _read_image_or_413
from app.api.outfits import _default_occasion, _run_learning_safely
from app.api.split import GarmentBox, _start_tagging
from app.database import DbSession
from app.models.item import ClothingItem, ItemStatus
from app.models.preference import UserPreference
from app.models.user import User
from app.schemas.item import ItemCreate
from app.services.ai_service import AIDisabledError, AIService, require_internal_ai
from app.services.image_service import ImageService
from app.services.item_service import ItemService
from app.services.selfie_matcher import compose_comparison, parse_matches, shortlist
from app.services.studio_service import ItemOwnershipError, StudioService
from app.services.suggestion_cache import clear_suggestions
from app.utils.auth import get_current_user
from app.utils.errors import CodedHTTPException, http_error
from app.utils.garment_vocabulary import TYPES
from app.utils.rate_limit import rate_limit_by_user
from app.utils.redis_lock import get_redis
from app.utils.signed_urls import sign_image_url, sign_optional

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/selfie", tags=["Selfie"])

PENDING_TTL_SECONDS = 24 * 60 * 60
MAX_GARMENTS = 8
SELFIE_OUTFIT_NAME = "Mirror selfie"
_VALID_TYPES = frozenset(TYPES)


def _pending_key(user_id: UUID, selfie_id: UUID) -> str:
    return f"selfie:{user_id}:{selfie_id}"


class SelfieCandidate(BaseModel):
    id: UUID
    type: str
    name: str | None = None
    colors: list[str] = []
    thumbnail_url: str | None = None


class SelfieGarment(GarmentBox):
    type: str
    colors: list[str] = []
    # match: it is `match_item_id`. new: add it as an item. skip: not worth adding (the model
    # couldn't say what it is), though the user can still choose to add it.
    proposal: Literal["match", "new", "skip"]
    match_item_id: UUID | None = None
    confidence: float = 0.0
    candidates: list[SelfieCandidate] = []


class SelfieAnalyzeResponse(BaseModel):
    selfie_id: UUID
    image_url: str
    garments: list[SelfieGarment]


class NewGarment(GarmentBox):
    type: str = Field(default="unknown", max_length=50)


class SelfieConfirmRequest(BaseModel):
    selfie_id: UUID
    item_ids: list[UUID] = Field(default_factory=list, max_length=MAX_GARMENTS * 2)
    new_garments: list[NewGarment] = Field(default_factory=list, max_length=MAX_GARMENTS)


class SelfieConfirmResponse(BaseModel):
    outfit_id: UUID
    item_ids: list[UUID]
    new_item_ids: list[UUID]


def _require_vision() -> None:
    try:
        require_internal_ai("vision")
    except AIDisabledError as e:
        raise CodedHTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "AI_VISION_DISABLED", "AI vision is disabled"
        ) from e


async def _ready_items(db: DbSession, user_id: UUID) -> list[ClothingItem]:
    result = await db.execute(
        select(ClothingItem).where(
            ClothingItem.user_id == user_id,
            ClothingItem.status == ItemStatus.ready,
            ClothingItem.is_archived.is_(False),
        )
    )
    return list(result.scalars().all())


def _image_files(paths: dict[str, str]) -> dict[str, str | None]:
    """The stored files of a `process_and_store` result (it also carries the pHash)."""
    return {k: v for k, v in paths.items() if k.endswith("_path")}


def _read_bytes(image_service: ImageService, relative_path: str | None) -> bytes:
    if not relative_path:
        return b""
    path = image_service.get_image_path(relative_path)
    return path.read_bytes() if path.exists() else b""


@router.post("/analyze", response_model=SelfieAnalyzeResponse)
async def analyze_selfie(
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
    image: UploadFile = File(...),
) -> SelfieAnalyzeResponse:
    """Find the garments in a selfie and propose a match for each. Creates no items or outfits."""
    _require_vision()
    await rate_limit_by_user(current_user.id, "selfie-analyze", max_requests=6, window_seconds=60)

    image_service = ImageService()
    content = await _read_image_or_413(image)
    if not image_service.validate_image(content, image.content_type or "application/octet-stream"):
        raise CodedHTTPException(
            status.HTTP_400_BAD_REQUEST,
            "INVALID_IMAGE",
            "Invalid image file. Supported formats: JPEG, PNG, WebP, HEIC",
        )
    try:
        paths = await image_service.process_and_store(
            user_id=current_user.id,
            image_data=content,
            original_filename=image.filename or "selfie.jpg",
        )
    except ValueError as e:
        raise http_error(status.HTTP_400_BAD_REQUEST, e, "IMAGE_PROCESSING_FAILED") from e

    ai_endpoints = (
        await db.execute(
            select(UserPreference.ai_endpoints).where(UserPreference.user_id == current_user.id)
        )
    ).scalar_one_or_none()
    ai = AIService(endpoints=ai_endpoints)

    try:
        detected = await ai.detect_garments(
            image_service.get_image_path(paths["image_path"]), selfie=True
        )
    except Exception as e:
        image_service.delete_images(_image_files(paths))
        logger.error(f"Selfie garment detection failed: {e}")
        raise CodedHTTPException(
            status.HTTP_502_BAD_GATEWAY, "AI_UNREACHABLE", "The AI service could not be reached"
        ) from e
    detected = detected[:MAX_GARMENTS]

    owned = await _ready_items(db, current_user.id)
    shortlists = [shortlist(g.type, g.colors, owned) for g in detected]

    # Only garments with candidates go to the model; the rest are new (or skip) without asking.
    to_compare = [i for i, s in enumerate(shortlists) if s]
    matches: dict[int, tuple[UUID | None, float]] = {}
    if to_compare:
        try:
            comparisons = []
            for i in to_compare:
                g = detected[i]
                crop = await asyncio.to_thread(
                    image_service.crop_to_jpeg,
                    paths["image_path"],
                    g.left,
                    g.top,
                    g.width,
                    g.height,
                )
                thumbs = [
                    await asyncio.to_thread(
                        _read_bytes, image_service, c.thumbnail_path or c.image_path
                    )
                    for c in shortlists[i]
                ]
                comparisons.append(await asyncio.to_thread(compose_comparison, crop, thumbs))
            reply = await ai.match_garments(comparisons)
            picks = parse_matches(reply, [len(shortlists[i]) for i in to_compare])
            for i, pick in zip(to_compare, picks, strict=True):
                item_id = (
                    shortlists[i][pick.candidate_index].id
                    if pick.candidate_index is not None
                    else None
                )
                matches[i] = (item_id, pick.confidence)
        except Exception as e:
            # Detection worked, so the review screen is still useful: the user picks by hand.
            logger.error(f"Selfie garment matching failed, proposing all as new: {e}")

    selfie_id = uuid.uuid4()
    redis = await get_redis()
    await redis.set(
        _pending_key(current_user.id, selfie_id), json.dumps(paths), ex=PENDING_TTL_SECONDS
    )

    garments: list[SelfieGarment] = []
    for i, g in enumerate(detected):
        item_id, confidence = matches.get(i, (None, 0.0))
        if item_id is not None:
            proposal: Literal["match", "new", "skip"] = "match"
        elif g.type == "unknown":
            proposal = "skip"
        else:
            proposal = "new"
        garments.append(
            SelfieGarment(
                type=g.type,
                colors=g.colors,
                left=g.left,
                top=g.top,
                width=g.width,
                height=g.height,
                proposal=proposal,
                match_item_id=item_id,
                confidence=confidence,
                candidates=[
                    SelfieCandidate(
                        id=c.id,
                        type=c.type,
                        name=c.name,
                        colors=list(c.colors or []),
                        thumbnail_url=sign_optional(c.thumbnail_path, c.image_path),
                    )
                    for c in shortlists[i]
                ],
            )
        )

    return SelfieAnalyzeResponse(
        selfie_id=selfie_id,
        image_url=sign_image_url(paths.get("medium_path") or paths["image_path"]),
        garments=garments,
    )


@router.post("/confirm", response_model=SelfieConfirmResponse, status_code=status.HTTP_201_CREATED)
async def confirm_selfie(
    body: SelfieConfirmRequest,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> SelfieConfirmResponse:
    """Create the confirmed new items and save the look as an outfit worn today."""
    await rate_limit_by_user(current_user.id, "selfie-confirm", max_requests=10, window_seconds=60)
    if not body.item_ids and not body.new_garments:
        raise CodedHTTPException(
            status.HTTP_400_BAD_REQUEST, "ITEMS_REQUIRED", "Pick at least one item"
        )

    redis = await get_redis()
    key = _pending_key(current_user.id, body.selfie_id)
    raw = await redis.get(key)
    if raw is None:
        raise CodedHTTPException(
            status.HTTP_404_NOT_FOUND, "SELFIE_NOT_FOUND", "Selfie not found or expired"
        )
    paths: dict[str, str] = json.loads(raw)

    image_service = ImageService()
    item_service = ItemService(db)
    stored: list[dict[str, str]] = []
    created: list[ClothingItem] = []
    try:
        for garment in body.new_garments:
            try:
                crop = await asyncio.to_thread(
                    image_service.crop_to_jpeg,
                    paths["image_path"],
                    garment.left,
                    garment.top,
                    garment.width,
                    garment.height,
                )
                item_paths = await image_service.process_and_store(
                    user_id=current_user.id, image_data=crop, original_filename="selfie.jpg"
                )
            except ValueError as e:
                raise http_error(status.HTTP_400_BAD_REQUEST, e, "IMAGE_PROCESSING_FAILED") from e
            stored.append(item_paths)
            garment_type = garment.type if garment.type in _VALID_TYPES else "unknown"
            created.append(
                await item_service.create(
                    user_id=current_user.id,
                    item_data=ItemCreate(type=garment_type),
                    image_paths=item_paths,
                )
            )

        try:
            outfit = await StudioService(db).create_from_scratch(
                user=current_user,
                item_ids=list(dict.fromkeys(body.item_ids)),
                occasion=_default_occasion(current_user),
                name=SELFIE_OUTFIT_NAME,
                scheduled_for=None,
                mark_worn=True,
                source_item_id=None,
                new_items=created,
            )
        except ItemOwnershipError:
            raise CodedHTTPException(
                status.HTTP_403_FORBIDDEN,
                "OUTFIT_ITEM_OWNERSHIP",
                "One or more items do not belong to you",
            ) from None
        await db.commit()
    except Exception:
        await db.rollback()
        for item_paths in stored:
            image_service.delete_images(_image_files(item_paths))
        raise

    await redis.delete(key)
    image_service.delete_images(_image_files(paths))
    await _run_learning_safely(db, outfit.id, current_user.id)
    await clear_suggestions(current_user.id, outfit.occasion)
    await _start_tagging(db, item_service, image_service, created)

    return SelfieConfirmResponse(
        outfit_id=outfit.id,
        item_ids=[oi.item_id for oi in outfit.items],
        new_item_ids=[i.id for i in created],
    )
