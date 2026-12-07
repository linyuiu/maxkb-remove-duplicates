"""Persist task coverage thresholds and coverage of matching paragraph pairs."""

from alembic import op
import sqlalchemy as sa

revision = "0012"
down_revision = "0011"

COLUMNS = ("matched_chunks", "left_chunks", "right_chunks")


def result_tables():
    return op.get_bind().execute(sa.text("SELECT pairs_table FROM scan_result_storage")).scalars().all()


def upgrade():
    op.add_column("scan_tasks", sa.Column("min_coverage", sa.Float(), nullable=False, server_default="0.8"))
    for table in result_tables():
        for name in COLUMNS:
            op.add_column(table, sa.Column(name, sa.Integer()))


def downgrade():
    for table in result_tables():
        for name in reversed(COLUMNS):
            op.drop_column(table, name)
    op.drop_column("scan_tasks", "min_coverage")
