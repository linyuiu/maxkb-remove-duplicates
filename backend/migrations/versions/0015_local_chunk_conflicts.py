"""Keep bounded local chunk candidates and make fuzzy text search opt-in."""

from hashlib import sha256

from alembic import op
import sqlalchemy as sa

revision = "0015"
down_revision = "0014"


def tables():
    rows = op.get_bind().execute(sa.text("SELECT run_id,pairs_table FROM scan_result_storage")).all()
    for run_id, pairs in rows:
        yield pairs, f"scan_terms_{sha256(run_id.encode()).hexdigest()[:32]}"


def upgrade():
    op.add_column("scan_tasks", sa.Column("text_search", sa.Boolean(), nullable=False, server_default=sa.false()))
    for pairs, terms in tables():
        op.add_column(pairs, sa.Column("conflict_only", sa.Boolean(), nullable=False, server_default=sa.false()))
        op.create_index(f"{terms}_exact", terms, ["paragraph_id"], postgresql_where=sa.text("term < 'f'"))


def downgrade():
    for pairs, terms in tables():
        op.drop_index(f"{terms}_exact", table_name=terms)
        op.drop_column(pairs, "conflict_only")
    op.drop_column("scan_tasks", "text_search")
