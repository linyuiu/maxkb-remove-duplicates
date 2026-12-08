"""Refine stored vector candidates in resumable, bounded transactions."""

from collections import OrderedDict
import logging
from sys import getsizeof
import time

from fastapi import HTTPException
from sqlalchemy import bindparam, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert

from .db import transaction
from .models import ScanTextRefinement
from .result_storage import result_models
from .text_comparison import RANKS, compare_bodies, normalize_body

log = logging.getLogger(__name__)
BATCH_SIZE = 64
BATCH_SECONDS = 0.75
CACHE_BYTES = 8 * 1024**2
CACHE_ENTRIES = 512
PREFETCH_MAX_CHARS = 8192
ACTIVE = ("queued", "running")


def queue(session, run_id):
    statement = insert(ScanTextRefinement).values(run_id=run_id)
    session.execute(statement.on_conflict_do_update(
        index_elements=[ScanTextRefinement.run_id],
        set_={"state": "queued", "error": None},
        where=ScanTextRefinement.state == "failed",
    ))


def progress(job):
    if job:
        return {"state": job.state, "processed": job.processed, "error": job.error}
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
        content = snapshot.data["content"].as_string()
        query = select(snapshot.paragraph_id, content).where(snapshot.paragraph_id.in_(missing))
        if max_chars is not None:
            query = query.where(func.length(content) <= max_chars)
        loaded = {}
        for paragraph_id, raw_body in session.execute(query):
            body = normalize_body(raw_body)
            loaded[paragraph_id] = body
            size = getsizeof(body)
            if size > CACHE_BYTES:
                continue
            while len(self.bodies) >= CACHE_ENTRIES or self.bytes + size > CACHE_BYTES:
                _, previous = self.bodies.popitem(last=False)
                self.bytes -= getsizeof(previous)
            self.bodies[paragraph_id] = body
            self.bytes += size
        return loaded


def refine_batch(session, job, models, cache, stopped):
    pair = models.Pair
    cache.select_run(job.run_id)
    candidates = session.execute(
        select(pair.id, pair.left_id, pair.right_id)
        .where(pair.run_id == job.run_id,
               tuple_(pair.left_id, pair.right_id) > (job.cursor_left, job.cursor_right))
        .order_by(pair.left_id, pair.right_id)
        .limit(BATCH_SIZE)
    ).all()
    deadline = time.monotonic() + BATCH_SECONDS
    paragraph_ids = {paragraph_id for _, left, right in candidates for paragraph_id in (left, right)}
    cache.load(session, models.ParagraphSnapshot, paragraph_ids - cache.bodies.keys(),
               max_chars=PREFETCH_MAX_CHARS)
    updates = []
    for pair_id, left_id, right_id in candidates:
        if stopped.is_set():
            break
        result = compare_bodies(*cache.get_pair(session, models.ParagraphSnapshot, left_id, right_id))
        updates.append({"pair_id": pair_id, "rank": RANKS[result["kind"]], "comparison": result})
        job.cursor_left, job.cursor_right = left_id, right_id
        if time.monotonic() >= deadline:
            break
    if updates:
        table = pair.__table__
        session.execute(table.update().where(table.c.id == bindparam("pair_id")).values(
            text_rank=bindparam("rank"), text_comparison=bindparam("comparison"),
        ), updates)
    job.processed += len(updates)
    job.state = "succeeded" if len(updates) == len(candidates) < BATCH_SIZE else "running"


def process_next(cache, stopped):
    with transaction() as session:
        session.execute(text("SET LOCAL statement_timeout = '15s'"))
        session.execute(text("SET LOCAL lock_timeout = '3s'"))
        for run_id in session.scalars(select(ScanTextRefinement.run_id)
                .where(ScanTextRefinement.state.in_(ACTIVE))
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
                    refine_batch(session, job, models, cache, stopped)
            except Exception as exc:
                log.warning("原文精排批次失败 run_id=%s (%s)", run_id, type(exc).__name__)
                job.state, job.error = "failed", "原文精排中断，可重试未完成的候选"
            return True
    return False
