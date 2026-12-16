"""Find an item's product online ("Find online").

Two sources feed one review screen; nothing here writes to an item:

* fetch_product(url): the server reads a pasted product page itself and pulls the
  schema.org Product JSON-LD and OpenGraph tags (name, brand, price, photos).
* AI lookups via contrib/claude-bridge's /v1/lookup route, run as a worker job:
  - "guess": a web search from the item's own text (brand, name, tags, description)
    that returns candidate product links. It never sees the photo.
  - "read": reads a page the server could not (bot walls) and returns its text details.
  The bridge runs those with web tools only and no file access, so content from the
  web cannot reach anything on the machine.
"""

import json
import logging
import re
import time
from decimal import Decimal, InvalidOperation
from html import unescape
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from app.config import get_settings
from app.models.item import ClothingItem
from app.utils.safe_fetch import FetchError, safe_get

logger = logging.getLogger(__name__)

PAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGE_MAX_BYTES = 15 * 1024 * 1024
MAX_IMAGES = 8
MAX_CANDIDATES = 5
STATE_TTL_SECONDS = 3600
LookupMode = Literal["guess", "read"]


class ProductInfo(BaseModel):
    url: str
    name: str | None = None
    brand: str | None = None
    price: Decimal | None = None
    currency: str | None = None
    material: str | None = None
    description: str | None = None
    images: list[str] = Field(default_factory=list)
    # True when the server could not read the page (blocked or no product data).
    blocked: bool = False
    source: Literal["page", "ai"] = "page"


class Candidate(BaseModel):
    title: str
    url: str
    retailer: str | None = None
    price: str | None = None


class LookupError(Exception):
    """A lookup failure worth showing the user."""


# --- page parsing ----------------------------------------------------------------


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, list[str]] = {}
        self.ld_json: list[str] = []
        self.title = ""
        self._in_ld = False
        self._in_title = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, []).append(a["content"].strip())
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_ld, self._buffer = True, []
        elif tag == "title" and not self.title:
            self._in_title, self._buffer = True, []

    def handle_data(self, data: str) -> None:
        if self._in_ld or self._in_title:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_ld:
            self.ld_json.append("".join(self._buffer))
            self._in_ld = False
        elif tag == "title" and self._in_title:
            self.title = " ".join("".join(self._buffer).split())
            self._in_title = False


