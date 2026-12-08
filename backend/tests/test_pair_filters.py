from threading import Event

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import main
from app.models import Run, ScanTextRefinement
from app.result_storage import models_for_run
from app import text_refinement


def test_single_chunk_filter_preserves_text_containment_and_paginates(monkeypatch):
    run = Run(id="test", config={})
    models = models_for_run(run.id)
    monkeypatch.setattr(main, "get", lambda *_: run)
    monkeypatch.setattr(main, "result_models", lambda *_: models)

    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            sqlite = connection.connection.driver_connection
            sqlite.create_function("btrim", 2, lambda body, chars: body.strip(chars) if body is not None else None)
            sqlite.create_function(
                "strpos", 2,
                lambda body, term: body.find(term) + 1 if body is not None and term is not None else None,
            )
            models.metadata.create_all(connection)
            ScanTextRefinement.__table__.create(connection)
            cases = [
                *[(f"false-{i}", "退款流程", "换货流程", 1, 0.99) for i in range(21)],
                ("equal", "退款流程", "退款流程", 1, 0.94),
                ("left-contains", "详情：退款流程如下", "\n退款流程\n", 1, 0.94),
                ("right-contains", "退款流程", "详情：退款流程如下", 1, 0.94),
                ("blank", " \n", "退款流程", 1, 0.94),
                ("multi", "退款流程", "换货流程", 2, 0.94),
                ("legacy", "退款流程", "换货流程", None, 0.94),
            ]
            connection.execute(models.ParagraphSnapshot.__table__.insert(), [
                {"paragraph_id": f"{key}-{side}", "data": {"content": content}}
                for key, left, right, _, _ in cases
                for side, content in (("left", left), ("right", right))
            ])
            connection.execute(models.Pair.__table__.insert(), [
                {"id": key, "left_id": f"{key}-left", "right_id": f"{key}-right",
                 "similarity": score, "matched_chunks": matches,
                 "left_embedding_id": "left", "right_embedding_id": "right"}
                for key, _, _, matches, score in cases
            ])

        with Session(engine) as session:
            filtered = main.pairs(run.id, hide_single_chunk=True, s=session)
            assert filtered["total"] == 5
            assert {row["id"]: row["containing_side"] for row in filtered["items"]} == {
                "equal": None,
                "left-contains": "left",
                "right-contains": "right",
                "multi": None,
                "legacy": None,
            }
            unfiltered = main.pairs(run.id, s=session)
            assert unfiltered["total"] == len(cases)
            assert len(unfiltered["items"]) == 20

        cache = text_refinement.BodyCache()
        monkeypatch.setattr(text_refinement, "BATCH_SIZE", 4)
        with Session(engine) as session, session.begin():
            text_refinement.queue(session, run.id)
            job = session.get(ScanTextRefinement, run.id)
            text_refinement.refine_batch(session, job, models, cache, Event())
            assert job.processed == 4 and job.state == "running"

        with Session(engine) as session, session.begin():
            job = session.get(ScanTextRefinement, run.id)
            for _ in range(len(cases)):
                if job.state == "succeeded":
                    break
                text_refinement.refine_batch(session, job, models, cache, Event())
            assert job.state == "succeeded"
            assert job.processed == len(cases)
            review = main.pairs(run.id, hide_text_local=True, s=session)
            assert review["items"][0]["id"] == "equal"
            assert review["items"][0]["text_comparison"]["kind"] == "exact"
            assert "false-0" not in {row["id"] for row in review["items"]}
            assert main.pairs(run.id, s=session)["total"] == len(cases)
    finally:
        engine.dispose()
