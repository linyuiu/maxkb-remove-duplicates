"""Refine stored vector candidates in resumable, bounded transactions."""

from collections import OrderedDict
import logging
from sys import getsizeof
import time

import httpx
from fastapi import HTTPException
from sqlalchemy import bindparam, func, or_, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert

from .db import transaction
from .models import Run, ScanParagraphRef, ScanTextRefinement, uid
from .result_storage import exact_terms, result_models
from .text_candidates import exact_lookup, lexical_candidates, search_keys
from .text_comparison import RANKS, compare_bodies, normalize_body
from .text_facts import find_conflicts
from . import text_semantic_review

log = logging.getLogger(__name__)
BATCH_SIZE = 64
DISCOVERY_BATCH_SIZE = 16
HASH_BATCH_SIZE = 128
VERSION = 2
BATCH_SECONDS = 0.75
CACHE_BYTES = 8 * 1024**2
CACHE_ENTRIES = 512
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
                "version": job.version, "phase": job.phase, "paragraphs_processed": job.paragraphs_processed,
                "model_attempted": job.model_attempted, "model_failures": job.model_failures}
    return None


class BodyCache:
    def __init__(self):
        self.run_id = None
        self.bodies = OrderedDict()
        self.bytes = 0

    def select_run(self, run_id):
        if self.run_id != run_id:
            self.run_id = run_id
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

    def load(self, session, snapshot, missing, *, max_chars=None):
        if not missing:
            return {}
        content = func.coalesce(snapshot.data["content"].as_string(), "")
        query = select(snapshot.paragraph_id, content, snapshot.data["title"].as_string()).where(snapshot.paragraph_id.in_(missing))
        if max_chars is not None:
            query = query.where(func.length(content) <= max_chars)
        loaded = {}
        for paragraph_id, raw_body, title in session.execute(query):
            body = normalize_body(raw_body)
            entry = (body, title or "")
            loaded[paragraph_id] = entry
            size = body_size(entry)
            if size > CACHE_BYTES:
                continue
            while len(self.bodies) >= CACHE_ENTRIES or self.bytes + size > CACHE_BYTES:
                _, previous = self.bodies.popitem(last=False)
                self.bytes -= body_size(previous)
            self.bodies[paragraph_id] = entry
            self.bytes += size
        return loaded


def body_size(entry):
    return getsizeof(entry) + sum(map(getsizeof, entry))


def classify(left, right):
    left_body, left_title = left
    right_body, right_title = right
    result = compare_bodies(left_body, right_body)
    kind = result["kind"]
    coverage = result.get("left_coverage")
    score = min(coverage, result["right_coverage"]) if coverage is not None else 0.0
    conflicts = [] if kind == "exact" else find_conflicts(left_body, right_body, left_title, right_title)
    if conflicts:
        result.update(kind="conflict", conflicts=conflicts)
        # More corresponding incompatible statements surface first.
        return result, "conflict", float(len(conflicts))
    group = "duplicate" if kind in {"exact", "contains", "near"} else "other"
    return result, group, score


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
        result, group, score = classify(*cache.get_pair(session, models.ParagraphSnapshot, left, right))
        if group == "other" or (result["kind"] == "exact" and candidate != exact):
            continue
        if candidate in existing:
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
    content = snapshot.data["content"].as_string()
    records = {}
    if not indexing and not fuzzy:
        # Probe only compact hashes, in batches. Read bodies again solely
        # for hash matches that need confirmation.
        exact = exact_lookup(term, term.c.term, term.c.paragraph_id, term.c.document_id, exclude)
        anchors = session.execute(select(term.c.paragraph_id, exact.label("peer"))
            .where(exact_terms(term), term.c.paragraph_id > job.paragraph_cursor)
            .order_by(term.c.paragraph_id).limit(batch_size)).all()
    else:
        anchors = [(pid, None) for pid in session.scalars(
            select(snapshot.paragraph_id).where(snapshot.paragraph_id > job.paragraph_cursor)
            .order_by(snapshot.paragraph_id).limit(batch_size)
        )]
        body_columns = (content, snapshot.data["title"].as_string(), snapshot.data["document_id"].as_string())
        records = {pid: (raw, title, doc) for pid, raw, title, doc in session.execute(
            select(snapshot.paragraph_id, *body_columns)
            .where(snapshot.paragraph_id.in_([pid for pid, _ in anchors]),
                   func.length(func.coalesce(content, "")) <= PREFETCH_MAX_CHARS)
        )}
    deadline = time.monotonic() + BATCH_SECONDS
    postings = []
    processed = 0
    for paragraph_id, exact_candidate in anchors:
        if stopped.is_set():
            break
        if not indexing and not fuzzy:
            discover_anchor(session, job, models, cache, paragraph_id, set(), exact_candidate)
        else:
            record = records.get(paragraph_id)
            if record is None:
                record = session.execute(select(*body_columns).where(snapshot.paragraph_id == paragraph_id)).one()
            raw, title, document_id = record
            keys = search_keys(normalize_body(raw), title, fuzzy=fuzzy)
            if indexing:
                postings.extend(
                    {"term": key, "variant": value, "paragraph_id": paragraph_id, "document_id": document_id}
                    for key, value in keys.items()
                )
            elif keys:
                digest = next(iter(keys))
                del keys[digest]
                exact_candidate = session.scalar(select(exact_lookup(term, digest, paragraph_id, document_id, exclude)))
                candidates = set(lexical_candidates(session, term, keys, paragraph_id, document_id, exclude))
                discover_anchor(session, job, models, cache, paragraph_id, candidates, exact_candidate)
        job.paragraph_cursor = paragraph_id
        job.paragraphs_processed += 1
        processed += 1
        job.state = "running"
        if time.monotonic() >= deadline:
            break
    if postings:
        session.execute(models.terms.insert(), postings)
    if processed == len(anchors) < batch_size and not stopped.is_set():
        if indexing:
            # Populate statistics before probing a newly filled inverted index.
            _term_command(session, "ANALYZE", models.terms.name)
            job.phase, job.paragraph_cursor, job.paragraphs_processed = "discover", "", 0
        else:
            _term_command(session, "TRUNCATE TABLE", models.terms.name)
            job.phase = "vector"


