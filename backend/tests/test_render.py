"""AI garment renders: queue/show/remove endpoints, worker job, display URL swap."""

from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.item import ClothingItem, ItemStatus
from app.schemas.item import ItemResponse
from app.services import render_service
from app.services.image_service import ImageService
from app.services.render_service import (
    RenderError,
    RenderQuotaError,
    request_render,
    run_render,
)


def _image(fmt="JPEG", size=(400, 600), color=(20, 20, 20)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


async def _make_item(db_session: AsyncSession, user, **overrides) -> ClothingItem:
    paths = await ImageService().process_and_store(user.id, _image(), "photo.jpg")
    item = ClothingItem(
        user_id=user.id,
        image_path=paths["image_path"],
        medium_path=paths["medium_path"],
        thumbnail_path=paths["thumbnail_path"],
        **{"type": "t-shirt", "status": ItemStatus.ready, **overrides},
    )
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    return item


@pytest.fixture
def render_on(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "codex_bridge_url", "http://bridge.test:8766")
    monkeypatch.setattr(settings, "codex_bridge_token", "tok")
    with patch("app.api.render.rate_limit_by_user", AsyncMock()):
        yield settings


@pytest.fixture
def fake_queue():
    pool = MagicMock()
    pool.enqueue_job = AsyncMock(return_value=object())
    pool.aclose = AsyncMock()
    with patch("app.api.render.create_pool", AsyncMock(return_value=pool)):
        yield pool


class TestQueue:
    @pytest.mark.asyncio
    async def test_disabled_without_bridge(
        self, client: AsyncClient, db_session, test_user, auth_headers
    ):
        item = await _make_item(db_session, test_user)
        with patch("app.api.render.rate_limit_by_user", AsyncMock()):
            response = await client.post(f"/api/v1/items/{item.id}/render", headers=auth_headers)
        assert response.status_code == 503
        assert response.json()["error_code"] == "RENDER_DISABLED"

    @pytest.mark.asyncio
    async def test_queues_without_touching_item_status(
        self, client: AsyncClient, db_session, test_user, auth_headers, render_on, fake_queue
    ):
        item = await _make_item(db_session, test_user)
        response = await client.post(f"/api/v1/items/{item.id}/render", headers=auth_headers)
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["render_status"] == "pending"
        assert body["status"] == "ready"
        args, kwargs = fake_queue.enqueue_job.await_args
        assert args == ("render_item_job", str(item.id))
        assert kwargs["_job_id"].startswith("render-")

        again = await client.post(f"/api/v1/items/{item.id}/render", headers=auth_headers)
        assert again.status_code == 409
        assert "RENDER_IN_PROGRESS" in again.text

    @pytest.mark.asyncio
    async def test_queue_failure_restores_previous_state(
        self, client: AsyncClient, db_session, test_user, auth_headers, render_on
    ):
        item = await _make_item(db_session, test_user, render_status="failed", render_error="old")
        item_id = item.id
        with patch("app.api.render.create_pool", AsyncMock(side_effect=OSError("down"))):
            response = await client.post(f"/api/v1/items/{item_id}/render", headers=auth_headers)
        assert response.status_code == 500
        db_session.expire_all()
        row = await db_session.get(ClothingItem, item_id)
        assert (row.render_status, row.render_error, row.render_job_id) == ("failed", "old", None)


class TestBulkQueue:
    @pytest.mark.asyncio
    async def test_queues_only_items_without_a_render(
        self, client: AsyncClient, db_session, test_user, auth_headers, render_on, fake_queue
    ):
        fresh = await _make_item(db_session, test_user)
        failed = await _make_item(db_session, test_user, render_status="failed", render_error="x")
        ready = await _make_item(
            db_session, test_user, render_status="ready", render_path="r.png", show_render=True
        )
        pending = await _make_item(db_session, test_user, render_status="pending")
        archived = await _make_item(db_session, test_user, is_archived=True)
        ids = [str(i.id) for i in (fresh, failed, ready, pending, archived)]
        failed_id = failed.id

        response = await client.post(
            "/api/v1/items/bulk/render", json={"item_ids": ids}, headers=auth_headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["queued"], body["already_done"], body["skipped"], body["failed"]) == (
            2,
            1,
            2,
            0,
        )
        queued = [c.args[1] for c in fake_queue.enqueue_job.await_args_list]
        assert queued == ids[:2]
        assert fake_queue.aclose.await_count == 1
        db_session.expire_all()
        row = await db_session.get(ClothingItem, failed_id)
        assert row.render_status == "pending" and row.render_error is None

    @pytest.mark.asyncio
    async def test_disabled_without_bridge(
        self, client: AsyncClient, db_session, test_user, auth_headers
    ):
        item = await _make_item(db_session, test_user)
        with patch("app.api.render.rate_limit_by_user", AsyncMock()):
            response = await client.post(
                "/api/v1/items/bulk/render", json={"item_ids": [str(item.id)]}, headers=auth_headers
            )
        assert response.status_code == 503

    @pytest.mark.asyncio
    async def test_queue_down_restores_items(
        self, client: AsyncClient, db_session, test_user, auth_headers, render_on
    ):
        item = await _make_item(db_session, test_user)
        item_id = item.id
        with patch("app.api.render.create_pool", AsyncMock(side_effect=OSError("down"))):
            response = await client.post(
                "/api/v1/items/bulk/render", json={"item_ids": [str(item_id)]}, headers=auth_headers
            )
        assert response.status_code == 200
        assert (response.json()["queued"], response.json()["failed"]) == (0, 1)
        db_session.expire_all()
        row = await db_session.get(ClothingItem, item_id)
        assert row.render_status is None and row.render_job_id is None


class TestJob:
    @pytest.mark.asyncio
    async def test_usage_limit_stops_the_rest_of_the_queue(self, db_session, test_user):
        items = [
            await _make_item(db_session, test_user, render_status="pending", render_job_id=f"j{n}")
            for n in range(3)
        ]
        ids = [i.id for i in items]
        png = _image("PNG")
        err = RenderQuotaError("Codex usage limit reached: try again at 2:34 AM")
        bridge = AsyncMock(side_effect=[png, err])
        with patch.object(render_service, "request_render", bridge):
            results = [await run_render(db_session, ids[n], f"j{n}") for n in range(3)]
        assert [r["status"] for r in results] == ["success", "error", "cancelled"]
        assert bridge.await_count == 2  # the third job never reached the bridge
        db_session.expire_all()
        rows = [await db_session.get(ClothingItem, i) for i in ids]
        assert rows[0].render_status == "ready"
        for row in rows[1:]:
            assert row.render_status == "failed" and "2:34 AM" in row.render_error
            assert row.render_job_id is None

    @pytest.mark.asyncio
    async def test_success_stores_render_and_shows_it(self, db_session, test_user):
        item = await _make_item(db_session, test_user, render_status="pending", render_job_id="j1")
        item_id, photo = item.id, item.image_path
        with patch.object(
            render_service, "request_render", AsyncMock(return_value=_image("PNG"))
        ) as call:
            result = await run_render(db_session, item_id, "j1")
        assert result == {"status": "success"}
        # The real photo is what gets sent.
        sent = call.await_args.args[0]
        assert Image.open(BytesIO(sent)).format == "JPEG"
        db_session.expire_all()
        row = await db_session.get(ClothingItem, item_id)
        assert row.render_status == "ready" and row.show_render is True
        assert row.render_path and row.render_thumbnail_path and row.render_medium_path
        assert row.image_path == photo and row.status == ItemStatus.ready
        assert ImageService().get_image_path(row.render_path).exists()

    @pytest.mark.asyncio
    async def test_failure_marks_only_the_render(self, db_session, test_user):
        item = await _make_item(db_session, test_user, render_status="pending", render_job_id="j1")
        item_id = item.id
        err = RenderError("Codex usage limit reached: try again at 2:34 AM")
        with patch.object(render_service, "request_render", AsyncMock(side_effect=err)):
            result = await run_render(db_session, item_id, "j1")
        assert result["status"] == "error"
        db_session.expire_all()
        row = await db_session.get(ClothingItem, item_id)
        assert row.render_status == "failed" and "2:34 AM" in row.render_error
        assert row.status == ItemStatus.ready and row.render_job_id is None

    @pytest.mark.asyncio
    async def test_orphaned_job_discards_its_result(self, db_session, test_user):
        item = await _make_item(db_session, test_user, render_status="pending", render_job_id="j1")
        item_id = item.id

        async def removed_meanwhile(_jpeg):
            await db_session.execute(
                ClothingItem.__table__.update()
                .where(ClothingItem.id == item_id)
                .values(render_job_id=None, render_status=None)
            )
            await db_session.commit()
            return _image("PNG")

        with patch.object(render_service, "request_render", removed_meanwhile):
            result = await run_render(db_session, item_id, "j1")
        assert result == {"status": "cancelled"}
        db_session.expire_all()
        row = await db_session.get(ClothingItem, item_id)
        assert row.render_path is None and row.render_status is None

    @pytest.mark.asyncio
    async def test_stale_job_id_does_nothing(self, db_session, test_user):
        item = await _make_item(db_session, test_user, render_status="pending", render_job_id="j2")
        call = AsyncMock()
        with patch.object(render_service, "request_render", call):
            assert await run_render(db_session, item.id, "j1") == {"status": "cancelled"}
        call.assert_not_awaited()


class TestRequestRender:
    @pytest.mark.asyncio
    async def test_maps_usage_limit_and_returns_png(self, monkeypatch):
        settings = get_settings()
        monkeypatch.setattr(settings, "codex_bridge_url", "http://bridge.test:8766")
        monkeypatch.setattr(settings, "codex_bridge_token", "tok")
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization")
            if seen.get("calls"):
                return httpx.Response(
                    429,
                    json={
                        "error": {
                            "type": "usage_limit",
                            "message": "hit your usage limit. try again at 2:34 AM",
                        }
                    },
                )
            seen["calls"] = 1
            return httpx.Response(200, content=b"png", headers={"content-type": "image/png"})

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            render_service.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )
        assert await request_render(b"jpeg") == b"png"
        assert seen["auth"] == "Bearer tok"
        with pytest.raises(RenderError, match="usage limit reached.*2:34 AM"):
            await request_render(b"jpeg")


