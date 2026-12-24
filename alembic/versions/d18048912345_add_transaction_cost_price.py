"""add cost_price snapshot column to transactions

Revision ID: d18048912345
Revises: c17937901234
Create Date: 2026-12-24 15:08:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "d18048912345"
down_revision: Union[str, None] = "c17937901234"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("transactions"):
        return
    cols = {c["name"] for c in inspector.get_columns("transactions")}
    if "cost_price" not in cols:
        op.add_column("transactions", sa.Column("cost_price", sa.Numeric(12, 2), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("transactions"):
        return
    cols = {c["name"] for c in inspector.get_columns("transactions")}
    if "cost_price" in cols:
        op.drop_column("transactions", "cost_price")
