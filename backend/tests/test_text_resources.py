from threading import Event
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import text_resources
from app.profiling import RunTiming
from app.result_storage import models_for_run
from app.text_facts import use_fact_cache
from app.text_refinement import BodyCache, refine_batch
from app.text_resources import TextResources


def test_resources_respect_nested_cgroup_limits(monkeypatch, tmp_path):
    path = tmp_path / "service"
    path.mkdir()
    (tmp_path / "cpu.max").write_text("800000 100000")
    (path / "cpu.max").write_text("500000 100000")
    (tmp_path / "memory.max").write_text(str(4 * 1024**3))
    (path / "memory.max").write_text(str(2 * 1024**3))
    monkeypatch.setattr(text_resources, "cgroup_paths", lambda _: {tmp_path, path})
    monkeypatch.setattr(text_resources.os, "process_cpu_count", lambda: 20, raising=False)
    monkeypatch.setattr(text_resources.os, "sched_getaffinity", lambda _: set(range(12)), raising=False)
    monkeypatch.setattr(text_resources.os, "sysconf", {"SC_PHYS_PAGES": 4 * 1024**2, "SC_PAGE_SIZE": 4096}.__getitem__)

    resources = TextResources.detect()
    assert resources.workers == 2
    assert resources.memory_bytes == 1024**3
    assert resources.parent_cache_bytes + 2 * resources.worker_cache_bytes < resources.memory_bytes


def test_resources_fall_back_to_one_worker_for_small_machines():
    assert TextResources.for_limits(1, 1024**3).workers == 1
    resources = TextResources.for_limits(32, 256 * 1024**2)
    assert resources.workers == 1
    assert resources.memory_bytes == 128 * 1024**2
    assert resources.worker_cache_bytes == 0


def test_parallel_comparisons_preserve_serial_results_and_order():
    tasks = [
        (("最多支持10人。", "企业版"), ("最多支持20人。", "企业版"), True),
        (("办理流程。工作时间可以联系客服。", ""), ("工作时间可以联系客服。", ""), False),
        (("甲业务使用记录。", ""), ("乙业务使用记录。", ""), False),
        (("注册用户可退款。", "企业版"), ("访客不支持退款。", ""), True),
    ] * 32
    cache = BodyCache(resources=TextResources.for_limits(4, 2 * 1024**3))
    try:
        with use_fact_cache(cache.facts):
            expected = [cache.compare(left, right, conflict_only=local) for left, right, local in tasks]
        timing = RunTiming("parallel-test")
        with timing.activate():
            assert cache.compare_batch(tasks) == expected
        assert timing.snapshot()["counters"]["parallel_compared_pairs"] == len(tasks)
    finally:
        cache.close()


def test_parallel_refinement_persists_results_and_cursor():
    models = models_for_run("parallel")
    snapshot, pair = models.ParagraphSnapshot.__table__, models.Pair.__table__
    engine = create_engine("sqlite://")
    models.metadata.create_all(engine)
    ids = [f"p{i:03}" for i in range(80)]
    body = "企业版允许导出报表。每月最多导出10次。"
    with engine.begin() as connection:
        connection.execute(snapshot.insert(), [
            {"paragraph_id": "anchor", "data": {"content": body}},
            *({"paragraph_id": pid, "data": {"content": body.replace("10次", f"{i + 20}次")}}
              for i, pid in enumerate(ids)),
        ])
        connection.execute(pair.insert(), [
            {"id": pid, "run_id": "parallel", "left_id": "anchor", "right_id": pid, "similarity": 0.9}
            for pid in ids
        ])

    cache = BodyCache(resources=TextResources.for_limits(4, 2 * 1024**3))
    job = SimpleNamespace(run_id="parallel", cursor_left="", cursor_right="", processed=0)
    try:
        timing = RunTiming(job.run_id)
        with Session(engine) as session, session.begin(), timing.activate():
            refine_batch(session, job, models, cache, Event())
            rows = session.execute(select(pair.c.text_group, pair.c.text_comparison)).all()
        assert timing.snapshot()["counters"]["parallel_compared_pairs"] == len(ids)
        assert job.processed == len(ids) and job.state == "succeeded"
        assert (job.cursor_left, job.cursor_right) == ("anchor", ids[-1])
        assert len(rows) == len(ids)
        assert all(group == "conflict" and result["kind"] == "conflict" for group, result in rows)
    finally:
        cache.close()
        engine.dispose()


def test_local_prefilter_only_skips_provably_disjoint_cached_facts():
    cache = BodyCache()
    a = ("默认存储上限为10GB。", "企业版")
    b = ("默认存储上限为10MB。", "企业版")
    c = (b[0], "个人版")
    d = ("普通说明。", "")
    with use_fact_cache(cache.facts):
        cache.facts.get(*a)
        assert not cache.facts.rules_out_conflict(a, b)
        for item in (b, c, d):
            cache.facts.get(*item)
        assert not cache.facts.rules_out_conflict(a, b)
        assert cache.compare(a, b, conflict_only=True)[1] == "conflict"
        assert cache.facts.rules_out_conflict(a, c)
        assert cache.facts.rules_out_conflict(d, a)
        assert cache.facts.rules_out_conflict(a, d)


def test_refine_batch_prefilter_keeps_conflicts_normal_pairs_and_cursor():
    models = models_for_run("prefilter")
    snapshot, pair = models.ParagraphSnapshot.__table__, models.Pair.__table__
    engine = create_engine("sqlite://")
    models.metadata.create_all(engine)
    bodies = {"a": "默认容量为10GB。", "b": "默认容量为10MB。", "c": "操作步骤。", "d": "普通说明。"}
    cache = BodyCache()
    cache.select_run("prefilter")
    job = SimpleNamespace(run_id="prefilter", cursor_left="", cursor_right="", processed=0)
    timing = RunTiming(job.run_id)
    try:
        with engine.begin() as connection:
            connection.execute(snapshot.insert(), [
                {"paragraph_id": pid, "data": {"content": body}} for pid, body in bodies.items()
            ])
            connection.execute(pair.insert(), [
                {"id": pid, "left_id": "a", "right_id": pid, "similarity": .95, "conflict_only": pid != "c"}
                for pid in "bcd"
            ])
        with Session(engine) as session, session.begin(), timing.activate(), use_fact_cache(cache.facts):
            for body in bodies.values():
                cache.facts.get(body, "")
            refine_batch(session, job, models, cache, Event())
            assert dict(session.execute(select(pair.c.id, pair.c.text_group)).all()) == {
                "b": "conflict", "c": "other", "d": None,
            }
        assert timing.snapshot()["counters"]["local_fact_prefilter_skipped"] == 1
        assert (job.processed, job.cursor_right, job.state) == (3, "d", "succeeded")
    finally:
        cache.close()
        engine.dispose()