class TestDisplayAndDelete:
    @pytest.mark.asyncio
    async def test_toggle_swaps_display_urls_and_delete_clears(
        self, client: AsyncClient, db_session, test_user, auth_headers
    ):
        item = await _make_item(db_session, test_user)
        item_id = item.id
        no_render = await client.patch(
            f"/api/v1/items/{item_id}/render/display", json={"show": True}, headers=auth_headers
        )
        assert no_render.status_code == 400 and "NO_RENDER" in no_render.text

        paths = await ImageService().process_and_store(test_user.id, _image("PNG"), "render.png")
        await db_session.execute(
            ClothingItem.__table__.update()
            .where(ClothingItem.id == item_id)
            .values(
                render_path=paths["image_path"],
                render_medium_path=paths["medium_path"],
                render_thumbnail_path=paths["thumbnail_path"],
                render_status="ready",
            )
        )
        await db_session.commit()
        db_session.expire_all()  # the API shares this session; drop the stale item

        shown = (
            await client.patch(
                f"/api/v1/items/{item_id}/render/display", json={"show": True}, headers=auth_headers
            )
        ).json()
        assert paths["thumbnail_path"] in shown["thumbnail_url"]
        assert paths["medium_path"] in shown["medium_url"]
        assert shown["photo_medium_url"] != shown["medium_url"]
        assert shown["render_medium_url"] == shown["medium_url"]

        hidden = (
            await client.patch(
                f"/api/v1/items/{item_id}/render/display",
                json={"show": False},
                headers=auth_headers,
            )
        ).json()
        assert paths["thumbnail_path"] not in hidden["thumbnail_url"]
        assert hidden["render_medium_url"] is not None

        deleted = await client.delete(f"/api/v1/items/{item_id}/render", headers=auth_headers)
        assert deleted.status_code == 200
        assert deleted.json()["render_status"] is None
        assert not ImageService().get_image_path(paths["image_path"]).exists()

    @pytest.mark.asyncio
    async def test_other_users_item_is_404(self, client: AsyncClient, auth_headers, render_on):
        response = await client.delete(f"/api/v1/items/{uuid4()}/render", headers=auth_headers)
        assert response.status_code == 404


