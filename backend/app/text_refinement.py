"""Refine stored vector candidates in resumable, bounded transactions."""

from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from functools import lru_cache
import json
import logging
from multiprocessing import get_context
from sys import getsizeof
import time

from fastapi import HTTPException
from sqlalchemy import Float, Integer, JSON, String, Text, bindparam, cast, column, func, or_, select, text, tuple_
from sqlalchemy.orm import lazyload
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects.postgresql import ARRAY, insert

from .db import transaction
from .models import Run, ScanParagraphRef, ScanTextRefinement, now, uid
from .profiling import RunTiming, count, measure, timed
from .result_storage import exact_terms, result_models
from .text_candidates import exact_lookup, lexical_candidates, search_keys
from .text_comparison import RANKS, compare_bodies, normalize_body
from .text_facts import FactCache, find_conflicts, use_fact_cache
from .text_resources import TextResources

log = logging.getLogger(__name__)
BATCH_SIZE = 1024
DISCOVERY_BATCH_SIZE = 16
INDEX_BATCH_SIZE = 64
HASH_BATCH_SIZE = 128
VERSION = 2
BATCH_SECONDS = 0.75
CACHE_ENTRIES = 100_000
COMPARE_CACHE_CHARS = 4096
PREFETCH_MAX_CHARS = 8192
ACTIVE = ("queued", "running")


def queue(session, run_id):
    statement = insert(ScanTextRefinement).values(run_id=run_id, version=VERSION)
    session.execute(statement.on_conflict_do_nothing())
    job = session.get(ScanTextRefinement, run_id, with_for_update=True)
    if job.version < VERSION:
        job.version, job.phase = VERSION, "index"
        job.cursor_left = job.cursor_right = job.paragraph_cursor = ""
        job.processed = job.paragraphs_processed = 0
        job.state, job.error = "queued", None
    elif job.state == "failed":
        job.state, job.error = "queued", None


def progress(job, *, allow_updates=True):
    if job and (allow_updates or job.state == "succeeded"):
        return {"state": job.state, "processed": job.processed, "error": job.error,
                "version": job.version, "phase": job.phase, "paragraphs_processed": job.paragraphs_processed}
    return None