def _term_command(session, command, table):
    connection = session.connection()
    identifier = connection.dialect.identifier_preparer.quote_identifier(table)
    connection.exec_driver_sql(f"{command} {identifier}")


def refine_batch(session, job, models, cache, stopped):
    pair = models.Pair
    cache.select_run(job.run_id)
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
    model = text_semantic_review.settings()
    scanned = 0
    for pair_id, left_id, right_id, conflict_only, supplemented in candidates:
        if stopped.is_set():
            break
        job.cursor_left, job.cursor_right = left_id, right_id
        scanned += 1
        if conflict_only and supplemented is not None:
            continue
        left, right = cache.get_pair(session, models.ParagraphSnapshot, left_id, right_id)
        result, group, score = classify(left, right)
        if (model and result["kind"] == "difference" and (conflict_only or score >= 0.65)
                and max(len(left[0]), len(right[0])) <= 1200
                and job.model_attempted < text_semantic_review.ATTEMPT_LIMIT
                and job.model_failures < text_semantic_review.FAILURE_LIMIT):
            job.model_attempted += 1
            try:
                evidence = text_semantic_review.review(model, left, right, result["differences"])
            except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, KeyError, AttributeError):
                job.model_failures += 1
            else:
                if evidence:
                    result.update(kind="conflict", conflicts=evidence)
                    group, score = "conflict", 0.5
        if not conflict_only or group == "conflict":
            updates.append({"pair_id": pair_id, "rank": RANKS[result["kind"]], "comparison": result,
                            "group": group, "score": score})
        if time.monotonic() >= deadline:
            break
    if updates:
        table = pair.__table__
        session.execute(table.update().where(table.c.id == bindparam("pair_id")).values(
            text_rank=bindparam("rank"), text_comparison=bindparam("comparison"),
            text_group=bindparam("group"), text_score=bindparam("score"),
        ), updates)
    job.processed += scanned
    job.state = "succeeded" if scanned == len(candidates) < BATCH_SIZE else "running"


def process_next(cache, stopped):
    with transaction() as session:
        session.execute(text("SET LOCAL statement_timeout = '15s'"))
        session.execute(text("SET LOCAL lock_timeout = '3s'"))
        for run_id in session.scalars(select(ScanTextRefinement.run_id)
                .join(Run, Run.id == ScanTextRefinement.run_id)
                .where(ScanTextRefinement.state.in_(ACTIVE), Run.config["chunk_first"].as_boolean().is_(True))
                .order_by(ScanTextRefinement.run_id).limit(8)).all():
            if stopped.is_set():
                return False
            # Registry before the job lock, matching the deletion path.
            try:
                models = result_models(session, run_id)
            except HTTPException as exc:
                if exc.status_code == 404:
                    continue
                raise
            job = session.scalar(select(ScanTextRefinement)
                .where(ScanTextRefinement.run_id == run_id, ScanTextRefinement.state.in_(ACTIVE))
                .with_for_update(skip_locked=True))
            if job is None:
                continue
            try:
                with session.begin_nested():
                    if job.version < VERSION:
                        job.version, job.phase = VERSION, "index"
                        job.processed = 0
                        job.cursor_left = job.cursor_right = ""
                    cache.select_run(job.run_id)
                    if job.phase in {"index", "discover"}:
                        discovery_batch(session, job, models, cache, stopped)
                    else:
                        refine_batch(session, job, models, cache, stopped)
            except Exception as exc:
                log.warning("正文检测批次失败 run_id=%s phase=%s (%s)", run_id, job.phase, type(exc).__name__)
                job.state, job.error = "failed", "正文检测中断，可从上次进度重试"
            return True
    return False
