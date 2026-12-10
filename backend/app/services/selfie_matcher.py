"""Matches garments seen in a selfie to items the user already owns.

Three steps, kept apart so each can be tested without the network: pick a short list of owned
items that could be the garment (`shortlist`), draw the garment beside its numbered candidates
in one picture (`compose_comparison`), and read the vision model's choice (`parse_matches`).
Nothing here touches the database or the network.
"""

import io
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.utils.garment_vocabulary import ITEM_ROLE

logger = logging.getLogger(__name__)

MAX_CANDIDATES = 6
# Below this the review screen asks the user to check the pick rather than trust it.
UNSURE_BELOW = 0.5

# Detector and tagger don't always agree on neighbouring types (a hoodie read as a sweatshirt,
# an overshirt as a jacket), so a garment is compared against every role it is often mistaken for.
_COMPATIBLE_ROLES: dict[str, frozenset[str]] = {
    "base_top": frozenset({"base_top", "mid_layer"}),
    "mid_layer": frozenset({"base_top", "mid_layer", "outer_layer"}),
    "outer_layer": frozenset({"outer_layer", "mid_layer", "suit"}),
    "suit": frozenset({"suit", "outer_layer"}),
    "bottom": frozenset({"bottom"}),
    "full_body": frozenset({"full_body"}),
    "footwear": frozenset({"footwear"}),
    "legwear": frozenset({"legwear", "bottom"}),
    "socks": frozenset({"socks"}),
    "neckwear": frozenset({"neckwear", "accessory"}),
    "accessory": frozenset({"accessory", "neckwear"}),
}

CROP_HEIGHT = 384
TILE = 176
GRID_COLUMNS = 3
GAP = 8
LABEL_SIZE = 30


class CandidateItem(Protocol):
    id: UUID
    type: str
    colors: list[str]
    wear_count: int


@dataclass(frozen=True)
class GarmentMatch:
    """The model's pick for one garment: a candidate's position (0-based) or None for new."""

    candidate_index: int | None
    confidence: float


def compatible_roles(garment_type: str) -> frozenset[str] | None:
    """Roles an owned item may have to be this garment; None means any (type unknown)."""
    role = ITEM_ROLE.get(garment_type)
    if role is None:
        return None
    return _COMPATIBLE_ROLES.get(role, frozenset({role}))


def shortlist(
    garment_type: str,
    garment_colors: Sequence[str],
    items: Sequence[CandidateItem],
    limit: int = MAX_CANDIDATES,
) -> list[CandidateItem]:
    """The owned items most likely to be this garment, best first.

    Callers pass only the user's ready, non-archived items. Ranked by exact type, then by how
    many colours they share, then by how often they're worn (a favourite is a likelier match).
    """
    roles = compatible_roles(garment_type)
    wanted = set(garment_colors)
    pool = [i for i in items if roles is None or ITEM_ROLE.get(i.type) in roles]

    def rank(item: CandidateItem) -> tuple[int, int, int]:
        same_type = 1 if item.type == garment_type else 0
        shared = len(wanted & set(item.colors or []))
        return (same_type, shared, item.wear_count or 0)

    ranked = sorted(pool, key=rank, reverse=True)
    if roles is None:
        # With no type to go on, only colour can narrow it; items sharing none are noise.
        ranked = [i for i in ranked if wanted & set(i.colors or [])]
    return ranked[:limit]


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1 has no sized default font
        return ImageFont.load_default()


def _fit(image: Image.Image, box: tuple[int, int]) -> Image.Image:
    image = ImageOps.exif_transpose(image).convert("RGB")
    return ImageOps.pad(image, box, color=(255, 255, 255))


def compose_comparison(crop_jpeg: bytes, candidate_images: Sequence[bytes]) -> bytes:
    """One JPEG: the worn garment on the left, numbered candidate photos (1..n) on the right.

    A single picture per garment keeps the request to one image each, which matters for
    endpoints that charge a round trip per image.
    """
    rows = max(1, -(-len(candidate_images) // GRID_COLUMNS))
    grid_w = GRID_COLUMNS * TILE + (GRID_COLUMNS - 1) * GAP
    grid_h = rows * TILE + (rows - 1) * GAP
    height = max(CROP_HEIGHT, grid_h)

    with Image.open(io.BytesIO(crop_jpeg)) as raw:
        crop = ImageOps.exif_transpose(raw).convert("RGB")
        crop.thumbnail((CROP_HEIGHT, CROP_HEIGHT), Image.Resampling.LANCZOS)

    divider = 6
    width = crop.width + GAP * 2 + divider + grid_w
    canvas = Image.new("RGB", (width, height), (255, 255, 255))
    canvas.paste(crop, (0, (height - crop.height) // 2))
    draw = ImageDraw.Draw(canvas)
    line_x = crop.width + GAP
    draw.rectangle((line_x, 0, line_x + divider - 1, height), fill=(30, 30, 30))

    font = _font(LABEL_SIZE - 8)
    grid_x = line_x + divider + GAP
    for index, data in enumerate(candidate_images):
        row, col = divmod(index, GRID_COLUMNS)
        x = grid_x + col * (TILE + GAP)
        y = row * (TILE + GAP)
        try:
            with Image.open(io.BytesIO(data)) as thumb:
                canvas.paste(_fit(thumb, (TILE, TILE)), (x, y))
        except Exception as e:  # a missing thumbnail leaves a blank tile, not a failed match
            logger.warning(f"Could not draw candidate {index + 1}: {e}")
        draw.rectangle((x, y, x + LABEL_SIZE, y + LABEL_SIZE), fill=(220, 30, 30))
        draw.text((x + 8, y + 3), str(index + 1), fill=(255, 255, 255), font=font)

    output = io.BytesIO()
    canvas.save(output, format="JPEG", quality=85)
    return output.getvalue()


_JSON_OPENER = re.compile(r"[\[{]")


def _json_values(text: str) -> list[object]:
    decoder = json.JSONDecoder()
    values: list[object] = []
    position = 0
    while match := _JSON_OPENER.search(text, position):
        try:
            value, position = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            position = match.start() + 1
            continue
        values.append(value)
    return values


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _as_confidence(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        number = float(value)
    except ValueError:
        return 0.0
    if number != number:
        return 0.0
    if number > 1:  # a percentage
        number /= 100
    return min(max(number, 0.0), 1.0)


def parse_matches(response_text: str, candidate_counts: Sequence[int]) -> list[GarmentMatch]:
    """One match per garment, in order. A null, unreadable or out-of-range pick means "new".

    `candidate_counts[i]` is how many candidates garment i+1 was shown; the model numbers both
    garments and candidates from 1.
    """
    picks: dict[int, GarmentMatch] = {}
    for value in _json_values(response_text):
        entries = value.get("matches") if isinstance(value, dict) else value
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            garment = _as_int(entry.get("garment"))
            if garment is None or not 1 <= garment <= len(candidate_counts):
                continue
            candidate = _as_int(entry.get("candidate"))
            confidence = _as_confidence(entry.get("confidence"))
            if candidate is None or not 1 <= candidate <= candidate_counts[garment - 1]:
                picks[garment - 1] = GarmentMatch(None, confidence if candidate is None else 0.0)
            else:
                # Even an unsure pick is kept: proposing "new" for a garment the user already
                # owns is how duplicates get in. The review screen flags it as unsure instead.
                picks[garment - 1] = GarmentMatch(candidate - 1, confidence)
    return [picks.get(i, GarmentMatch(None, 0.0)) for i in range(len(candidate_counts))]
