"""Find online: page parsing, the private-address guard, AI lookups, and applying picks."""

import json
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.models.item import ClothingItem, ItemImage, ItemStatus
from app.services import product_lookup
from app.services.image_service import ImageService
from app.services.product_lookup import (
    LookupError,
    parse_guess,
    parse_product_html,
    parse_read,
    run_lookup,
)
from app.utils import safe_fetch
from app.utils.safe_fetch import FetchError, UnsafeURLError, check_public_url, safe_get

PUBLIC_IP = "93.184.216.34"

LD_PAGE = """<html><head><title>Ignored | Shop</title>
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
 {"@type":"BreadcrumbList"},
 {"@type":"Product","name":"Organic Crew Tee","brand":{"@type":"Brand","name":"Everlane"},
  "description":"A soft &amp; heavy tee.","material":"100% organic cotton",
  "image":["/img/a.jpg",{"url":"https://cdn.shop.test/b.jpg"}],
  "offers":[{"@type":"Offer","price":"30.00","priceCurrency":"usd"}]}]}</script>
<meta property="og:image" content="https://cdn.shop.test/b.jpg">
</head><body></body></html>"""

OG_PAGE = """<html><head>
<meta property="og:title" content="AIRism Cotton Crew Neck T-Shirt | UNIQLO US">
<meta property="og:image" content="https://image.uniqlo.test/main.jpg">
<meta property="product:price:amount" content="19,90">
<meta property="product:price:currency" content="EUR">
<meta name="description" content="Smooth AIRism lining.">
</head></html>"""


def _image(color=(200, 30, 30)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (300, 400), color).save(buf, format="JPEG")
    return buf.getvalue()


async def _make_item(db_session, user, **overrides) -> ClothingItem:
    paths = await ImageService().process_and_store(user.id, _image((10, 10, 10)), "photo.jpg")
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
def public_dns(monkeypatch):
    """Every host resolves to a public address unless the test maps it."""
    table: dict[str, set[str]] = {}

    async def resolve(host, port):
        return table.get(host, {PUBLIC_IP})

    monkeypatch.setattr(safe_fetch, "_resolve", resolve)
    return table


@pytest.fixture
def no_rate_limit():
    with patch("app.api.product_lookup.rate_limit_by_user", AsyncMock()):
        yield


class TestParse:
    def test_json_ld_product_wins(self):
        info = parse_product_html(LD_PAGE, "https://shop.test/p/tee")
        assert info.name == "Organic Crew Tee"
        assert info.brand == "Everlane"
        assert info.price == Decimal("30.00")
        assert info.currency == "USD"
        assert info.material == "100% organic cotton"
        assert info.description == "A soft & heavy tee."
        assert info.images == ["https://shop.test/img/a.jpg", "https://cdn.shop.test/b.jpg"]
        assert not info.blocked

    def test_opengraph_only_page(self):
        info = parse_product_html(OG_PAGE, "https://uniqlo.test/p")
        assert info.name == "AIRism Cotton Crew Neck T-Shirt"
        assert info.price == Decimal("19.90")
        assert info.currency == "EUR"
        assert info.images == ["https://image.uniqlo.test/main.jpg"]
        assert info.description == "Smooth AIRism lining."
        assert not info.blocked

    def test_junk_html_is_blocked(self):
        info = parse_product_html("<html><title>Access denied</title><<<>>", "https://x.test")
        assert info.blocked
        assert info.images == []

    def test_broken_json_ld_falls_back(self):
        page = '<script type="application/ld+json">{not json</script>' + OG_PAGE
        assert parse_product_html(page, "https://x.test").name.startswith("AIRism")