def test_response_shows_photo_unless_render_ready_and_chosen():
    base = {
        "id": uuid4(),
        "user_id": uuid4(),
        "image_path": "u/p.jpg",
        "thumbnail_path": "u/p_t.jpg",
        "medium_path": "u/p_m.jpg",
        "type": "shirt",
        "status": "ready",
        "created_at": "2026-12-12T00:00:00Z",
        "updated_at": "2026-12-12T00:00:00Z",
        "render_path": "u/r.jpg",
        "render_thumbnail_path": "u/r_t.jpg",
        "render_medium_path": "u/r_m.jpg",
    }
    pending = ItemResponse.model_validate({**base, "render_status": "pending", "show_render": True})
    assert "p_t.jpg" in pending.thumbnail_url and pending.render_medium_url is None
    ready = ItemResponse.model_validate({**base, "render_status": "ready", "show_render": True})
    assert "r_t.jpg" in ready.thumbnail_url and "r.jpg" in ready.image_url
    assert "p_m.jpg" in ready.photo_medium_url


def test_outfit_and_pairing_cards_follow_the_render_choice():
    from types import SimpleNamespace

    from app.api.outfits import outfit_to_response

    item = ClothingItem(
        type="t-shirt",
        image_path="u/photo.jpg",
        thumbnail_path="u/photo_thumb.jpg",
        render_path="u/render.png",
        render_thumbnail_path="u/render_thumb.png",
        render_status="ready",
        show_render=True,
    )
    item.id = uuid4()
    assert item.display_thumbnail_path == "u/render_thumb.png"
    assert item.display_image_path == "u/render.png"

    outfit = MagicMock(
        items=[SimpleNamespace(item=item, position=0, layer_type=None)],
        feedback=None,
        source_item=None,
        family_ratings=[],
    )
    with patch("app.api.outfits.OutfitResponse") as response:
        outfit_to_response(outfit)  # type: ignore[arg-type]
    card = response.call_args.kwargs["items"][0]
    assert card.thumbnail_path == "u/render_thumb.png"
    assert card.image_path == "u/render.png"

    item.show_render = False
    assert item.display_thumbnail_path == "u/photo_thumb.jpg"
    assert item.display_image_path == "u/photo.jpg"
