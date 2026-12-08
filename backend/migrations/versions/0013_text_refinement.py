"""Persist text refinement and a resumable job for each scan."""

from alembic import op
import sqlalchemy as sa

revision = "0013"
down_revision = "0012"


def result_tables():
    return op.get_bind().execute(sa.text("SELECT pairs_table FROM scan_result_storage")).scalars().all()


def upgrade():
    op.create_table(
        "scan_text_refinements",
        sa.Column("run_id", sa.String(36), sa.ForeignKey("scan_runs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("processed", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cursor_left", sa.String(36), nullable=False, server_default=""),
        sa.Column("cursor_right", sa.String(36), nullable=False, server_default=""),
        sa.Column("error", sa.Text()),
    )
    for table in result_tables():
        op.add_column(table, sa.Column("text_rank", sa.Integer()))
        op.add_column(table, sa.Column("text_comparison", sa.JSON()))
        op.create_index(
            f"{table}_text_rank", table, [sa.text("text_rank DESC"), sa.text("similarity DESC"), "id"],
            postgresql_where=sa.text("text_rank IS NOT NULL"),
        )


def downgrade():
    for table in result_tables():
        op.drop_index(f"{table}_text_rank", table_name=table)
        op.drop_column(table, "text_comparison")
        op.drop_column(table, "text_rank")
    op.drop_table("scan_text_refinements")
