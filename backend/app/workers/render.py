from uuid import UUID

from app.services.render_service import run_render
from app.workers.db import get_db_session


async def render_item_job(ctx: dict, item_id: str) -> dict:
    db = get_db_session(ctx)
    try:
        return await run_render(db, UUID(item_id), ctx["job_id"])
    finally:
        await db.close()
