"""Refine stored vector candidates in resumable, bounded transactions."""

from collections import OrderedDict, defaultdict
from functools import lru_cache
import logging
from sys import getsizeof
import time

from fastapi import HTTPException
from sqlalchemy import Float, Integer, JSON, String, bindparam, column, func, or_, select, text, tuple_
from sqlalchemy.orm import lazyload
from sqlalchemy.dialects.postgresql import insert

from .db import transaction
from .models import Run, ScanParagraphRef, ScanTextRefinement, now, uid
from .profiling import RunTiming, count, measure, timed
from .result_storage import exact_terms, result_models
from .text_candidates import exact_lookup, lexical_candidates, search_keys
from .text_comparison import RANKS, compare_bodies, normalize_body
from .text_facts import find_conflicts

log = logging.getLogger(__name__)
BATCH_SIZE = 512
DISCOVERY_BATCH_SIZE = 16
HASH_BATCH_SIZE = 128
VERSION = 2
BATCH_SECONDS = 0.75
CACHE_BYTES = 16 * 1024**2
CACHE_ENTRIES = 2048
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
    def __init__(self):
        self.run_id = None
        self.bodies = OrderedDict()
        self.bytes = 0
        self.classify_cached = lru_cache(maxsize=1024)(classify)

    def compare(self, left, right, *, conflict_only):
        if sum(len(text) for text in (*left, *right)) <= COMPARE_CACHE_CHARS:
            return self.classify_cached(left, right, conflict_only=conflict_only)
        return classify(left, right, conflict_only=conflict_only)

    def select_run(self, run_id):
        if self.run_id != run_id:
            self.run_id = run_id
            self.classify_cached.cache_clear()
            self.bodies.clear()
            self.bytes = 0

    def get_pair(self, session, snapshot, left_id, right_id):
        ids = (left_id, right_id)
        known = {}
        for paragraph_id in ids:
            if paragraph_id in self.bodies:
                known[paragraph_id] = self.bodies[paragraph_id]
                self.bodies.move_to_end(paragraph_id)
        known.update(self.load(session, snapshot, set(ids) - known.keys()))
        return known[left_id], known[right_id]

    @timed("body_read", "读取正文快照")
    def load(self, session, snapshot, missing, *, max_chars=None):
        if not missing:
            return {}
        content = func.coalesce(snapshot.data["content"].as_string(), "")
        query = select(snapshot.paragraph_id, content, snapshot.data["title"].as_string()).where(snapshot.paragraph_id.in_(missing))
        if max_chars is not None:
            query = query.where(func.length(content) <= max_chars)
        loaded = {}
        for paragraph_id, raw_body, title in session.execute(query):
            loaded[paragraph_id] = self.remember(paragraph_id, raw_body, title)
        return loaded

    def remember(self, paragraph_id, raw_body, title):
        known = self.bodies.get(paragraph_id)
        if known is not None:
            self.bodies.move_to_end(paragraph_id)
            return known
        with measure("prepare_body", "规范化并缓存段落"):
            entry = (normalize_body(raw_body), title or "")
            size = body_size(entry)
            if size <= CACHE_BYTES:
                while len(self.bodies) >= CACHE_ENTRIES or self.bytes + size > CACHE_BYTES:
                    _, previous = self.bodies.popitem(last=False)
                    self.bytes -= body_size(previous)
                self.bodies[paragraph_id] = entry
                self.bytes += size
            count("preparations")
        return entry


def body_size(entry):
    return getsizeof(entry) + sum(map(getsizeof, entry))


def classify(left, right, *, conflict_only=False):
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
    result = compare_bodies(left_body, right_body)
    kind = result["kind"]
    coverage = result.get("left_coverage")
    score = min(coverage, result["right_coverage"]) if coverage is not None else 0.0
    if conflicts:
        result.update(kind="conflict", conflicts=conflicts)
        # More corresponding incompatible statements surface first.
        return result, "conflict", float(len(conflicts))
    group = "duplicate" if kind in {"exact", "contains", "near"} else "other"
    return result, group, score


@timed("supplement_compare", "核对补查候选")
def discover_anchor(session, job, models, cache, paragraph_id, candidates, exact):
    if exact is not None:
        candidates.add(exact)
    if not candidates:
        return
    pair = models.Pair
    existing = {}
    for own, peer in ((pair.left_id, pair.right_id), (pair.right_id, pair.left_id)):
        for target, pair_id, conflict_only in session.execute(
            select(peer, pair.id, pair.conflict_only).where(own == paragraph_id, peer.in_(candidates))
        ):
            existing[target] = (pair_id, conflict_only)
    candidates -= {target for target, (_, conflict_only) in existing.items() if not conflict_only}
    if not candidates:
        return
    cache.load(session, models.ParagraphSnapshot, candidates - cache.bodies.keys(), max_chars=PREFETCH_MAX_CHARS)
    refs = dict(session.execute(select(ScanParagraphRef.paragraph_id, ScanParagraphRef.review_status)
        .where(ScanParagraphRef.run_id == job.run_id,
               ScanParagraphRef.paragraph_id.in_(candidates | {paragraph_id}))).all())
    rows = []
    for candidate in sorted(candidates):
        left, right = sorted((paragraph_id, candidate))
        result, group, score = cache.compare(*cache.get_pair(session, models.ParagraphSnapshot, left, right),
                                             conflict_only=False)
        if group == "other" or (result["kind"] == "exact" and candidate != exact):
            continue
        if candidate in existing:
            with measure("supplement_write", "保存补查结果"):
                session.execute(pair.__table__.update().where(pair.id == existing[candidate][0]).values(
                    text_group=group, text_score=score, text_rank=RANKS[result["kind"]], text_comparison=result,
                ))
            continue
        statuses = {refs.get(left), refs.get(right)}
        status = "resolved" if "resolved" in statuses else "source_changed" if "source_changed" in statuses else "pending"
        rows.append({
            "id": f"{job.run_id}:{uid()}", "run_id": job.run_id, "left_id": left, "right_id": right,
            "text_group": group, "text_score": score, "text_rank": RANKS[result["kind"]],
            "text_comparison": result, "status": status,
        })
    if rows:
        with measure("supplement_write", "保存补查结果"):
            session.execute(insert(pair.__table__).on_conflict_do_nothing(
                index_elements=["run_id", "left_id", "right_id"]), rows)


