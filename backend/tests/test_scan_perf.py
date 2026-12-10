from sqlalchemy import create_engine, Column, MetaData, String, Table
from sqlalchemy.orm import Session

from app import matrix, text_facts
from app.profiling import RunTiming
from app.text_refinement import BodyCache, accumulate_timing, publish_exact_groups


def test_scan_cache_keeps_features_beyond_previous_cap_and_resets_between_runs(monkeypatch):
    cache = BodyCache()
    calls = []
    original = text_facts.build_fact_index

    def extract(body, title):
        calls.append((body, title))
        return original(body, title)

    monkeypatch.setattr(text_facts, "build_fact_index", extract)
    cache.select_run("first")
    for index in range(2100):
        cache.remember(str(index), f"最多保留{index}天。", "企业版")
    cache.remember("peer", "最多保留2天。", "企业版")

    class NoDatabase:
        def execute(self, *_):
            raise AssertionError("cached bodies must not be queried again")

    with text_facts.use_fact_cache(cache.facts):
        first = text_facts.prepared_facts("最多保留1天。", "企业版")
        for index in range(2, 601):
            text_facts.prepared_facts(f"最多保留{index}天。", "企业版")
        assert text_facts.prepared_facts("最多保留1天。", "企业版") is first
        assert cache.get_pair(NoDatabase(), None, "0", "peer")[0][0] == "最多保留0天。"
    assert len(calls) == 600

    cache.select_run("second")
    assert not cache.bodies
    with text_facts.use_fact_cache(cache.facts):
        assert text_facts.prepared_facts("最多保留1天。", "企业版") == first
    assert len(calls) == 601


def test_cache_peak_and_duplicate_potential_are_reported():
    metadata = MetaData()
    table = Table("terms", metadata, Column("term", String), Column("paragraph_id", String))
    engine = create_engine("sqlite://")
    metadata.create_all(engine)

    timing = RunTiming("sample")
    with Session(engine) as session, timing.activate():
        session.execute(table.insert(), [
            {"term": term, "paragraph_id": str(index)}
            for index, term in enumerate(["ea", "ea", "ea", "eb", "eb", "ec", "fx"])
        ])
        publish_exact_groups(session, table)
    result = timing.snapshot()
    assert result["counters"]["exact_duplicate_groups"] == 2
    assert result["counters"]["exact_duplicate_paragraphs"] == 5
    assert result["counters"]["exact_duplicate_possible_pairs"] == 4
    assert result["counters"]["exact_duplicate_largest_group"] == 3

    result["counters"]["body_cache_peak_bytes"] = 300
    aggregated = accumulate_timing(None, result)
    result["counters"]["body_cache_peak_bytes"] = 200
    assert accumulate_timing(aggregated, result)["counters"]["body_cache_peak_bytes"] == 300


def test_coverage_stream_matches_disk_fallback_and_preserves_tie_evidence(monkeypatch):
    import sqlite3

    with sqlite3.connect(":memory:") as connection:
        connection.executescript("""
            CREATE TABLE groups(id INTEGER PRIMARY KEY, source_id TEXT);
            CREATE TABLE chunks(ordinal INTEGER PRIMARY KEY, embedding_id TEXT);
            CREATE TABLE paragraph_counts(paragraph_key INTEGER PRIMARY KEY, chunks INTEGER);
            CREATE TABLE coverage_edges(short_key INTEGER,long_key INTEGER,short_chunk INTEGER,long_chunk INTEGER,
                score REAL,PRIMARY KEY(short_key,long_key,short_chunk,long_chunk)) WITHOUT ROWID;
            INSERT INTO groups VALUES (1,'z'),(2,'a');
            INSERT INTO chunks VALUES (1,'z2'),(2,'z1'),(3,'a2'),(4,'a1');
            INSERT INTO paragraph_counts VALUES (1,2),(2,2);
            INSERT INTO coverage_edges VALUES (1,2,1,3,.8),(1,2,1,4,.9),(1,2,2,4,.9);
        """)
        queries = []
        connection.set_trace_callback(queries.append)
        streamed = list(matrix.covered_pairs(connection, 1, lambda: None))
        assert not any("SELECT DISTINCT short_chunk" in query or "SELECT long_chunk" in query for query in queries)
        assert streamed == [{
            "left_id": "a", "right_id": "z", "similarity": .9,
            "left_embedding_id": "a1", "right_embedding_id": "z1",
            "matched_chunks": 2, "left_chunks": 2, "right_chunks": 2,
        }]
        monkeypatch.setattr(matrix, "COVERAGE_EDGE_LIMIT", 1)
        assert list(matrix.covered_pairs(connection, 1, lambda: None)) == streamed


