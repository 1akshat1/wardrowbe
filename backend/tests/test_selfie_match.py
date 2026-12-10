"""Logging an outfit from a mirror selfie: shortlist, comparison image, reply parser, endpoints."""

import json
from dataclasses import dataclass, field
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.item import ClothingItem, ItemStatus
from app.models.outfit import Outfit
from app.models.user import User
from app.services.ai_service import SELFIE_DETECTION_NOTE, AIService
from app.services.garment_detector import DetectedGarment
from app.services.image_service import ImageService
from app.services.selfie_matcher import (
    MAX_CANDIDATES,
    compose_comparison,
    parse_matches,
    shortlist,
)
from tests.identity_helpers import add_users_with_identities


class _FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)


@pytest.fixture(autouse=True)
def fake_redis():
    # The shared pool in redis_lock is bound to the first test's event loop.
    redis = _FakeRedis()
    with patch("app.api.selfie.get_redis", AsyncMock(return_value=redis)):
        yield redis


@dataclass(eq=False)
class _Item:
    type: str
    colors: list[str] = field(default_factory=list)
    wear_count: int = 0
    id: UUID = field(default_factory=uuid4)


class TestShortlist:
    def test_keeps_only_compatible_roles_and_ranks_type_then_colour_then_wears(self):
        navy_tee = _Item("t-shirt", ["navy"])
        navy_shirt = _Item("shirt", ["navy"], wear_count=9)
        white_shirt = _Item("shirt", ["white"])
        navy_shirt_worn = _Item("shirt", ["navy"], wear_count=20)
        jeans = _Item("jeans", ["navy"])
        hoodie = _Item("hoodie", ["navy"])  # mid layer: a top can be mistaken for one

        result = shortlist(
            "shirt", ["navy"], [navy_tee, navy_shirt, white_shirt, navy_shirt_worn, jeans, hoodie]
        )

        assert jeans not in result
        assert result[:3] == [navy_shirt_worn, navy_shirt, white_shirt]
        assert set(result[3:]) == {navy_tee, hoodie}

    def test_caps_the_list(self):
        items = [_Item("shirt") for _ in range(MAX_CANDIDATES + 4)]
        assert len(shortlist("shirt", [], items)) == MAX_CANDIDATES

    def test_unknown_type_falls_back_to_shared_colours_only(self):
        red = _Item("shoes", ["red"])
        blue = _Item("shirt", ["blue"])
        assert shortlist("unknown", ["red"], [red, blue]) == [red]
        assert shortlist("unknown", [], [red, blue]) == []

    def test_no_compatible_items_is_empty(self):
        assert shortlist("sneakers", ["white"], [_Item("shirt", ["white"])]) == []


class TestParseMatches:
    def test_reads_picks_in_order_and_converts_to_zero_based(self):
        reply = '{"matches": [{"garment": 2, "candidate": null, "confidence": 0.9}, {"garment": 1, "candidate": 3, "confidence": 0.8}]}'
        first, second = parse_matches(reply, [3, 2])
        assert first.candidate_index == 2 and first.confidence == 0.8
        assert second.candidate_index is None

    def test_out_of_range_and_garbage_mean_new(self):
        reply = (
            "Sure! "
            '{"matches": [{"garment": 1, "candidate": 7, "confidence": 0.9},'
            ' {"garment": 9, "candidate": 1, "confidence": 1}]}'
        )
        picks = parse_matches(reply, [3, 3])
        assert [p.candidate_index for p in picks] == [None, None]

    def test_an_unsure_pick_is_kept_so_an_owned_item_is_not_proposed_as_new(self):
        (pick,) = parse_matches(
            '{"matches": [{"garment": 1, "candidate": 2, "confidence": 0.2}]}', [3]
        )
        assert pick.candidate_index == 1 and pick.confidence == pytest.approx(0.2)

    def test_accepts_strings_and_percentages(self):
        (pick,) = parse_matches('[{"garment": "1", "candidate": "2", "confidence": 85}]', [2])
        assert pick.candidate_index == 1 and pick.confidence == pytest.approx(0.85)

    def test_unreadable_reply_is_all_new(self):
        assert [p.candidate_index for p in parse_matches("no idea", [2, 2])] == [None, None]


