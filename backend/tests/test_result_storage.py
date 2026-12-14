"""Physical per-run storage lifecycle, atomic DDL, and retained operation history."""
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import event, inspect, select, text
from sqlalchemy.orm import Session

from app import main
from app.db import Base
from app.models import DataSource, User, Task, Run, Operation, ScanResultStorage, ScanParagraphRef
from app.result_storage import models_for_run, result_models
from app.source_operations import atomic
from test_source_operations import connection

pytestmark = pytest.mark.skipif(os.environ.get("DEDUP_DISPOSABLE_TEST_DB") != "1", reason="Disposable database required")


def seed(connection):
    with Session(connection) as s, s.begin():
        s.add(User(id="user", username="user", password_hash="unused"))
        s.add(DataSource(id="source", name="source", connection="unused"))
        s.flush()
        s.add(Task(id="task", name="task", source_id="source", knowledge_ids=[]))
        s.flush()
        for rid in ("first", "second"):
            s.add(Run(id=rid, task_id="task", state="succeeded", config={"source_id": "source", "task_name": "Demo"}))
    for rid in ("first", "second"):
        models = models_for_run(rid)
        with Session(connection) as s, s.begin():
            s.add(models.ParagraphSnapshot(paragraph_id="p", data={
                "workspace_id": "default", "knowledge_id": "k", "document_id": "d",
                "title": "title", "content": "original", "knowledge_name": "K", "document_name": "D",
            }))
            s.add(models.Pair(id=f"{rid}:pair", left_id="p", right_id="p", similarity=1,
                              left_embedding_id="e", right_embedding_id="e"))
        with Session(connection) as s, s.begin():
            s.add(Operation(id=rid, scan_run_id=rid, pair_id=f"{rid}:pair", user_id="user",
                            target={"source_id": "source", "workspace_id": "default", "knowledge_id": "k", "document_id": "d", "paragraph_id": "p"},
                            kind="update_paragraph", before={"content": "before"}, proposed={"content": "after"},
                            actual={"content": "after"}, state="succeeded"))


def test_drop_run_keeps_other_scan_and_operation_text(connection, monkeypatch):
    seed(connection)
    monkeypatch.setattr(main, "transaction", lambda: atomic(connection))
    statements = []
    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(connection, "before_cursor_execute", record)
    try:
        assert main.delete_run("first", SimpleNamespace(id="user")) == {"ok": True}
    finally:
        event.remove(connection, "before_cursor_execute", record)
    deleted = models_for_run("first")
    for name in deleted.names.values():
        assert not inspect(connection).has_table(name)
        assert not any(sql.startswith("DELETE FROM " + name) for sql in statements)
    assert sum(sql.lstrip().startswith("DROP TABLE") for sql in statements) == len(deleted.names)
    with Session(connection) as s:
        assert s.get(Run, "first") is None
        assert s.get(ScanResultStorage, "first") is None
        assert s.get(ScanResultStorage, "second") is not None
        assert s.scalar(select(ScanParagraphRef).where(ScanParagraphRef.run_id == "first")) is None
        ledger = s.get(Operation, "first")
        assert ledger.scan_run_id == "first" and ledger.pair_id is None
        assert ledger.before == {"content": "before"} and ledger.actual == {"content": "after"}
        assert ledger.target["scan_pair_id"] == "first:pair"
        assert s.get(models_for_run("second").Pair, "second:pair") is not None


