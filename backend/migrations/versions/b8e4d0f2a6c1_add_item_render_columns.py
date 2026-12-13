"""add AI render columns to clothing items

Revision ID: b8e4d0f2a6c1
Revises: a7d3c9e1f5b2
Create Date: 2026-12-12

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8e4d0f2a6c1"
down_revision: str | None = "a7d3c9e1f5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("clothing_items", sa.Column("render_path", sa.String(500), nullable=True))
    op.add_column("clothing_items", sa.Column("render_medium_path", sa.String(500), nullable=True))
    op.add_column(
        "clothing_items", sa.Column("render_thumbnail_path", sa.String(500), nullable=True)
    )
    op.add_column("clothing_items", sa.Column("render_status", sa.String(16), nullable=True))
    op.add_column("clothing_items", sa.Column("render_error", sa.String(500), nullable=True))
    op.add_column("clothing_items", sa.Column("render_job_id", sa.String(64), nullable=True))
    op.add_column(
        "clothing_items",
        sa.Column("show_render", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    for column in (
        "show_render",
        "render_job_id",
        "render_error",
        "render_status",
        "render_thumbnail_path",
        "render_medium_path",
        "render_path",
    ):
        op.drop_column("clothing_items", column)