class BodyCache:
    def __init__(self, *, resources=None):
        self.resources = resources or TextResources.detect(parallel=False)
        self.cache_bytes = self.resources.parent_cache_bytes // 2
        self.workers = self.resources.workers
        self.pool = None
        self.run_id = None
        self.bodies = OrderedDict()
        self.gram_popularity = OrderedDict()
        self.bytes = self.peak_bytes = 0
        self.stats = Counter()
        self.facts = FactCache(self.cache_bytes, CACHE_ENTRIES, track=True)
        self.classify_cached = lru_cache(maxsize=1024)(classify)

    def compare(self, left, right, *, conflict_only, supplement=False):
        return compare_cached(self.classify_cached, left, right, conflict_only, supplement)

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(cancel_futures=True)
            self.pool = None

    def compare_batch(self, tasks):
        if self.workers > 1 and len(tasks) >= 64:
            try:
                with measure("parallel_compare", "并行核对候选正文"):
                    if self.pool is None:
                        self.pool = ProcessPoolExecutor(
                            max_workers=self.workers, mp_context=get_context("spawn"),
                            initializer=initialize_text_worker,
                            initargs=(self.resources.worker_cache_bytes,),
                        )
                    chunksize = max(1, min(32, len(tasks) // (4 * self.workers)))
                    results = list(self.pool.map(compare_worker, tasks, chunksize=chunksize))
                count("parallel_compared_pairs", len(tasks))
                return results
            except (BrokenProcessPool, OSError):
                log.warning("正文检测进程池不可用，切换到单进程")
                self.close()
                self.workers = 1
        return [self.compare(left, right, conflict_only=conflict_only)
                for left, right, conflict_only in tasks]

    def select_run(self, run_id):
        if self.run_id != run_id:
            self.run_id = run_id
            self.classify_cached.cache_clear()
            self.bodies.clear()
            self.gram_popularity.clear()
            self.bytes = self.peak_bytes = 0
            self.stats.clear()
            self.facts = FactCache(self.cache_bytes, CACHE_ENTRIES, track=True)

    def publish_metrics(self):
        for metrics in (self.stats, self.facts.stats):
            for key, value in metrics.items():
                count(key, value)
            metrics.clear()
        count("text_workers", self.workers)
        count("text_memory_budget_bytes", self.resources.memory_bytes)
        count("body_cache_peak_bytes", self.peak_bytes)
        count("fact_cache_peak_bytes", self.facts.peak_bytes)

    def get_pair(self, session, snapshot, left_id, right_id):
        left = self.bodies.get(left_id)
        right = self.bodies.get(right_id)
        if left is not None:
            self.bodies.move_to_end(left_id)
        if right is not None:
            self.bodies.move_to_end(right_id)
        if left is not None and right is not None:
            self.stats["body_cache_hits"] += 2
            return left, right
        missing = set()
        if left is None:
            missing.add(left_id)
        if right is None:
            missing.add(right_id)
        self.stats["body_cache_hits"] += int(left is not None) + int(right is not None)
        self.stats["body_cache_misses"] += len(missing)
        loaded = self.load(session, snapshot, missing)
        return left if left is not None else loaded[left_id], right if right is not None else loaded[right_id]

    def load(self, session, snapshot, missing, *, max_chars=None):
        if not missing:
            return {}
        with measure("body_read", "读取正文快照"):
            content = func.coalesce(snapshot.data["content"].as_string(), "")
            query = select(snapshot.paragraph_id, content, snapshot.data["title"].as_string()).where(snapshot.paragraph_id.in_(missing))
            if max_chars is not None:
                query = query.where(func.length(content) <= max_chars)
            self.stats["body_read_queries"] += 1
            loaded = {paragraph_id: self.remember(paragraph_id, raw_body, title)
                      for paragraph_id, raw_body, title in session.execute(query)}
            self.stats["body_rows_read"] += len(loaded)
            return loaded

    def remember(self, paragraph_id, raw_body, title):
        known = self.bodies.get(paragraph_id)
        if known is not None:
            self.bodies.move_to_end(paragraph_id)
            return known
        with measure("prepare_body", "规范化并缓存段落"):
            entry = (normalize_body(raw_body), title or "")
            size = body_size(entry)
            if size <= self.cache_bytes:
                while len(self.bodies) >= CACHE_ENTRIES or self.bytes + size > self.cache_bytes:
                    _, previous = self.bodies.popitem(last=False)
                    self.bytes -= body_size(previous)
                    self.stats["body_cache_evictions"] += 1
                self.bodies[paragraph_id] = entry
                self.bytes += size
                self.peak_bytes = max(self.peak_bytes, self.bytes)
            count("preparations")
        return entry


def body_size(entry):
    return getsizeof(entry) + sum(map(getsizeof, entry))


def compare_cached(cached, left, right, conflict_only, supplement=False):
    if sum(len(text) for text in (*left, *right)) <= COMPARE_CACHE_CHARS:
        return cached(left, right, conflict_only=conflict_only, supplement=supplement)
    return classify(left, right, conflict_only=conflict_only, supplement=supplement)


def initialize_text_worker(cache_bytes):
    global worker_facts, worker_classify_cached
    worker_facts = FactCache(cache_bytes, CACHE_ENTRIES)
    worker_classify_cached = lru_cache(maxsize=1024)(classify)


def compare_worker(task):
    left, right, conflict_only = task
    with use_fact_cache(worker_facts):
        return compare_cached(worker_classify_cached, left, right, conflict_only)


def classify(left, right, *, conflict_only=False, supplement=False):
    left_body, left_title = left
    right_body, right_title = right
    # A local chunk candidate is displayed only when the rules produce
    # conflict evidence. Skip alignment otherwise.
    conflicts = []
    if left_body != right_body:
        conflicts = find_conflicts(left_body, right_body, left_title, right_title)
    if conflict_only and not conflicts:
        count("local_alignment_skipped")
        return None, "other", 0.0
    result = compare_bodies(left_body, right_body, duplicates_only=supplement and not conflicts)
    if result is None:
        return None, "other", 0.0
    kind = result["kind"]
    coverage = result.get("left_coverage")
    score = min(coverage, result["right_coverage"]) if coverage is not None else 0.0
    if conflicts:
        result.update(kind="conflict", conflicts=conflicts)
        # More corresponding incompatible statements surface first.
        return result, "conflict", float(len(conflicts))
    group = "duplicate" if kind in {"exact", "contains", "near"} else "other"
    return result, group, score


@timed("supplement_pair_read", "批量查询已有候选对")
def existing_supplement_pairs(session, run_id, pair, matches):
    keys = sorted({
        key for anchor, (_, candidates) in matches.items() for candidate in candidates
        for key in ((anchor, candidate), (candidate, anchor))
    })
    if not keys:
        return {}
    left, right = zip(*keys)
    inputs = func.unnest(
        bindparam("anchors_left", type_=ARRAY(String)), bindparam("anchors_right", type_=ARRAY(String)),
    ).table_valued("left_id", "right_id").render_derived()
    query = select(pair.left_id, pair.right_id, pair.id, pair.conflict_only).join(
        inputs, (pair.left_id == inputs.c.left_id) & (pair.right_id == inputs.c.right_id),
    ).where(pair.run_id == run_id)
    return {(a, b): (pair_id, conflict_only) for a, b, pair_id, conflict_only in session.execute(
        query, {"anchors_left": list(left), "anchors_right": list(right)},
    )}


@timed("supplement_compare", "核对补查候选")
def discover_anchor(session, job, models, cache, paragraph_id, candidates, exact, existing_pairs):
    pair = models.Pair
    pending = {}
    for candidate in candidates:
        existing = existing_pairs.get((candidate, paragraph_id)) or existing_pairs.get((paragraph_id, candidate))
        if existing is None or existing[1]:
            pending[candidate] = existing
    cache.load(session, models.ParagraphSnapshot, {pid for pid in pending if pid not in cache.bodies}, max_chars=PREFETCH_MAX_CHARS)
    rows = []
    for candidate, existing in sorted(pending.items()):
        left, right = sorted((paragraph_id, candidate))
        result, group, score = cache.compare(*cache.get_pair(session, models.ParagraphSnapshot, left, right),
                                             conflict_only=False, supplement=True)
        if group == "other" or (result["kind"] == "exact" and candidate != exact):
            continue
        if existing is not None:
            with measure("supplement_write", "保存补查结果"):
                session.execute(pair.__table__.update().where(pair.id == existing[0]).values(
                    text_group=group, text_score=score, text_rank=RANKS[result["kind"]], text_comparison=result,
                ))
            continue
        rows.append({
            "id": f"{job.run_id}:{uid()}", "run_id": job.run_id, "left_id": left, "right_id": right,
            "text_group": group, "text_score": score, "text_rank": RANKS[result["kind"]],
            "text_comparison": result,
        })
    if rows:
        referenced = {pid for row in rows for pid in (row["left_id"], row["right_id"])}
        with measure("supplement_review_read", "读取待新增候选的审核状态"):
            refs = dict(session.execute(select(ScanParagraphRef.paragraph_id, ScanParagraphRef.review_status)
                .where(ScanParagraphRef.run_id == job.run_id, ScanParagraphRef.paragraph_id.in_(referenced))).all())
        for row in rows:
            statuses = {refs.get(row["left_id"]), refs.get(row["right_id"])}
            row["status"] = "resolved" if "resolved" in statuses else (
                "source_changed" if "source_changed" in statuses else "pending"
            )
        with measure("supplement_write", "保存补查结果"):
            inserted = session.execute(insert(pair.__table__).on_conflict_do_nothing(
                index_elements=["run_id", "left_id", "right_id"],
            ).returning(pair.left_id, pair.right_id, pair.id), rows)
            # A subsequent anchor in this transaction must see the new pair.
            existing_pairs.update({(left, right): (pair_id, False) for left, right, pair_id in inserted})


def discovery_batch(session, job, models, cache, stopped):
    snapshot = models.ParagraphSnapshot
    indexing = job.phase == "index"
    config = session.get(Run, job.run_id).config
    fuzzy = config.get("text_search", False)
    exclude = config.get("exclude_same_document", False)
    term = models.terms
    batch_size = (INDEX_BATCH_SIZE if indexing else DISCOVERY_BATCH_SIZE) if fuzzy else HASH_BATCH_SIZE
    records = {}
    stored_keys = defaultdict(dict)
    documents = {}
    with measure("lookup_read", "读取段落与已有特征"):
        if not indexing and not fuzzy:
            # Probe only compact hashes, in batches.
            exact = exact_lookup(term, term.c.term, term.c.paragraph_id, term.c.document_id, exclude)
            anchors = session.execute(select(term.c.paragraph_id, exact.label("peer"))
                .where(exact_terms(term), term.c.paragraph_id > job.paragraph_cursor)
                .order_by(term.c.paragraph_id).limit(batch_size)).all()
        else:
            ids = session.scalars(select(snapshot.paragraph_id).where(snapshot.paragraph_id > job.paragraph_cursor)
                                  .order_by(snapshot.paragraph_id).limit(batch_size)).all()
            anchors = [(pid, None) for pid in ids]
            if indexing:
                content = snapshot.data["content"].as_string()
                body_columns = (content, snapshot.data["title"].as_string(), snapshot.data["document_id"].as_string())
                records = {pid: (raw, title, doc) for pid, raw, title, doc in session.execute(
                    select(snapshot.paragraph_id, *body_columns)
                    .where(snapshot.paragraph_id.in_(ids), func.length(func.coalesce(content, "")) <= PREFETCH_MAX_CHARS)
                )}
                cache.stats["body_read_queries"] += 1
                cache.stats["body_rows_read"] += len(records)
            else:
                # These are the exact keys written during indexing, including
                # after a restart. No second hash, fact parse or trigram pass.
                for pid, key, variant, doc in session.execute(
                    select(term.c.paragraph_id, term.c.term, term.c.variant, term.c.document_id)
                    .where(term.c.paragraph_id.in_(ids))
                ):
                    stored_keys[pid][key] = variant
                    documents[pid] = doc
    deadline = time.monotonic() + BATCH_SECONDS
    if not indexing:
        if fuzzy:
            lookups = []
            for paragraph_id, keys in stored_keys.items():
                digest = next(key for key in keys if key.startswith("e"))
                del keys[digest]
                lookups.append((paragraph_id, documents[paragraph_id], digest, keys))
            matches = lexical_candidates(session, term, lookups, exclude, cache.gram_popularity)
        else:
            matches = {pid: (peer, set()) for pid, peer in anchors if peer is not None}
        for exact, candidates in matches.values():
            if exact is not None:
                candidates.add(exact)
        existing_pairs = existing_supplement_pairs(session, job.run_id, models.Pair, matches)
    postings = []
    processed = 0
    for paragraph_id, exact_candidate in anchors:
        if stopped.is_set():
            break
        if indexing:
            record = records.get(paragraph_id)
            if record is None:
                with measure("lookup_read", "读取段落与已有特征"):
                    record = session.execute(select(*body_columns).where(snapshot.paragraph_id == paragraph_id)).one()
                    cache.stats["body_read_queries"] += 1
                    cache.stats["body_rows_read"] += 1
            raw, title, document_id = record
            body, title = cache.remember(paragraph_id, raw, title)
            postings.extend(
                {"term": key, "variant": value, "paragraph_id": paragraph_id, "document_id": document_id}
                for key, value in search_keys(body, title, fuzzy=fuzzy).items()
            )
        elif paragraph_id in matches:
            exact_candidate, candidates = matches[paragraph_id]
            if candidates:
                discover_anchor(session, job, models, cache, paragraph_id, candidates, exact_candidate, existing_pairs)
        job.paragraph_cursor = paragraph_id
        job.paragraphs_processed += 1
        processed += 1
        job.state = "running"
        if time.monotonic() >= deadline:
            break
    count("indexed_paragraphs" if indexing else "lookup_paragraphs", processed)
    if postings:
        count("indexed_keys", len(postings))
        with measure("index_write", "写入正文索引"):
            session.execute(models.terms.insert(), postings)
    if processed == len(anchors) < batch_size and not stopped.is_set():
        if indexing:
            # Populate statistics before probing a newly filled inverted index.
            with measure("index_write", "写入正文索引"):
                _term_command(session, "ANALYZE", models.terms.name)
            publish_exact_groups(session, models.terms)
            job.phase, job.paragraph_cursor, job.paragraphs_processed = "discover", "", 0
        else:
            with measure("index_cleanup", "释放临时正文索引"):
                _term_command(session, "TRUNCATE TABLE", models.terms.name)
            job.phase = "vector"


@timed("exact_groups", "统计完全相同正文的候选规模")
def publish_exact_groups(session, table):
    sizes = (select(func.count().label("size")).where(exact_terms(table))
             .group_by(table.c.term).having(func.count() > 1).subquery())
    try:
        with session.begin_nested():
            groups, paragraphs, twice_pairs, largest = session.execute(select(
                func.count(),
                func.coalesce(func.sum(sizes.c.size), 0),
                func.coalesce(func.sum(sizes.c.size * (sizes.c.size - 1)), 0),
                func.coalesce(func.max(sizes.c.size), 0),
            )).one()
    except SQLAlchemyError:
        count("exact_group_stats_failed")
        return
    count("exact_duplicate_groups", groups)
    count("exact_duplicate_paragraphs", int(paragraphs))
    count("exact_duplicate_possible_pairs", int(twice_pairs) // 2)
    count("exact_duplicate_largest_group", largest)


def _term_command(session, command, table):
    connection = session.connection()
    identifier = connection.dialect.identifier_preparer.quote_identifier(table)
    connection.exec_driver_sql(f"{command} {identifier}")


def refine_batch(session, job, models, cache, stopped):
    pair = models.Pair
    cache.select_run(job.run_id)
    with measure("candidate_read", "读取向量候选"):
        candidates = session.execute(
            select(pair.id, pair.left_id, pair.right_id, pair.conflict_only, pair.text_group)
            .where(pair.run_id == job.run_id, pair.similarity.is_not(None),
                   tuple_(pair.left_id, pair.right_id) > (job.cursor_left, job.cursor_right))
            .order_by(pair.left_id, pair.right_id)
            .limit(BATCH_SIZE)
        ).all()
    deadline = time.monotonic() + BATCH_SECONDS
    paragraph_ids = {paragraph_id for _, left, right, conflict_only, text_group in candidates
                     if not (conflict_only and text_group is not None) for paragraph_id in (left, right)}
    cache.load(session, models.ParagraphSnapshot, {pid for pid in paragraph_ids if pid not in cache.bodies},
               max_chars=PREFETCH_MAX_CHARS)
    updates = []
    parallel_ids = []
    parallel_tasks = []
    scanned = prefiltered = 0

    def save_result(pair_id, conflict_only, compared):
        result, group, score = compared
        if not conflict_only or group == "conflict":
            updates.append({"pair_id": pair_id, "rank": RANKS[result["kind"]], "comparison": result,
                            "group": group, "score": score})

    for pair_id, left_id, right_id, conflict_only, supplemented in candidates:
        if stopped.is_set():
            break
        job.cursor_left, job.cursor_right = left_id, right_id
        scanned += 1
        if conflict_only and supplemented is not None:
            continue
        left, right = cache.get_pair(session, models.ParagraphSnapshot, left_id, right_id)
        if conflict_only and cache.facts.rules_out_conflict(left, right):
            # Keep normal pairs and cold entries on the full comparison path.
            prefiltered += 1
        elif (cache.workers > 1 and left[0] != right[0]
                and max(len(left[0]), len(right[0]), len(left[1]), len(right[1])) <= PREFETCH_MAX_CHARS):
            parallel_ids.append(pair_id)
            parallel_tasks.append((left, right, conflict_only))
        else:
            save_result(pair_id, conflict_only, cache.compare(left, right, conflict_only=conflict_only))
        if time.monotonic() >= deadline:
            break
    if prefiltered:
        count("local_fact_prefilter_skipped", prefiltered)
        count("local_alignment_skipped", prefiltered)
    if parallel_tasks:
        for pair_id, (_, _, conflict_only), result in zip(
            parallel_ids, parallel_tasks, cache.compare_batch(parallel_tasks), strict=True,
        ):
            save_result(pair_id, conflict_only, result)
    if updates:
        write_comparisons(session, pair.__table__, updates)
        count("vector_write_batches")
        for group, amount in Counter(row["group"] for row in updates).items():
            count(f"vector_result_{group}", amount)
        count("vector_exact_results", sum(row["comparison"]["kind"] == "exact" for row in updates))
    if scanned < len(candidates) and not stopped.is_set():
        count("vector_batches_limited_by_time")
    count("refined_pairs", scanned)
    count("saved_vector_pairs", len(updates))
    job.processed += scanned
    job.state = "succeeded" if scanned == len(candidates) < BATCH_SIZE else "running"


@timed("comparison_write", "批量保存正文结果")
def write_comparisons(session, table, updates):
    if session.get_bind().dialect.name != "postgresql":
        with measure("update", "执行正文结果批量更新"):
            session.execute(table.update().where(table.c.id == bindparam("pair_id")).values(
                text_rank=bindparam("rank"), text_comparison=bindparam("comparison"),
                text_group=bindparam("group"), text_score=bindparam("score"),
            ), updates)
        return
    # Send one bounded batch and use the primary key to apply it in PostgreSQL.
    with measure("serialize", "序列化正文结果 JSON"):
        payload = json.dumps(updates, ensure_ascii=False, separators=(",", ":"))
        count("vector_write_json_bytes", len(payload.encode("utf-8")))
    rows = func.json_to_recordset(cast(bindparam("updates", type_=Text), JSON)).table_valued(
        column("pair_id", String), column("rank", Integer), column("group", String),
        column("score", Float), column("comparison", JSON),
    ).render_derived(with_types=True)
    with measure("update", "发送批次并执行 PostgreSQL 正文更新"):
        session.execute(table.update().where(table.c.id == rows.c.pair_id).values(
            text_rank=rows.c.rank, text_comparison=rows.c.comparison,
            text_group=rows.c.group, text_score=rows.c.score,
        ), {"updates": payload})


def finish_stage(run, job, state):
    job.state = state
    # Jobs created by the previous release may still be active on a scan
    # already marked successful. Finish their stored results in place.
    if run.phase != "text":
        return
    run.state, run.finished_at = state, now()
    if state == "succeeded":
        run.phase = "done"
    if state == "failed":
        run.error = job.error


TEXT_PHASE_LABELS = {"index": "建立正文索引", "discover": "正文补查", "vector": "核对向量候选"}


def accumulate_timing(previous, batch):
    previous = previous or {}
    stages = {row["id"]: dict(row) for row in previous.get("stages", [])}
    for row in batch["stages"]:
        total = stages.get(row["id"])
        if total is None:
            stages[row["id"]] = dict(row)
            continue
        for key in ("seconds", "self_seconds", "calls", "errors"):
            total[key] += row[key]
        total["max_seconds"] = max(total["max_seconds"], row["max_seconds"])
    counters = dict(previous.get("counters", {}))
    for key, value in batch["counters"].items():
        if key in {"body_cache_peak_bytes", "fact_cache_peak_bytes", "exact_duplicate_largest_group",
                   "text_workers", "text_memory_budget_bytes"}:
            counters[key] = max(counters.get(key, 0), value)
        else:
            counters[key] = counters.get(key, 0) + value
    return {
        "elapsed_seconds": previous.get("elapsed_seconds", 0) + batch["elapsed_seconds"],
        "unmeasured_seconds": previous.get("unmeasured_seconds", 0) + batch["unmeasured_seconds"],
        "stages": list(stages.values()), "counters": counters,
    }


def process_next(cache, stopped):
    with transaction() as session:
        session.execute(text("SET LOCAL statement_timeout = '15s'"))
        session.execute(text("SET LOCAL lock_timeout = '3s'"))
        for run_id in session.scalars(select(ScanTextRefinement.run_id)
                .join(Run, Run.id == ScanTextRefinement.run_id)
                .where(ScanTextRefinement.state.in_(ACTIVE), Run.config["chunk_first"].as_boolean().is_(True),
                       or_(Run.phase == "text", Run.state == "succeeded"),
                       Run.state.in_(("running", "succeeded")))
                .order_by(Run.created_at, Run.id).limit(8)).all():
            if stopped.is_set():
                return False
            # Registry before the job lock, matching the deletion path.
            try:
                models = result_models(session, run_id)
            except HTTPException as exc:
                if exc.status_code == 404:
                    continue
                raise
            run = session.scalar(select(Run).options(lazyload(Run.timing)).where(
                Run.id == run_id, Run.state.in_(("running", "succeeded")),
            ).with_for_update(key_share=True, skip_locked=True))
            if run is None:
                continue
            job = session.scalar(select(ScanTextRefinement)
                .where(ScanTextRefinement.run_id == run_id, ScanTextRefinement.state.in_(ACTIVE))
                .with_for_update(skip_locked=True))
            if job is None:
                continue
            if run.phase == "text" and run.cancel_requested:
                finish_stage(run, job, "cancelled")
                return True
            timing = RunTiming(run_id)
            try:
                with session.begin_nested(), timing.activate():
                    if job.version < VERSION:
                        job.version, job.phase = VERSION, "index"
                        job.processed = 0
                        job.cursor_left = job.cursor_right = ""
                    phase = job.phase
                    with measure(phase, TEXT_PHASE_LABELS[phase]):
                        cache.select_run(job.run_id)
                        with use_fact_cache(cache.facts):
                            if phase in {"index", "discover"}:
                                discovery_batch(session, job, models, cache, stopped)
                            else:
                                refine_batch(session, job, models, cache, stopped)
                                if job.state == "succeeded":
                                    finish_stage(run, job, "succeeded")
                        cache.publish_metrics()
            except Exception as exc:
                log.warning("正文检测批次失败 run_id=%s phase=%s (%s)", run_id, job.phase, type(exc).__name__)
                job.error = "正文检测中断，可从上次进度重试"
                finish_stage(run, job, "failed")
            timing.finish()
            job.timing = accumulate_timing(job.timing, timing.snapshot())
            return True
    return False