def test_failed_drop_rolls_back_tables_and_ledger(connection, monkeypatch):
    seed(connection)
    monkeypatch.setattr(main, "transaction", lambda: atomic(connection))
    dropped = []
    def fail(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("DROP TABLE"):
            dropped.append(statement)
            if len(dropped) == 2:
                raise RuntimeError("injected DDL failure")
    event.listen(connection, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="injected DDL"):
            main.delete_run("first", SimpleNamespace(id="user"))
    finally:
        event.remove(connection, "before_cursor_execute", fail)
    assert len(dropped) == 2
    for name in models_for_run("first").names.values():
        assert inspect(connection).has_table(name)
    with Session(connection) as s:
        assert s.get(Run, "first") is not None
        assert s.get(Operation, "first").pair_id == "first:pair"
        assert s.get(Operation, "first").target.get("scan_pair_id") is None


@pytest.mark.parametrize("state", ["executing", "unknown"])
def test_unsettled_operation_blocks_drop(connection, monkeypatch, state):
    from fastapi import HTTPException
    seed(connection)
    with Session(connection) as s, s.begin():
        s.get(Operation, "first").state = state
    monkeypatch.setattr(main, "transaction", lambda: atomic(connection))
    with pytest.raises(HTTPException) as error:
        main.delete_run("first", SimpleNamespace(id="user"))
    assert error.value.status_code == 409
    assert inspect(connection).has_table(models_for_run("first").names["pairs"])


def test_table_creation_and_run_rollback_together(connection):
    seed(connection)
    names = models_for_run("failed").names
    with pytest.raises(RuntimeError, match="abort creation"):
        with Session(connection) as s, s.begin():
            s.add(Run(id="failed", task_id="task", config={"source_id": "source"}, state="queued"))
            s.flush()
            assert inspect(connection).has_table(names["pairs"])
            raise RuntimeError("abort creation")
    assert not any(inspect(connection).has_table(name) for name in names.values())
    with Session(connection) as s:
        assert s.get(Run, "failed") is None
        assert s.get(ScanResultStorage, "failed") is None


def test_invalid_pair_id_cannot_select_arbitrary_table(connection):
    from fastapi import HTTPException
    from app.result_storage import get_pair
    seed(connection)
    with Session(connection) as s:
        with pytest.raises(HTTPException):
            get_pair(s, "first;DROP TABLE users:pair")
        pair, models = get_pair(s, "first:pair")
        assert pair.run_id == "first"
        assert models.names == models_for_run("first").names


@pytest.mark.skipif(os.environ.get("DEDUP_NATIVE_TEST_DB") != "1", reason="Needs concurrent native PostgreSQL sessions")
def test_delete_waits_for_reader_and_returns_retryable_timeout(connection, monkeypatch):
    from fastapi import HTTPException
    from sqlalchemy import create_engine
    seed(connection)
    schema = connection.exec_driver_sql("SHOW search_path").scalar()
    connection.commit()
    engine = create_engine(connection.engine.url, connect_args={"options": f"-c search_path={schema}"})
    try:
        with engine.connect() as holder, Session(holder) as reader, reader.begin():
            result_models(reader, "first")
            monkeypatch.setattr(main, "transaction", lambda: atomic(connection))
            sql_text = main.text
            monkeypatch.setattr(main, "text", lambda sql: sql_text(sql.replace("'5s'", "'100ms'")))
            with pytest.raises(HTTPException) as error:
                main.delete_run("first", SimpleNamespace(id="user"))
            assert error.value.status_code == 409 and "等待超时" in error.value.detail
            assert inspect(connection).has_table(models_for_run("first").names["pairs"])
        assert main.delete_run("first", SimpleNamespace(id="user")) == {"ok": True}
    finally:
        engine.dispose()


def test_large_result_deletion_drops_tables_without_row_deletes(connection, monkeypatch):
    import time
    seed(connection)
    table = models_for_run("first").names["pairs"]
    connection.exec_driver_sql(f"""INSERT INTO {table}
        (id,run_id,left_id,right_id,similarity,left_embedding_id,right_embedding_id,status)
        SELECT 'first:'||i::text,'first','left-'||i::text,'right-'||i::text,0.95,'e1','e2','pending'
        FROM generate_series(1,100000) AS i""")
    connection.commit()
    monkeypatch.setattr(main, "transaction", lambda: atomic(connection))
    statements = []
    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(connection, "before_cursor_execute", record)
    started = time.perf_counter()
    try:
        main.delete_run("first", SimpleNamespace(id="user"))
    finally:
        event.remove(connection, "before_cursor_execute", record)
    elapsed = time.perf_counter() - started
    assert not inspect(connection).has_table(table)
    assert not any(sql.lstrip().startswith("DELETE FROM " + table) for sql in statements)
    print(f"100001 similarity pairs removed by DROP TABLE in {elapsed:.3f}s (disposable database)")


@pytest.mark.parametrize("fuzzy", [False, True])
def test_text_detection_recovers_pairs_from_snapshots_and_reuses_vector_reviews(connection, monkeypatch, fuzzy):
    from threading import Event

    from app import text_refinement
    from app.models import ScanTextRefinement

    seed(connection)
    models = models_for_run("first")
    monkeypatch.setattr(text_refinement, "transaction", lambda: atomic(connection))
    monkeypatch.setattr(text_refinement, "DISCOVERY_BATCH_SIZE", 2)
    templates = {
        "a": ("a", "操作结果会通知部门主管。" * 20 + "标准版最多支持10人。"),
        "b": ("b", "任务负责人须提交月度计划。" * 20 + "标准版最多支持20人。"),
        "c": ("a", "企业版每月生成一份服务记录，请通过控制台查看。"),
        "d": ("b", "企业版每月生成一份服务记录，请通过控制台查看。"),
        "e": ("a", "企业版每月生成一份服务记录，请通过控制台查看。"),
        "f": ("c", "企业版每月生成一份服务记录，请通过控制台查看。补充。" * 4),
    }
    with Session(connection) as s, s.begin():
        run = s.get(Run, "first")
        run.state, run.phase = "running", "text"
        run.config = {"source_id": "source", "exclude_same_document": True, "text_search": fuzzy,
                      "chunk_first": True}
        for pid, (doc, body) in templates.items():
            s.add(models.ParagraphSnapshot(paragraph_id=pid, data={
                "document_id": doc, "workspace_id": "default", "knowledge_id": "k", "content": body,
            }))
        s.add(models.Pair(left_id="c", right_id="f", similarity=0.99, status="ignored"))
        s.add(ScanTextRefinement(run_id="first", version=1, state="succeeded",
                                 processed=10, cursor_left="stale", cursor_right="stale"))
        if fuzzy:
            s.flush()
            s.get(ScanParagraphRef, ("first", "a")).review_status = "source_changed"
            s.get(ScanParagraphRef, ("first", "b")).review_status = "resolved"
        else:
            s.add_all([
                models.Pair(left_id="a", right_id="b", similarity=0.95, conflict_only=True),
                models.Pair(left_id="c", right_id="d", similarity=0.97, conflict_only=True, status="ignored"),
                models.Pair(left_id="a", right_id="d", similarity=0.95, conflict_only=True),
            ])
    with Session(connection) as s, s.begin():
        text_refinement.queue(s, "first")
        assert s.get(ScanTextRefinement, "first").processed == 0
        assert main.pairs("first", s=s)["items"] == []
        progress = main.run_progress("first", s=s)
        assert progress["phase"] == "text" and progress["state"] == "running"
    for _ in range(30):
        # New cache per batch verifies the durable cursors do not depend on memory.
        assert text_refinement.process_next(text_refinement.BodyCache(), Event())
        with Session(connection) as s:
            job = s.get(ScanTextRefinement, "first")
            assert job.state != "failed", job.error
            if job.state == "succeeded":
                break
    else:
        pytest.fail("正文检测没有结束")
    with Session(connection) as s:
        run = s.get(Run, "first")
        assert run.state == "succeeded" and run.phase == "done" and run.finished_at is not None
        timing = main.run_timing("first", s=s)["text"]
        assert timing["state"] == "succeeded" and timing["elapsed_seconds"] > 0
        roots = {row["id"] for row in timing["stages"] if row["parent_id"] is None}
        assert roots == {"index", "discover", "vector"}
        assert any(row["id"] == "index/search_features" for row in timing["stages"])
        assert not any(row["id"].startswith("discover/search_features") for row in timing["stages"])
        assert timing["counters"]["refined_pairs"] > 0
        stages = {row["id"]: row for row in timing["stages"]}
        assert stages["discover/supplement_pair_read"]["calls"] < stages["discover/supplement_compare"]["calls"]
        conflicts = main.pairs("first", s=s, text_view="conflict", hide_single_chunk=True, min_score=0.99)["items"]
        assert [(p["left_id"], p["right_id"], p["similarity"]) for p in conflicts] == [("a", "b", None if fuzzy else 0.95)]
        assert conflicts[0]["text_comparison"]["conflicts"][0]["left_change"] == "10人"
        if fuzzy:
            assert conflicts[0]["status"] == "resolved"
            assert (stages["discover/supplement_compare/supplement_review_read"]["calls"]
                    < stages["discover/supplement_compare"]["calls"])
        duplicates = main.pairs("first", s=s, text_view="duplicate")["items"]
        positions = {(p["left_id"], p["right_id"]): i for i, p in enumerate(duplicates)}
        assert ("c", "e") not in positions
        assert positions["c", "d"] < positions["c", "f"]
        assert duplicates[positions["c", "f"]]["status"] == "ignored"
        if not fuzzy:
            assert duplicates[positions["c", "d"]]["status"] == "ignored"
            assert ("a", "d") not in {(p["left_id"], p["right_id"]) for p in main.pairs("first", s=s)["items"]}
            assert s.scalar(select(models.Pair.text_group).where(
                models.Pair.left_id == "a", models.Pair.right_id == "d",
            )) is None
        assert s.scalar(select(models.terms.c.term).limit(1)) is None


def test_existing_result_tables_upgrade_without_losing_pairs(connection):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    seed(connection)
    migration = import_module("migrations.versions.0014_text_detection")
    local_migration = import_module("migrations.versions.0015_local_chunk_conflicts")
    timing_migration = import_module("migrations.versions.0016_text_timing")
    models = models_for_run("first")
    with connection.begin(), Operations.context(MigrationContext.configure(connection)):
        timing_migration.downgrade()
        local_migration.downgrade()
        migration.downgrade()
        connection.execute(text("INSERT INTO scan_text_refinements(run_id,state) VALUES ('first','succeeded')"))
        migration.upgrade()
        local_migration.upgrade()
        timing_migration.upgrade()
        assert connection.execute(text(
            "SELECT version,phase FROM scan_text_refinements WHERE run_id='first'"
        )).one() == (1, "index")
        pair = models.Pair.__table__.c
        assert connection.execute(select(pair.similarity, pair.conflict_only)).one() == (1, False)
        assert connection.scalar(select(Task.text_search)) is False
        assert any(i["name"].endswith("_anchor") for i in inspect(connection).get_indexes(models.terms.name))


def test_common_clause_retrieval_prioritizes_opposing_values(connection):
    from collections import OrderedDict

    from app.text_candidates import lexical_candidates, search_keys

    seed(connection)
    terms = models_for_run("first").terms
    same = search_keys("标准版最多支持10人。")
    different = search_keys("标准版最多支持20人。")
    ids_and_keys = [(f"same-{i:02d}", same) for i in range(80)] + [("z-conflict", different)]
    with connection.begin():
        connection.execute(terms.insert(), [
            {"term": key, "variant": variant, "paragraph_id": pid, "document_id": pid}
            for pid, keys in ids_and_keys for key, variant in keys.items()
        ])
    def anchor(pid, keys):
        digest = next(key for key in keys if key.startswith("e"))
        return (pid, pid, digest, {key: variant for key, variant in keys.items() if key != digest})

    popularity = OrderedDict()
    with Session(connection) as session:
        anchors = [anchor("same-00", same), anchor("z-conflict", different)]
        results = lexical_candidates(session, terms, anchors, True, popularity)
        assert results["same-00"] == ("same-01", {"z-conflict"})
        assert results["z-conflict"][0] is None
        assert len(results["z-conflict"][1]) == 12
        assert all(pid.startswith("same-") for pid in results["z-conflict"][1])
        assert any(popularity.values())
        assert lexical_candidates(session, terms, anchors, True, popularity) == results


def test_same_document_postings_do_not_crowd_out_conflict_candidates(connection):
    from collections import OrderedDict
    from app.text_candidates import CANDIDATE_LIMIT, lexical_candidates

    seed(connection)
    terms = models_for_run("first").terms
    with connection.begin():
        connection.execute(terms.insert(), [
            {"term": "f-clause", "variant": "v20", "paragraph_id": f"local-{i:02d}", "document_id": "doc-a"}
            for i in range(CANDIDATE_LIMIT)
        ] + [
            {"term": "f-clause", "variant": "v20", "paragraph_id": "outside", "document_id": "doc-b"},
        ])
    anchor = ("anchor", "doc-a", "e-anchor", {"f-clause": "v10"})
    with Session(connection) as session:
        assert lexical_candidates(session, terms, [anchor], True, OrderedDict()) == {
            "anchor": (None, {"outside"}),
        }


def test_historical_results_are_served_without_requeuing_or_advancing_jobs(connection, monkeypatch):
    from threading import Event

    from fastapi import HTTPException
    from app import jobs, text_refinement
    from app.models import ScanTextRefinement

    seed(connection)
    monkeypatch.setattr(text_refinement, "transaction", lambda: atomic(connection))
    monkeypatch.setattr(main, "transaction", lambda: atomic(connection))
    with Session(connection) as s, s.begin():
        job = ScanTextRefinement(run_id="first", version=1, state="running", processed=3)
        s.add(job)
        s.add(ScanTextRefinement(run_id="second", version=2, state="succeeded", processed=1))
        completed = s.get(models_for_run("second").Pair, "second:pair")
        completed.text_group, completed.text_rank, completed.text_score = "conflict", 5, 0.5
        completed.text_comparison = {
            "kind": "conflict",
            "conflicts": [{"source": "model", "left": "支持导出", "right": "不支持导出"}],
        }
        completed.status = "ignored"
        s.flush()
        assert main.pairs("first", s=s)["total"] == 1
        assert main.get_run_text_refinement("first", s=s) is None
    assert not text_refinement.process_next(text_refinement.BodyCache(), Event())
    with pytest.raises(HTTPException, match="历史扫描结果已保留"):
        main.refine_run_text("first")
    with Session(connection) as s, s.begin():
        job = s.get(ScanTextRefinement, "first")
        assert (job.state, job.processed) == ("running", 3)
        result = main.pairs("first", s=s)["items"][0]
        assert result["similarity"] == 1 and result["text_comparison"] is None
        saved = main.pairs("second", s=s, text_view="conflict")["items"][0]
        assert saved["text_comparison"]["conflicts"][0]["source"] == "model"
        assert saved["status"] == "ignored"
        new_run = jobs.enqueue(s, s.get(Task, "task"))
        assert new_run.config["chunk_first"] is True
        assert "chunk_first" not in s.get(Run, "first").config


def test_text_stage_failure_retries_saved_progress_and_cancel_ends_run(connection, monkeypatch):
    from threading import Event

    from datetime import timedelta

    from psycopg.rows import dict_row
    from app import scanning, text_refinement
    from app.bulk_writer import BulkWriter
    from app.models import ScanTextRefinement, now

    seed(connection)
    for module in (main, scanning, text_refinement):
        monkeypatch.setattr(module, "transaction", lambda: atomic(connection))
    with Session(connection) as s, s.begin():
        run = s.get(Run, "first")
        run.state, run.phase, run.token = "running", "compare", "vector-token"
        run.config = {**run.config, "chunk_first": True}
        run.lease_until = now() + timedelta(minutes=1)
        run.snapshot_ready, run.total, run.pair_count, run.comparisons_total = True, 2, 1, 1
    writer = BulkWriter("first", "vector-token")
    raw = connection.connection.driver_connection
    row_factory = raw.row_factory
    try:
        writer.conn, writer.seq = raw, 0
        raw.row_factory = dict_row
        writer.finish(1, 2)
    finally:
        raw.row_factory = row_factory
    with Session(connection) as s, s.begin():
        run, job = s.get(Run, "first"), s.get(ScanTextRefinement, "first")
        assert (run.state, run.phase, run.finished_at, run.lease_until) == ("running", "text", None, None)
        assert job.state == "queued"
        job.state, job.phase = "running", "vector"
        job.cursor_left, job.cursor_right, job.processed = "a", "b", 10
    scanning.release_for_restart("first", "vector-token")
    assert scanning.claim() is None

    def fail_batch(_session, job, *_args):
        job.processed += 1
        raise RuntimeError("injected write failure")

    monkeypatch.setattr(text_refinement, "refine_batch", fail_batch)
    assert text_refinement.process_next(text_refinement.BodyCache(), Event())
    with Session(connection) as s:
        assert s.get(Run, "first").state == "failed"
        job = s.get(ScanTextRefinement, "first")
        assert job.processed == 10
        assert job.timing["stages"][0]["errors"] == 1
        recorded_time = job.timing["elapsed_seconds"]

    main.refine_run_text("first")
    with Session(connection) as s:
        job = s.get(ScanTextRefinement, "first")
        assert (job.state, job.cursor_left, job.cursor_right, job.processed) == ("queued", "a", "b", 10)
        assert s.get(Run, "first").state == "running"
        assert job.timing["elapsed_seconds"] == recorded_time

    main.cancel("first")
    assert text_refinement.process_next(text_refinement.BodyCache(), Event())
    with Session(connection) as s:
        assert s.get(Run, "first").state == s.get(ScanTextRefinement, "first").state == "cancelled"