def _types(node: dict) -> set[str]:
    t = node.get("@type")
    values = t if isinstance(t, list) else [t]
    return {str(v).rsplit("/", 1)[-1] for v in values if v}


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _find_product(blocks: list[str]) -> dict | None:
    for raw in blocks:
        try:
            data = json.loads(raw.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        for node in _walk(data):
            if _types(node) & {"Product", "ProductGroup", "IndividualProduct"}:
                return node
    return None


def _text(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@value")
    if isinstance(value, list):
        value = next((v for v in value if isinstance(v, str | dict)), None)
        return _text(value)
    if value is None:
        return None
    text = " ".join(unescape(str(value)).split())
    return text or None


def _price(value: Any) -> Decimal | None:
    if value is None:
        return None
    cleaned = re.sub(r"[^\d.,]", "", str(value))
    if "," in cleaned and "." not in cleaned:
        cleaned = cleaned.replace(",", ".")
    cleaned = cleaned.replace(",", "")
    try:
        price = Decimal(cleaned)
    except InvalidOperation:
        return None
    return price if 0 < price < Decimal("100000") else None


def _offer_price(offers: Any) -> tuple[Decimal | None, str | None]:
    for offer in offers if isinstance(offers, list) else [offers]:
        if not isinstance(offer, dict):
            continue
        spec = offer.get("priceSpecification")
        spec = spec[0] if isinstance(spec, list) and spec else spec
        for source in (offer, spec if isinstance(spec, dict) else {}):
            price = _price(source.get("price") or source.get("lowPrice"))
            if price is not None:
                return price, _text(source.get("priceCurrency"))
    return None, None


def _image_urls(value: Any) -> list[str]:
    urls: list[str] = []
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, dict):
            entry = entry.get("contentUrl") or entry.get("url")
        if isinstance(entry, str) and entry.strip():
            urls.append(entry.strip())
    return urls


def _clip(text: str | None, limit: int) -> str | None:
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _strip_site(title: str | None) -> str | None:
    """Page titles often end in the shop's name ("Crew Tee | UNIQLO US"); drop that part."""
    if not title or " | " not in title:
        return title
    head = title.rsplit(" | ", 1)[0].strip()
    return head or title


def parse_product_html(html: str, page_url: str) -> ProductInfo:
    parser = _PageParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup: keep whatever was collected
        logger.debug("HTML parse stopped early for %s", page_url)
    meta = parser.meta

    def first(*keys: str) -> str | None:
        for key in keys:
            for value in meta.get(key, []):
                if value:
                    return _text(value)
        return None

    product = _find_product(parser.ld_json) or {}
    price, currency = _offer_price(product.get("offers"))
    if price is None:
        price = _price(first("product:price:amount", "og:price:amount", "price"))
        currency = currency or first("product:price:currency", "og:price:currency")

    images = _image_urls(product.get("image"))
    images += meta.get("og:image:secure_url", []) + meta.get("og:image", [])
    images += meta.get("twitter:image", [])
    seen: set[str] = set()
    absolute: list[str] = []
    for src in images:
        full = urljoin(page_url, unescape(src))
        if urlsplit(full).scheme in ("http", "https") and full not in seen:
            seen.add(full)
            absolute.append(full)

    info = ProductInfo(
        url=page_url,
        name=_clip(
            _text(product.get("name"))
            or _strip_site(first("og:title", "twitter:title") or parser.title),
            100,
        ),
        brand=_clip(
            _text(product.get("brand")) or first("product:brand", "og:brand", "brand"), 100
        ),
        price=price,
        currency=(currency or "").upper()[:3] or None,
        material=_clip(_text(product.get("material")), 200),
        description=_clip(
            _text(product.get("description")) or first("og:description", "description"), 600
        ),
        images=absolute[:MAX_IMAGES],
    )
    info.blocked = not (product or info.images or first("og:title"))
    return info


async def fetch_product(url: str) -> ProductInfo:
    """Read a product page. UnsafeURLError for links the server must not open; a page the
    site refuses or that carries no product data comes back with blocked=True."""
    try:
        page = await safe_get(url, max_bytes=PAGE_MAX_BYTES, accept="text/html,*/*;q=0.8")
    except FetchError as e:
        logger.info("Product page fetch failed for %s: %s", urlsplit(url).hostname, e)
        return ProductInfo(url=url.strip(), blocked=True)
    if "html" not in page.content_type and not page.body.lstrip()[:1] == b"<":
        return ProductInfo(url=page.url, blocked=True)
    html = page.body.decode("utf-8", errors="replace")
    return parse_product_html(html, page.url)


async def download_image(url: str) -> bytes:
    page = await safe_get(url, max_bytes=IMAGE_MAX_BYTES, accept="image/*")
    if not page.content_type.startswith("image/"):
        raise FetchError("That link is not an image")
    return page.body


# --- AI lookups ------------------------------------------------------------------


def _item_description(item: ClothingItem) -> str:
    lines = []
    for label, value in (
        ("Brand", item.brand),
        ("Name", item.name),
        ("Type", " ".join(v for v in (item.subtype, item.type) if v)),
        ("Colors", ", ".join(item.colors or []) or item.primary_color),
        ("Pattern", item.pattern),
        ("Material", item.material),
        ("Description", item.ai_description),
    ):
        if value:
            lines.append(f"{label}: {value}")
    return "\n".join(lines)


def build_prompt(mode: LookupMode, item: ClothingItem, url: str | None) -> str:
    if mode == "guess":
        return (
            "Find where this exact clothing item is sold online, preferring the brand's own "
            "product page, then large retailers. When the brand has regional sites, prefer "
            f"its store for {get_settings().lookup_region}.\n\n"
            f"{_item_description(item)}\n\n"
            "Search the web. Return only product pages you actually found in search results; "
            "never invent a URL. Reply with only JSON: "
            '{"candidates":[{"title":str,"url":str,"retailer":str,"price":str|null}]} '
            f"with at most {MAX_CANDIDATES} candidates, best match first. "
            'If nothing plausible turns up, reply {"candidates":[]}.'
        )
    return (
        f"Read this clothing product page: {url}\n"
        "If the page can't be read, search the web for the same product. Reply with only "
        'JSON: {"name":str|null,"brand":str|null,"price":number|null,"currency":str|null,'
        '"material":str|null,"description":str|null}. Material is the fabric composition '
        "as the page states it. Use null for anything the page does not state."
    )


def _extract_json(text: str) -> dict:
    """The first JSON object in the answer; models sometimes add prose or a source list."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            data, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise LookupError("The AI's answer could not be read")


def parse_guess(text: str) -> list[Candidate]:
    data = _extract_json(text)
    out: list[Candidate] = []
    seen: set[str] = set()
    for raw in data.get("candidates") or []:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        if urlsplit(url).scheme not in ("http", "https") or url in seen:
            continue
        seen.add(url)
        out.append(
            Candidate(
                title=_clip(_text(raw.get("title")), 200) or urlsplit(url).hostname or url,
                url=url,
                retailer=_clip(_text(raw.get("retailer")), 80),
                price=_clip(_text(raw.get("price")), 40),
            )
        )
    return out[:MAX_CANDIDATES]


def parse_read(text: str, url: str) -> ProductInfo:
    data = _extract_json(text)
    return ProductInfo(
        url=url,
        name=_clip(_text(data.get("name")), 100),
        brand=_clip(_text(data.get("brand")), 100),
        price=_price(data.get("price")),
        currency=((_text(data.get("currency")) or "").upper()[:3] or None),
        material=_clip(_text(data.get("material")), 200),
        description=_clip(_text(data.get("description")), 600),
        source="ai",
    )


async def request_lookup(prompt: str) -> str:
    settings = get_settings()
    if not settings.lookup_bridge_url:
        raise LookupError("AI lookup is not set up")
    headers = {"Content-Type": "application/json"}
    token = settings.lookup_bridge_token or settings.ai_api_key
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = settings.lookup_bridge_url.rstrip("/") + "/v1/lookup"
    try:
        async with httpx.AsyncClient(timeout=settings.lookup_timeout) as client:
            response = await client.post(url, json={"prompt": prompt}, headers=headers)
    except httpx.TimeoutException as e:
        raise LookupError("The AI lookup timed out") from e
    except httpx.HTTPError as e:
        raise LookupError("The AI lookup service can't be reached") from e
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200:
        message = (data.get("error") or {}).get("message") if isinstance(data, dict) else None
        raise LookupError(str(message or f"AI lookup error {response.status_code}"))
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, str):
        raise LookupError("The AI lookup returned nothing")
    return result


# --- job state (Redis, per item) -----------------------------------------------


def state_key(item_id: str) -> str:
    return f"product-lookup:{item_id}"


def new_state(mode: LookupMode, job_id: str, url: str | None) -> dict:
    return {
        "status": "pending",
        "mode": mode,
        "url": url,
        "job_id": job_id,
        "started_at": int(time.time()),
    }


async def save_state(redis, item_id: str, state: dict) -> None:
    await redis.set(state_key(item_id), json.dumps(state, default=str), ex=STATE_TTL_SECONDS)


async def load_state(redis, item_id: str) -> dict | None:
    raw = await redis.get(state_key(item_id))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None


async def run_lookup(
    redis, item: ClothingItem, mode: LookupMode, url: str | None, job_id: str
) -> dict:
    """Run one AI lookup and store its result; a newer job for the item wins."""
    item_id = str(item.id)
    state = await load_state(redis, item_id)
    if not state or state.get("job_id") != job_id:
        return {"status": "cancelled"}
    try:
        text = await request_lookup(build_prompt(mode, item, url))
        if mode == "guess":
            state["candidates"] = [c.model_dump() for c in parse_guess(text)]
        else:
            state["product"] = parse_read(text, url or "").model_dump(mode="json")
        state["status"] = "ready"
    except LookupError as e:
        state["status"] = "failed"
        state["error"] = str(e)
    except Exception:
        logger.exception("Product lookup failed for item %s", item_id)
        state["status"] = "failed"
        state["error"] = "The AI lookup failed"
    current = await load_state(redis, item_id)
    if current and current.get("job_id") == job_id:
        await save_state(redis, item_id, state)
    return {"status": state["status"]}