def discovery_batch(session, job, models, cache, stopped):
    snapshot = models.ParagraphSnapshot
    indexing = job.phase == "index"
    config = session.get(Run, job.run_id).config
    fuzzy = config.get("text_search", False)
    exclude = config.get("exclude_same_document", False)
    term = models.terms
    batch_size = DISCOVERY_BATCH_SIZE if fuzzy else HASH_BATCH_SIZE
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
            raw, title, document_id = record
            body, title = cache.remember(paragraph_id, raw, title)
            postings.extend(
                {"term": key, "variant": value, "paragraph_id": paragraph_id, "document_id": document_id}
                for key, value in search_keys(body, title, fuzzy=fuzzy).items()
            )
        elif fuzzy:
            keys = stored_keys.get(paragraph_id)
            if keys:
                digest = next(key for key in keys if key.startswith("e"))
                del keys[digest]
                document_id = documents[paragraph_id]
                exact_candidate = session.scalar(select(exact_lookup(term, digest, paragraph_id, document_id, exclude)))
                candidates = set(lexical_candidates(session, term, keys, paragraph_id, document_id, exclude))
                discover_anchor(session, job, models, cache, paragraph_id, candidates, exact_candidate)
        elif exact_candidate is not None:
            discover_anchor(session, job, models, cache, paragraph_id, set(), exact_candidate)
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
            job.phase, job.paragraph_cursor, job.paragraphs_processed = "discover", "", 0
        else:
            with measure("index_cleanup", "释放临时正文索引"):
                _term_command(session, "TRUNCATE TABLE", models.terms.name)
            job.phase = "vector"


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
    cache.load(session, models.ParagraphSnapshot, paragraph_ids - cache.bodies.keys(),
               max_chars=PREFETCH_MAX_CHARS)
    updates = []
    scanned = 0
    for pair_id, left_id, right_id, conflict_only, supplemented in candidates:
        if stopped.is_set():
            break
        job.cursor_left, job.cursor_right = left_id, right_id
        scanned += 1
        if conflict_only and supplemented is not None:
            continue
        left, right = cache.get_pair(session, models.ParagraphSnapshot, left_id, right_id)
        result, group, score = cache.compare(left, right, conflict_only=conflict_only)
        if not conflict_only or group == "conflict":
            updates.append({"pair_id": pair_id, "rank": RANKS[result["kind"]], "comparison": result,
                            "group": group, "score": score})
        if time.monotonic() >= deadline:
            break
    if updates:
        write_comparisons(session, pair.__table__, updates)
    count("refined_pairs", scanned)
    count("saved_vector_pairs", len(updates))
    job.processed += scanned
    job.state = "succeeded" if scanned == len(candidates) < BATCH_SIZE else "running"


@timed("comparison_write", "批量保存正文结果")
def write_comparisons(session, table, updates):
    if session.get_bind().dialect.name != "postgresql":
        session.execute(table.update().where(table.c.id == bindparam("pair_id")).values(
            text_rank=bindparam("rank"), text_comparison=bindparam("comparison"),
            text_group=bindparam("group"), text_score=bindparam("score"),
        ), updates)
        return
    # Send one bounded batch and use the primary key to apply it in PostgreSQL.
    rows = func.json_to_recordset(bindparam("updates", type_=JSON)).table_valued(
        column("pair_id", String), column("rank", Integer), column("group", String),
        column("score", Float), column("comparison", JSON),
    ).render_derived(with_types=True)
    session.execute(table.update().where(table.c.id == rows.c.pair_id).values(
        text_rank=rows.c.rank, text_comparison=rows.c.comparison,
        text_group=rows.c.group, text_score=rows.c.score,
    ), {"updates": updates})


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
                        if phase in {"index", "discover"}:
                            discovery_batch(session, job, models, cache, stopped)
                        else:
                            refine_batch(session, job, models, cache, stopped)
                            if job.state == "succeeded":
                                finish_stage(run, job, "succeeded")
            except Exception as exc:
                log.warning("正文检测批次失败 run_id=%s phase=%s (%s)", run_id, job.phase, type(exc).__name__)
                job.error = "正文检测中断，可从上次进度重试"
                finish_stage(run, job, "failed")
            timing.finish()
            job.timing = accumulate_timing(job.timing, timing.snapshot())
            return True
    return False
