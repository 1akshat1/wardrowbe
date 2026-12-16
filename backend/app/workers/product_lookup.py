from uuid import UUID

from sqlalchemy import select

from app.models.item import ClothingItem
from app.services.product_lookup import run_lookup
from app.workers.db import get_db_session


async def product_lookup_job(ctx: dict, item_id: str, mode: str, url: str | None = None) -> dict:
    db = get_db_session(ctx)
    try:
        item = (
            await db.execute(select(ClothingItem).where(ClothingItem.id == UUID(item_id)))
        ).scalar_one_or_none()
        if item is None:
            return {"status": "missing"}
        return await run_lookup(ctx["redis"], item, mode, url, ctx["job_id"])
    finally:
        await db.close()
