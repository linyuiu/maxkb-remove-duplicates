"""Index text candidates and store independently sortable review groups."""

from hashlib import sha256

from alembic import op
import sqlalchemy as sa

revision = "0014"
down_revision = "0013"


def tables():
    return op.get_bind().execute(sa.text("SELECT run_id,pairs_table FROM scan_result_storage")).all()


def terms_table(run_id):
    return f"scan_terms_{sha256(run_id.encode()).hexdigest()[:32]}"


def upgrade():
    op.add_column("scan_text_refinements", sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    op.alter_column("scan_text_refinements", "version", server_default="2")
    op.add_column("scan_text_refinements", sa.Column("phase", sa.String(16), nullable=False, server_default="index"))
    op.add_column("scan_text_refinements", sa.Column("paragraph_cursor", sa.String(36), nullable=False, server_default=""))
    op.add_column("scan_text_refinements", sa.Column("paragraphs_processed", sa.BigInteger(), nullable=False, server_default="0"))
    for col in ("model_attempted", "model_failures"):
        op.add_column("scan_text_refinements", sa.Column(col, sa.Integer(), nullable=False, server_default="0"))
    op.add_column("scan_paragraph_refs", sa.Column("review_status", sa.String(30)))
    for run_id, pair in tables():
        for col in ("similarity", "left_embedding_id", "right_embedding_id"):
            op.alter_column(pair, col, nullable=True)
        op.add_column(pair, sa.Column("text_group", sa.String(16)))
        op.add_column(pair, sa.Column("text_score", sa.Float()))
        op.drop_index(f"{pair}_text_rank", table_name=pair)
        op.create_index(f"{pair}_text_rank", pair, ["text_group", sa.text("text_score DESC"), sa.text("text_rank DESC"), "id"],
                        postgresql_where=sa.text("text_group IS NOT NULL"))
        term = terms_table(run_id)
        op.create_table(term,
                        sa.Column("term", sa.String(65), primary_key=True),
                        sa.Column("variant", sa.String(25), nullable=False),
                        sa.Column("paragraph_id", sa.String(36), primary_key=True),
                        sa.Column("document_id", sa.String(36), nullable=False))
        op.create_index(f"{term}_doc", term, ["term", "document_id", "paragraph_id"])
        op.create_index(f"{term}_val", term, ["term", "variant", "paragraph_id"])


def downgrade():
    for run_id, pair in tables():
        op.drop_table(terms_table(run_id))
        # Keep review histories for originally vector-matched pairs.
        metadata = sa.MetaData()
        p = sa.Table(pair, metadata, autoload_with=op.get_bind())
        decisions = sa.Table(pair.replace("scan_pairs_", "scan_decisions_"), metadata, autoload_with=op.get_bind())
        text_only = sa.select(p.c.id).where(p.c.similarity.is_(None))
        op.execute(decisions.delete().where(decisions.c.pair_id.in_(text_only)))
        op.execute(p.delete().where(p.c.similarity.is_(None)))
        for col in ("similarity", "left_embedding_id", "right_embedding_id"):
            op.alter_column(pair, col, nullable=False)
        op.drop_index(f"{pair}_text_rank", table_name=pair)
        op.drop_column(pair, "text_score")
        op.drop_column(pair, "text_group")
        op.create_index(f"{pair}_text_rank", pair, [sa.text("text_rank DESC"), sa.text("similarity DESC"), "id"],
                        postgresql_where=sa.text("text_rank IS NOT NULL"))
    op.drop_column("scan_paragraph_refs", "review_status")
    for col in ("model_failures", "model_attempted", "paragraphs_processed", "paragraph_cursor", "phase", "version"):
        op.drop_column("scan_text_refinements", col)