def _jpeg(size=(300, 500), color=(120, 120, 200)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


class TestComposeComparison:
    def test_makes_one_jpeg_with_the_crop_and_a_grid(self):
        out = compose_comparison(_jpeg(), [_jpeg((200, 200))] * 5)
        with Image.open(BytesIO(out)) as image:
            assert image.format == "JPEG"
            assert image.height >= 384
            assert image.width > 3 * 176

    def test_a_broken_thumbnail_leaves_a_blank_tile(self):
        out = compose_comparison(_jpeg(), [b"not an image", _jpeg((200, 200))])
        with Image.open(BytesIO(out)) as image:
            assert image.format == "JPEG"


async def _make_item(db_session: AsyncSession, user: User, **overrides) -> ClothingItem:
    paths = await ImageService().process_and_store(
        user_id=user.id, image_data=_jpeg((400, 600)), original_filename="test.jpg"
    )
    item = ClothingItem(
        user_id=user.id,
        image_path=paths["image_path"],
        medium_path=paths["medium_path"],
        thumbnail_path=paths["thumbnail_path"],
        image_hash=paths["image_hash"],
        **{"type": "shirt", "status": ItemStatus.ready, "colors": ["navy"], **overrides},
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


async def _other_user(db_session: AsyncSession) -> User:
    uid = uuid4()
    user = User(
        id=uid,
        external_id=f"other-{uid}",
        email=f"other-{uid}@example.com",
        display_name="Other",
        timezone="UTC",
        is_active=True,
        onboarding_completed=True,
        email_verified=True,
    )
    await add_users_with_identities(db_session, user)
    await db_session.commit()
    return user


def _selfie_file():
    return {"image": ("selfie.jpg", _jpeg((600, 1000)), "image/jpeg")}


SHIRT = DetectedGarment("shirt", ["navy"], 0.2, 0.15, 0.5, 0.3)
JEANS = DetectedGarment("jeans", ["blue"], 0.25, 0.45, 0.4, 0.4)
PHONE = DetectedGarment("unknown", [], 0.6, 0.1, 0.1, 0.1)


def _ai(detected, match_reply=None, match_error=None):
    return (
        patch.object(AIService, "detect_garments", AsyncMock(return_value=detected)),
        patch.object(
            AIService,
            "match_garments",
            AsyncMock(return_value=match_reply or "", side_effect=match_error),
        ),
    )


async def _counts(db_session: AsyncSession, user: User | UUID) -> tuple[int, int]:
    # Read the id before expiring, or it reloads lazily outside the event loop.
    user_id = user if isinstance(user, UUID) else user.id
    db_session.expire_all()
    items = (
        await db_session.execute(select(ClothingItem).where(ClothingItem.user_id == user_id))
    ).scalars()
    outfits = (await db_session.execute(select(Outfit).where(Outfit.user_id == user_id))).scalars()
    return len(list(items)), len(list(outfits))


class TestAnalyze:
    @pytest.mark.asyncio
    async def test_proposes_owned_match_and_new_and_writes_nothing(
        self, client: AsyncClient, db_session: AsyncSession, test_user, auth_headers
    ):
        shirt = await _make_item(db_session, test_user)
        await _make_item(db_session, test_user, type="shirt", is_archived=True)
        before = await _counts(db_session, test_user)
        detect, match = _ai(
            [SHIRT, JEANS, PHONE],
            '{"matches": [{"garment": 1, "candidate": 1, "confidence": 0.9}]}',
        )

        with detect as detect_mock, match as match_mock:
            response = await client.post(
                "/api/v1/selfie/analyze", files=_selfie_file(), headers=auth_headers
            )

        assert response.status_code == 200, response.text
        body = response.json()
        shirt_g, jeans_g, phone_g = body["garments"]
        assert shirt_g["proposal"] == "match" and shirt_g["match_item_id"] == str(shirt.id)
        # The archived shirt is never a candidate.
        assert [c["id"] for c in shirt_g["candidates"]] == [str(shirt.id)]
        assert jeans_g["proposal"] == "new" and jeans_g["candidates"] == []
        assert phone_g["proposal"] == "skip"
        assert detect_mock.await_args.kwargs == {"selfie": True}
        # Only the shirt had candidates, so only it went to the matcher.
        assert len(match_mock.await_args.args[0]) == 1
        assert body["image_url"].startswith("/api/v1/images/")
        assert await _counts(db_session, test_user) == before

    @pytest.mark.asyncio
    async def test_nothing_to_compare_skips_the_matching_call(
        self, client: AsyncClient, test_user, auth_headers
    ):
        detect, match = _ai([JEANS])
        with detect, match as match_mock:
            response = await client.post(
                "/api/v1/selfie/analyze", files=_selfie_file(), headers=auth_headers
            )
        assert response.status_code == 200
        assert response.json()["garments"][0]["proposal"] == "new"
        match_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_match_still_returns_garments_as_new(
        self, client: AsyncClient, db_session: AsyncSession, test_user, auth_headers
    ):
        await _make_item(db_session, test_user)
        detect, match = _ai([SHIRT], match_error=RuntimeError("bridge down"))
        with detect, match:
            response = await client.post(
                "/api/v1/selfie/analyze", files=_selfie_file(), headers=auth_headers
            )
        assert response.status_code == 200
        (garment,) = response.json()["garments"]
        assert garment["proposal"] == "new" and len(garment["candidates"]) == 1

    @pytest.mark.asyncio
    async def test_unreachable_detection_is_502(self, client: AsyncClient, auth_headers):
        with patch.object(
            AIService, "detect_garments", AsyncMock(side_effect=RuntimeError("down"))
        ):
            response = await client.post(
                "/api/v1/selfie/analyze", files=_selfie_file(), headers=auth_headers
            )
        assert response.status_code == 502

    def test_selfie_note_tells_the_model_to_keep_worn_garments(self):
        assert "WEARING" in SELFIE_DETECTION_NOTE


async def _analyze(client: AsyncClient, auth_headers, detected, reply="") -> dict:
    detect, match = _ai(detected, reply)
    with detect, match:
        response = await client.post(
            "/api/v1/selfie/analyze", files=_selfie_file(), headers=auth_headers
        )
    assert response.status_code == 200, response.text
    return response.json()


def _box(g: dict) -> dict:
    return {k: g[k] for k in ("left", "top", "width", "height")}


class TestConfirm:
    @pytest.mark.asyncio
    async def test_creates_only_new_items_and_one_worn_outfit(
        self, client: AsyncClient, db_session: AsyncSession, test_user, auth_headers
    ):
        shirt = await _make_item(db_session, test_user, wear_count=2)
        shirt_id = shirt.id
        analyzed = await _analyze(
            client,
            auth_headers,
            [SHIRT, JEANS],
            '{"matches": [{"garment": 1, "candidate": 1, "confidence": 0.9}]}',
        )
        jeans_g = analyzed["garments"][1]
        redis = MagicMock(enqueue_job=AsyncMock(return_value=MagicMock(job_id="j")))
        redis.aclose = AsyncMock()

        with (
            patch("app.api.split.settings", MagicMock(effective_ai_vision_enabled=True)),
            patch("app.api.split.create_pool", AsyncMock(return_value=redis)),
        ):
            response = await client.post(
                "/api/v1/selfie/confirm",
                json={
                    "selfie_id": analyzed["selfie_id"],
                    "item_ids": [str(shirt.id)],
                    "new_garments": [{**_box(jeans_g), "type": "jeans"}],
                },
                headers=auth_headers,
            )

        assert response.status_code == 201, response.text
        body = response.json()
        assert len(body["new_item_ids"]) == 1
        assert set(body["item_ids"]) == {str(shirt.id), body["new_item_ids"][0]}
        assert await _counts(db_session, test_user) == (2, 1)

        db_session.expire_all()
        refreshed = await db_session.get(ClothingItem, shirt_id)
        new_item = await db_session.get(ClothingItem, UUID(body["new_item_ids"][0]))
        assert refreshed.wear_count == 3 and refreshed.last_worn_at is not None
        assert new_item.type == "jeans" and new_item.wear_count == 1
        assert new_item.status == ItemStatus.processing
        assert redis.enqueue_job.await_count == 1

        # The pending selfie is used up.
        again = await client.post(
            "/api/v1/selfie/confirm",
            json={"selfie_id": analyzed["selfie_id"], "item_ids": [str(shirt_id)]},
            headers=auth_headers,
        )
        assert again.status_code == 404

    @pytest.mark.asyncio
    async def test_someone_elses_selfie_is_not_found(
        self, client: AsyncClient, db_session: AsyncSession, test_user, auth_headers, fake_redis
    ):
        shirt = await _make_item(db_session, test_user)
        other = await _other_user(db_session)
        selfie_id = uuid4()
        await fake_redis.set(f"selfie:{other.id}:{selfie_id}", json.dumps({"image_path": "x.jpg"}))

        response = await client.post(
            "/api/v1/selfie/confirm",
            json={"selfie_id": str(selfie_id), "item_ids": [str(shirt.id)]},
            headers=auth_headers,
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_a_foreign_item_is_forbidden_and_nothing_is_created(
        self, client: AsyncClient, db_session: AsyncSession, test_user, auth_headers
    ):
        other = await _other_user(db_session)
        theirs_id = (await _make_item(db_session, other)).id
        user_id = test_user.id
        analyzed = await _analyze(client, auth_headers, [JEANS])
        before = await _counts(db_session, user_id)

        with patch("app.api.split.settings", MagicMock(effective_ai_vision_enabled=False)):
            response = await client.post(
                "/api/v1/selfie/confirm",
                json={
                    "selfie_id": analyzed["selfie_id"],
                    "item_ids": [str(theirs_id)],
                    "new_garments": [_box(analyzed["garments"][0])],
                },
                headers=auth_headers,
            )

        assert response.status_code == 403
        assert await _counts(db_session, user_id) == before

    @pytest.mark.asyncio
    async def test_empty_choice_is_rejected(self, client: AsyncClient, auth_headers):
        response = await client.post(
            "/api/v1/selfie/confirm",
            json={"selfie_id": str(uuid4())},
            headers=auth_headers,
        )
        assert response.status_code == 400