class TestGuard:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "10.0.0.5",
            "172.17.0.1",
            "192.168.1.27",
            "100.101.102.103",
            "169.254.1.1",
            "::1",
            "::ffff:127.0.0.1",
        ],
    )
    async def test_private_addresses_refused(self, public_dns, address):
        public_dns["evil.test"] = {address}
        with pytest.raises(UnsafeURLError):
            await check_public_url("https://evil.test/x")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "file:///etc/passwd",
            "ftp://shop.test/x",
            "https://user:pw@shop.test/",
            "https://shop.test:8443/x",
            "http://shop.test:6379/",
        ],
    )
    async def test_bad_urls_refused(self, public_dns, url):
        with pytest.raises(UnsafeURLError):
            await check_public_url(url)

    @pytest.mark.asyncio
    async def test_one_private_address_among_public_is_refused(self, public_dns):
        public_dns["mixed.test"] = {PUBLIC_IP, "10.0.0.1"}
        with pytest.raises(UnsafeURLError):
            await check_public_url("https://mixed.test/")

    @pytest.mark.asyncio
    async def test_redirect_to_private_address_refused(self, public_dns):
        public_dns["internal.test"] = {"172.17.0.1"}
        seen = []

        def handler(request: httpx.Request):
            seen.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://internal.test/v1/models"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(UnsafeURLError):
                await safe_get("https://shop.test/p", max_bytes=1000, client=client)
        assert seen == ["https://shop.test/p"]

    @pytest.mark.asyncio
    async def test_follows_public_redirect_and_caps_size(self, public_dns):
        def handler(request: httpx.Request):
            if request.url.path == "/old":
                return httpx.Response(301, headers={"location": "/new"})
            return httpx.Response(200, content=b"x" * 50, headers={"content-type": "text/html"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            page = await safe_get("https://shop.test/old", max_bytes=100, client=client)
            assert page.url == "https://shop.test/new"
            with pytest.raises(FetchError):
                await safe_get("https://shop.test/old", max_bytes=10, client=client)

    @pytest.mark.asyncio
    async def test_blocked_page_comes_back_blocked(self, public_dns):
        with patch.object(
            product_lookup, "safe_get", AsyncMock(side_effect=FetchError("403", 403))
        ):
            info = await product_lookup.fetch_product("https://shop.test/p")
        assert info.blocked
        assert info.url == "https://shop.test/p"


class TestAIParsing:
    def test_guess_keeps_only_http_links_and_dedupes(self):
        text = (
            "Here you go:\n```json\n"
            + json.dumps(
                {
                    "candidates": [
                        {"title": "Tee", "url": "https://a.test/1", "retailer": "A"},
                        {"title": "Dup", "url": "https://a.test/1"},
                        {"title": "Bad", "url": "javascript:alert(1)"},
                        {"url": "https://b.test/2"},
                    ]
                }
            )
            + "\n```"
        )
        found = parse_guess(text)
        assert [c.url for c in found] == ["https://a.test/1", "https://b.test/2"]
        assert found[1].title == "b.test"

    def test_read_parses_fields(self):
        info = parse_read(
            '{"name":"Tee","brand":"X","price":"$25","material":"cotton"}', "https://a.test"
        )
        assert (info.name, info.brand, info.price, info.source) == ("Tee", "X", Decimal("25"), "ai")

    def test_trailing_source_list_is_ignored(self):
        text = '{"candidates":[{"title":"T","url":"https://u.test/p"}]}\n\nSources:\n- [T](https://u.test/p) {x}'
        assert [c.url for c in parse_guess(text)] == ["https://u.test/p"]

    def test_unreadable_answer_raises(self):
        with pytest.raises(LookupError):
            parse_guess("no json here")


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)

    async def aclose(self):
        pass


class TestJob:
    @pytest.mark.asyncio
    async def test_guess_prompt_is_text_only_and_result_is_stored(self, db_session, test_user):
        item = await _make_item(db_session, test_user, brand="Uniqlo", name="AIRism tee")
        redis = FakeRedis()
        await product_lookup.save_state(
            redis, str(item.id), product_lookup.new_state("guess", "j1", None)
        )
        answer = (
            '{"candidates":[{"title":"AIRism","url":"https://uniqlo.test/p","retailer":"Uniqlo"}]}'
        )
        with patch.object(product_lookup, "request_lookup", AsyncMock(return_value=answer)) as call:
            result = await run_lookup(redis, item, "guess", None, "j1")
        prompt = call.await_args.args[0]
        assert "Brand: Uniqlo" in prompt and "Name: AIRism tee" in prompt
        assert item.image_path not in prompt
        assert result == {"status": "ready"}
        state = await product_lookup.load_state(redis, str(item.id))
        assert state["candidates"][0]["url"] == "https://uniqlo.test/p"

    @pytest.mark.asyncio
    async def test_replaced_job_does_not_overwrite(self, db_session, test_user):
        item = await _make_item(db_session, test_user)
        redis = FakeRedis()
        await product_lookup.save_state(
            redis, str(item.id), product_lookup.new_state("guess", "new", None)
        )
        with patch.object(product_lookup, "request_lookup", AsyncMock()) as call:
            assert await run_lookup(redis, item, "guess", None, "old") == {"status": "cancelled"}
        call.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bridge_failure_is_recorded(self, db_session, test_user):
        item = await _make_item(db_session, test_user)
        redis = FakeRedis()
        await product_lookup.save_state(
            redis, str(item.id), product_lookup.new_state("read", "j", "https://a.test")
        )
        with patch.object(
            product_lookup, "request_lookup", AsyncMock(side_effect=LookupError("timed out"))
        ):
            await run_lookup(redis, item, "read", "https://a.test", "j")
        state = await product_lookup.load_state(redis, str(item.id))
        assert (state["status"], state["error"]) == ("failed", "timed out")


class TestEndpoints:
    @pytest.mark.asyncio
    async def test_link_lookup_returns_preview_and_writes_nothing(
        self, client: AsyncClient, db_session, test_user, auth_headers, public_dns, no_rate_limit
    ):
        item = await _make_item(db_session, test_user)
        fetched = safe_fetch.Fetched("https://shop.test/p", 200, "text/html", LD_PAGE.encode())
        with patch.object(product_lookup, "safe_get", AsyncMock(return_value=fetched)):
            response = await client.post(
                f"/api/v1/items/{item.id}/lookup/link",
                json={"url": "https://shop.test/p"},
                headers=auth_headers,
            )
        assert response.status_code == 200
        assert response.json()["brand"] == "Everlane"
        await db_session.refresh(item)
        assert item.brand is None

    @pytest.mark.asyncio
    async def test_link_lookup_refuses_private_address(
        self, client: AsyncClient, db_session, test_user, auth_headers, public_dns, no_rate_limit
    ):
        item = await _make_item(db_session, test_user)
        public_dns["router.test"] = {"192.168.1.1"}
        response = await client.post(
            f"/api/v1/items/{item.id}/lookup/link",
            json={"url": "http://router.test/admin"},
            headers=auth_headers,
        )
        assert response.status_code == 400
        assert response.json()["error_code"] == "UNSAFE_URL"

    @pytest.mark.asyncio
    async def test_ai_lookup_disabled_without_bridge(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "lookup_bridge_url", None)
        item = await _make_item(db_session, test_user)
        response = await client.post(
            f"/api/v1/items/{item.id}/lookup/ai", json={"mode": "guess"}, headers=auth_headers
        )
        assert response.status_code == 503

    @pytest.mark.asyncio
    async def test_ai_lookup_queues_and_polls(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "lookup_bridge_url", "http://bridge.test:8765")
        item = await _make_item(db_session, test_user)
        redis = FakeRedis()
        redis.enqueue_job = AsyncMock(return_value=object())
        with patch("app.api.product_lookup.create_pool", AsyncMock(return_value=redis)):
            response = await client.post(
                f"/api/v1/items/{item.id}/lookup/ai", json={"mode": "guess"}, headers=auth_headers
            )
            assert response.status_code == 202
            args = redis.enqueue_job.await_args
            assert args.args[:3] == ("product_lookup_job", str(item.id), "guess")
            assert args.kwargs["_queue_name"] == "arq:tagging"
            poll = await client.get(f"/api/v1/items/{item.id}/lookup/ai", headers=auth_headers)
        assert poll.json()["status"] == "pending"

    @pytest.mark.asyncio
    async def test_ai_read_refuses_private_address(
        self,
        client: AsyncClient,
        db_session,
        test_user,
        auth_headers,
        no_rate_limit,
        monkeypatch,
        public_dns,
    ):
        monkeypatch.setattr(get_settings(), "lookup_bridge_url", "http://bridge.test:8765")
        public_dns["octoprint.test"] = {"100.64.0.7"}
        item = await _make_item(db_session, test_user)
        with patch("app.api.product_lookup.create_pool", AsyncMock()) as pool:
            response = await client.post(
                f"/api/v1/items/{item.id}/lookup/ai",
                json={"mode": "read", "url": "https://octoprint.test/api"},
                headers=auth_headers,
            )
        assert response.status_code == 400
        assert response.json()["error_code"] == "UNSAFE_URL"
        pool.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_product_url_must_be_http(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit
    ):
        item = await _make_item(db_session, test_user)
        bad = {"product_url": "javascript:alert(1)"}
        apply = await client.post(
            f"/api/v1/items/{item.id}/lookup/apply", json=bad, headers=auth_headers
        )
        edit = await client.patch(f"/api/v1/items/{item.id}", json=bad, headers=auth_headers)
        assert apply.status_code == 422 and edit.status_code == 422

    @pytest.mark.asyncio
    async def test_read_mode_needs_url(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit
    ):
        item = await _make_item(db_session, test_user)
        response = await client.post(
            f"/api/v1/items/{item.id}/lookup/ai", json={"mode": "read"}, headers=auth_headers
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_apply_writes_only_sent_fields_and_photos(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit
    ):
        item = await _make_item(db_session, test_user, name="My tee", notes="keep me")
        photo = _image()
        with patch("app.api.product_lookup.download_image", AsyncMock(return_value=photo)) as dl:
            response = await client.post(
                f"/api/v1/items/{item.id}/lookup/apply",
                json={
                    "brand": "Everlane",
                    "purchase_price": "30.00",
                    "product_url": "https://shop.test/p",
                    "image_urls": ["https://cdn.shop.test/a.jpg"],
                    "display_image_url": "https://cdn.shop.test/a.jpg",
                },
                headers=auth_headers,
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert dl.await_count == 1  # one download for a photo used twice
        assert (body["images_added"], body["images_failed"], body["display_set"]) == (1, 0, True)
        data = body["item"]
        assert data["name"] == "My tee" and data["notes"] == "keep me"
        assert data["brand"] == "Everlane" and data["product_url"] == "https://shop.test/p"
        assert data["render_source"] == "official" and data["show_render"] is True
        assert len(data["additional_images"]) == 1
        rows = (
            (await db_session.execute(select(ItemImage).where(ItemImage.item_id == item.id)))
            .scalars()
            .all()
        )
        assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_apply_refuses_display_while_render_pending(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit
    ):
        item = await _make_item(
            db_session, test_user, render_status="pending", render_job_id="render-x"
        )
        with patch("app.api.product_lookup.download_image", AsyncMock(return_value=_image())) as dl:
            response = await client.post(
                f"/api/v1/items/{item.id}/lookup/apply",
                json={"brand": "X", "display_image_url": "https://cdn.shop.test/a.jpg"},
                headers=auth_headers,
            )
        assert response.status_code == 409
        dl.assert_not_awaited()
        await db_session.refresh(item)
        assert item.brand is None and item.render_job_id == "render-x"

    @pytest.mark.asyncio
    async def test_apply_counts_failed_downloads(
        self, client: AsyncClient, db_session, test_user, auth_headers, no_rate_limit
    ):
        item = await _make_item(db_session, test_user)
        failing = AsyncMock(side_effect=[UnsafeURLError("private"), b"not an image"])
        with patch("app.api.product_lookup.download_image", failing):
            response = await client.post(
                f"/api/v1/items/{item.id}/lookup/apply",
                json={"image_urls": ["https://a.test/1.jpg", "https://a.test/2.jpg"]},
                headers=auth_headers,
            )
        assert response.status_code == 200
        assert (response.json()["images_added"], response.json()["images_failed"]) == (0, 2)


def test_worker_registers_lookup_job():
    from app.workers.worker import WorkerSettings

    names = [getattr(f, "name", getattr(f, "__name__", None)) for f in WorkerSettings.functions]
    assert "product_lookup_job" in names
