"""Persist incremental text timings and reuse indexed features by paragraph."""

from hashlib import sha256

from alembic import op
import sqlalchemy as sa

revision = "0016"
down_revision = "0015"


def term_tables():
    rows = op.get_bind().execute(sa.text("SELECT run_id FROM scan_result_storage")).scalars().all()
    return [f"scan_terms_{sha256(run_id.encode()).hexdigest()[:32]}" for run_id in rows]


def upgrade():
    op.add_column("scan_text_refinements", sa.Column("timing", sa.JSON(), nullable=True))
    for term in term_tables():
        op.create_index(f"{term}_anchor", term, ["paragraph_id"])
        op.drop_index(f"{term}_exact", table_name=term)


def downgrade():
    for term in term_tables():
        op.create_index(f"{term}_exact", term, ["paragraph_id"], postgresql_where=sa.text("term < 'f'"))
        op.drop_index(f"{term}_anchor", table_name=term)
    op.drop_column("scan_text_refinements", "timing")