def test_coverage_small_graphs_keep_exact_matching_and_representative(monkeypatch):
    import sqlite3

    with sqlite3.connect(":memory:") as connection:
        connection.executescript("""
            CREATE TABLE groups(id INTEGER PRIMARY KEY, source_id TEXT);
            CREATE TABLE chunks(ordinal INTEGER PRIMARY KEY, embedding_id TEXT);
            CREATE TABLE paragraph_counts(paragraph_key INTEGER PRIMARY KEY, chunks INTEGER);
            CREATE TABLE coverage_edges(short_key INTEGER,long_key INTEGER,short_chunk INTEGER,long_chunk INTEGER,
                score REAL,PRIMARY KEY(short_key,long_key,short_chunk,long_chunk)) WITHOUT ROWID;
            INSERT INTO groups VALUES (1,'z'),(2,'a'),(3,'b'),(4,'c'),(5,'d'),(6,'e');
            INSERT INTO chunks VALUES (1,'z2'),(2,'z1'),(3,'a1'),(4,'b1'),(5,'c1'),(6,'c2'),(7,'d1'),(8,'e1'),(9,'e2');
            INSERT INTO paragraph_counts VALUES (1,2),(2,2),(3,2),(4,2),(5,2),(6,2);
            INSERT INTO coverage_edges VALUES
                (1,2,1,3,.8),
                (1,3,1,4,.8),(1,3,2,4,.9),
                (1,4,1,5,.8),(1,4,2,6,.9),
                (1,5,1,7,.8),(1,5,2,7,.8),
                (1,6,1,8,.8),(1,6,1,9,.9);
        """)
        monkeypatch.setattr(matrix, "COVERAGE_EDGE_LIMIT", 0)
        expected = list(matrix.covered_pairs(connection, 0.5, lambda: None))
        monkeypatch.setattr(matrix, "COVERAGE_EDGE_LIMIT", 262_144)

        def unexpected_matching(*_):
            raise AssertionError("simple graphs should bypass augmenting paths")

        monkeypatch.setattr(matrix, "matching_size", unexpected_matching)
        timing = RunTiming("small-coverage")
        with timing.activate():
            streamed = list(matrix.covered_pairs(connection, 0.5, lambda: None))
        assert streamed == expected
        assert [row["matched_chunks"] for row in streamed] == [1, 1, 2, 1, 1]
        assert [row["right_embedding_id"] for row in streamed] == ["z2", "z1", "z1", "z1", "z2"]
        assert timing.snapshot()["counters"]["coverage_simple_pairs"] == 5


def test_postgres_body_update_serializes_once_and_records_separate_timings():
    import json
    from types import SimpleNamespace

    from sqlalchemy import Float, Integer, JSON
    from sqlalchemy.dialects import postgresql

    from app.text_refinement import write_comparisons

    pairs = Table("pairs", MetaData(),
                  Column("id", String), Column("text_rank", Integer),
                  Column("text_comparison", JSON), Column("text_group", String),
                  Column("text_score", Float))
    dialect = postgresql.dialect()
    updates = [{"pair_id": "one", "rank": 1, "group": "other", "score": 0.25,
                "comparison": {"excerpt": "正文"}}]

    def execute(statement, params):
        sql = str(statement.compile(dialect=dialect))
        assert "json_to_recordset(CAST(" in sql
        assert "WHERE pairs.id = anon_1.pair_id" in sql
        assert "正文" in params["updates"]
        assert json.loads(params["updates"]) == updates

    session = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=dialect), execute=execute)
    timing = RunTiming("text-write")
    with timing.activate():
        write_comparisons(session, pairs, updates)
    profile = timing.snapshot()
    assert {item["id"] for item in profile["stages"]} == {
        "comparison_write", "comparison_write/serialize", "comparison_write/update",
    }
    expected_bytes = len(json.dumps(updates, ensure_ascii=False, separators=(",", ":")).encode())
    assert profile["counters"]["vector_write_json_bytes"] == expected_bytes
    assert expected_bytes < len(json.dumps(updates).encode())
