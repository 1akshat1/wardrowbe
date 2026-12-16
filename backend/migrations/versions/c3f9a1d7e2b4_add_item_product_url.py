"""add product_url and render_source to clothing items

Revision ID: c3f9a1d7e2b4
Revises: b8e4d0f2a6c1
Create Date: 2026-12-16

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f9a1d7e2b4"
down_revision: str | None = "b8e4d0f2a6c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("clothing_items", sa.Column("product_url", sa.String(1000), nullable=True))
    # Who made the image in the render slots: "ai" (Codex) or "official" (product page).
    op.add_column("clothing_items", sa.Column("render_source", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("clothing_items", "render_source")
    op.drop_column("clothing_items", "product_url")
