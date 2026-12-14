"""Exhaustive cosine comparison with bounded arrays and temporary disk snapshots."""

from array import array
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby
import heapq
import math
import os
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
from .profiling import measure, timed, count

ENGINE = "blocked-matrix-v1"
RESULT_BATCH = 500
MAX_BLOCK_SIZE = 4096
RESERVE_BYTES = 16 * 1024**2


def positive_env(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须介于 {minimum} 和 {maximum} 之间")
    return value


def available_cpus():
    cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    if hasattr(os, "sched_getaffinity"):
        cpus = min(cpus, len(os.sched_getaffinity(0)))
    # Linux containers can expose all host cores while having a smaller CPU quota.
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return cpus


# Bound native pools before NumPy initializes them, including macOS Accelerate.
_initial_threads = str(min(available_cpus(), positive_env("SCAN_THREADS", 4, 1, 64)))
for _thread_env in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS",
                    "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ[_thread_env] = _initial_threads

import numpy as np
from threadpoolctl import threadpool_limits


def working_bytes(block_size, dimension):
    # Two float64 vector blocks, one score tile, metadata/masks and native workspace.
    return RESERVE_BYTES + 16 * block_size * dimension + 8 * block_size**2 + 4096 * block_size


@dataclass(frozen=True)
class MatrixSettings:
    memory_mb: int
    threads: int

    @classmethod
    def load(cls):
        return cls(
            positive_env("SCAN_MEMORY_MB", 2048, 32, 2048),
            min(available_cpus(), positive_env("SCAN_THREADS", 4, 1, 64)),
        )

    def block_size(self, requested, dimension):
        if not 1 <= requested <= MAX_BLOCK_SIZE:
            raise ValueError(f"矩阵块大小必须介于 1 和 {MAX_BLOCK_SIZE} 之间")
        lo, hi = 0, requested
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if working_bytes(mid, dimension) <= self.memory_mb * 1024**2:
                lo = mid
            else:
                hi = mid - 1
        if not lo:
            raise ValueError("扫描内存预算不足以容纳一个向量块")
        return lo


@dataclass
class VectorBlock:
    values: np.ndarray
    embedding_ids: list
    paragraph_ids: list
    paragraph_keys: np.ndarray
    document_keys: np.ndarray
    chunk_counts: list[int]


class VectorStore:
    """Sequential binary vectors plus a disk-backed, bounded-cache metadata index.

    Read blocks into ordinary arrays instead of mapping the entire file: this also
    bounds resident vector pages on systems where mmap pages are charged to a cgroup.
    """

    def __init__(self):
        self.directory = None
        self.file = None
        self.db = None
        self.count = 0
        self.dimension = None

    def __enter__(self):
        root = os.environ.get("SCAN_TEMP_DIR")
        if not root and os.environ.get("INGESTION_DATA_DIR"):
            root = str(Path(os.environ["INGESTION_DATA_DIR"]) / ".scan-tmp")
        if root:
            Path(root).mkdir(parents=True, exist_ok=True)
        self.directory = TemporaryDirectory(prefix="maxkb-scan-", dir=root)
        try:
            self.file = open(Path(self.directory.name) / "vectors.bin", "w+b", buffering=0)
            self.db = sqlite3.connect(Path(self.directory.name) / "metadata.sqlite")
            self.db.executescript("""
                PRAGMA cache_size=-2048;
                PRAGMA temp_store=FILE;
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                CREATE TABLE groups (
                    id INTEGER PRIMARY KEY, kind TEXT, source_id TEXT,
                    UNIQUE(kind, source_id)
                );
                CREATE TABLE paragraph_counts (
                    paragraph_key INTEGER PRIMARY KEY, chunks INTEGER
                );
                CREATE TABLE chunks (
                    ordinal INTEGER PRIMARY KEY, embedding_id TEXT,
                    paragraph_key INTEGER, document_key INTEGER
                );
            """)
            self.group_key = lru_cache(maxsize=2048)(self._group_key)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        if hasattr(self, "group_key"):
            self.group_key.cache_clear()
        try:
            if self.file:
                self.file.close()
            if self.db:
                self.db.close()
        finally:
            if self.directory:
                self.directory.cleanup()

    def _group_key(self, kind, source_id):
        self.db.execute("INSERT OR IGNORE INTO groups(kind,source_id) VALUES (?,?)", (kind, source_id))
        return self.db.execute("SELECT id FROM groups WHERE kind=? AND source_id=?", (kind, source_id)).fetchone()[0]

    def append(self, row):
        raw = row["vector"]
        if isinstance(raw, (bytes, bytearray, memoryview)):
            # pgvector's send format: network-endian int16 dimension/reserved,
            # followed by the stored float32 coordinates. No decimal conversion.
            if len(raw) < 4:
                raise ValueError(f"向量 {row['embedding_id']} 的二进制格式无效")
            dimension, reserved = struct.unpack_from("!HH", raw)
            if not 1 <= dimension <= 16000 or reserved or len(raw) != 4 + dimension * 4:
                raise ValueError(f"向量 {row['embedding_id']} 的二进制格式无效")
            vector = np.frombuffer(raw, dtype=">f4", offset=4).astype(np.float64)
        elif isinstance(raw, str):
            # Round to pgvector's stored float32 values before computing in float64.
            vector = np.fromstring(raw.strip()[1:-1], sep=",", dtype=np.float32).astype(np.float64)
        else:
            vector = np.asarray(raw, dtype=np.float32).astype(np.float64)
        if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
            raise ValueError(f"向量 {row['embedding_id']} 为空或包含非有限值")
        if self.dimension is not None and vector.size != self.dimension:
            raise ValueError("向量维度不一致")
        scale = np.max(np.abs(vector))
        if scale <= 0:
            raise ValueError(f"向量 {row['embedding_id']} 是零向量")
        vector /= scale
        vector /= math.sqrt(float(vector @ vector))
        self.dimension = vector.size
        data = memoryview(vector).cast("B")
        while data:
            written = self.file.write(data)
            if not written:
                raise OSError("无法写入临时向量快照")
            data = data[written:]
        self.db.execute(
            "INSERT INTO chunks VALUES (?,?,?,?)",
            (self.count, str(row["embedding_id"]), self.group_key("p", row["paragraph_id"]),
             self.group_key("d", row["document_id"])),
        )
        self.count += 1

    def flush(self):
        self.db.commit()

    def prepare_paragraphs(self):
        self.db.execute("""
            INSERT INTO paragraph_counts
            SELECT paragraph_key, count(*) FROM chunks GROUP BY paragraph_key
        """)
        self.flush()
        return self.db.execute("SELECT count(*) FROM paragraph_counts").fetchone()[0]

    def paragraph_chunks(self, paragraph_id):
        row = self.db.execute("""
            SELECT c.chunks FROM paragraph_counts c JOIN groups p ON p.id=c.paragraph_key
            WHERE p.kind='p' AND p.source_id=?
        """, (paragraph_id,)).fetchone()
        if row is None:
            raise ValueError(f"段落 {paragraph_id} 不在本次向量快照中")
        return row[0]

    def comparisons(self, exclude_same_document):
        column = "document_key" if exclude_same_document else "paragraph_key"
        excluded = self.db.execute(
            f"SELECT coalesce(sum(n*(n-1)/2),0) FROM (SELECT count(*) n FROM chunks GROUP BY {column})"
        ).fetchone()[0]
        return self.count * (self.count - 1) // 2 - int(excluded)

    @timed("block_read", "读取本地矩阵块")
    def read_block(self, start, width):
        size = min(width, self.count - start)
        with measure("vectors", "读取本地向量文件"):
            values = np.empty((size, self.dimension), dtype=np.float64)
            self.file.seek(start * self.dimension * 8)
            target = memoryview(values).cast("B")
            offset = 0
            while offset < len(target):
                size_read = self.file.readinto(target[offset:])
                if not size_read:
                    raise ValueError("临时向量快照不完整")
                offset += size_read
        with measure("metadata", "读取本地块索引及组装"):
            rows = self.db.execute("""
                SELECT c.embedding_id, p.source_id, c.paragraph_key, c.document_key, n.chunks
                FROM chunks c JOIN groups p ON p.id=c.paragraph_key
                LEFT JOIN paragraph_counts n ON n.paragraph_key=c.paragraph_key
                WHERE c.ordinal>=? AND c.ordinal<? ORDER BY c.ordinal
            """, (start, start + size)).fetchall()
            if len(rows) != size:
                raise ValueError("临时向量索引不完整")
            return VectorBlock(
                values, [r[0] for r in rows], [r[1] for r in rows],
                np.array([r[2] for r in rows], dtype=np.int64),
                np.array([r[3] for r in rows], dtype=np.int64),
                [r[4] for r in rows],
            )


def matching_size(roots, neighbors, check):
    """Find a maximum one-to-one matching by augmenting paths."""
    matched_left, matched_right = {}, {}
    for root in roots:
        check()
        queue = deque([root])
        reached_by = {}
        while queue:
            left = queue.popleft()
            for index, right in enumerate(neighbors(left)):
                if index % 1024 == 0:
                    check()
                if right in reached_by:
                    continue
                reached_by[right] = left
                if right in matched_right:
                    queue.append(matched_right[right])
                    continue
                # Flip the path from the free right chunk back to the free root.
                while right is not None:
                    left = reached_by[right]
                    previous = matched_left.get(left)
                    matched_left[left] = right
                    matched_right[right] = left
                    right = previous
                queue.clear()
                break
    return len(matched_left)


LOCAL_CONFLICT_LIMIT = 12
LOCAL_CONFLICT_BATCH = 200
LOCAL_HEAP_ANCHORS = 32768
# Very dense individual pairs can still use the disk-backed matcher.
COVERAGE_EDGE_LIMIT = 262_144


def coverage_match(db, source_id, embedding_id, short_key, long_key, score, matched,
                   short_count, long_count, best_edge=None):
    short_id, long_id = source_id(short_key), source_id(long_key)
    # Ties follow the same canonical embedding-ID order as the matrix path.
    reverse = short_id > long_id
    if best_edge is not None:
        short_e, long_e = map(embedding_id, best_edge)
    else:
        score_order = "b.embedding_id,a.embedding_id" if reverse else "a.embedding_id,b.embedding_id"
        short_e, long_e = db.execute(f"""
            SELECT a.embedding_id,b.embedding_id FROM coverage_edges e
            JOIN chunks a ON a.ordinal=e.short_chunk JOIN chunks b ON b.ordinal=e.long_chunk
            WHERE e.short_key=? AND e.long_key=? AND e.score=?
            ORDER BY {score_order} LIMIT 1
        """, (short_key, long_key, score)).fetchone()
    if reverse:
        short_id, long_id = long_id, short_id
        short_e, long_e = long_e, short_e
        short_count, long_count = long_count, short_count
    return dict(left_id=short_id, right_id=long_id, similarity=score,
                left_embedding_id=short_e, right_embedding_id=long_e,
                matched_chunks=matched, left_chunks=short_count, right_chunks=long_count)


def keep_local_neighbors(db, pending):
    if not pending:
        return
    db.executemany("INSERT INTO local_neighbors VALUES (?,?,?,?)", pending)
    anchors = sorted({row[0] for row in pending})
    placeholders = ",".join("?" for _ in anchors)
    db.execute(f"""
        DELETE FROM local_neighbors WHERE (anchor,peer) IN (
            SELECT anchor,peer FROM (
                SELECT anchor,peer,row_number() OVER (
                    PARTITION BY anchor ORDER BY score DESC,matched DESC,g.source_id
                ) AS n FROM local_neighbors JOIN groups g ON g.id=peer WHERE anchor IN ({placeholders})
            ) ranked WHERE n>?
        )
    """, (*anchors, LOCAL_CONFLICT_LIMIT))
    pending.clear()


def disk_matching_size(db, key, check):
    roots = db.execute("""
        SELECT DISTINCT short_chunk FROM coverage_edges WHERE short_key=? AND long_key=?
    """, key)

    def neighbors(chunk):
        return (row[0] for row in db.execute("""
            SELECT long_chunk FROM coverage_edges WHERE short_key=? AND long_key=? AND short_chunk=?
        """, (*key, chunk)))

    return matching_size((row[0] for row in roots), neighbors, check)


def coverage_metadata(db, include_local_conflicts, budget, check):
    # Dense keys are local to the snapshot. Avoid two SQLite lookups per edge
    # and derive a stable tie order from external IDs, independent of COPY order.
    length = db.execute("SELECT coalesce(max(paragraph_key),0)+1 FROM paragraph_counts").fetchone()[0]
    if length * (8 if include_local_conflicts else 4) > budget:
        return None, None
    counts = array("I", [0]) * length
    ranks = array("I", [0]) * length if include_local_conflicts else None
    query = "SELECT paragraph_key,chunks FROM paragraph_counts"
    if include_local_conflicts:
        query += " JOIN groups ON id=paragraph_key ORDER BY source_id"
    for rank, (key, chunks) in enumerate(db.execute(query)):
        if rank % 4096 == 0:
            check()
        counts[key] = chunks
        if ranks is not None:
            ranks[key] = rank
    return counts, ranks


def read_coverage_edges(db, counts):
    # Fetching advances the SQLite query. One timing per block keeps profiling
    # out of the per-edge loop and includes the initial statement execution.
    with measure("edge_read", "读取 SQLite 覆盖率边"):
        cursor = db.execute("""
            SELECT short_key,long_key,short_chunk,long_chunk,score
            FROM coverage_edges ORDER BY short_key,long_key,short_chunk,long_chunk
        """ if counts is not None else """
            SELECT e.short_key,e.long_key,e.short_chunk,e.long_chunk,e.score,a.chunks,b.chunks
            FROM coverage_edges e
            CROSS JOIN paragraph_counts a ON a.paragraph_key=e.short_key
            CROSS JOIN paragraph_counts b ON b.paragraph_key=e.long_key
            ORDER BY e.short_key,e.long_key,e.short_chunk,e.long_chunk
        """)
    try:
        while True:
            with measure("edge_read", "读取 SQLite 覆盖率边"):
                rows = cursor.fetchmany(4096)
            if not rows:
                return
            yield from rows
    finally:
        cursor.close()


@timed("edge_write", "写入 SQLite 覆盖率边")
def write_coverage_edges(db, edges):
    db.executemany("INSERT INTO coverage_edges VALUES (?,?,?,?,?)", edges)


def covered_pairs(db, min_coverage, check, *, include_local_conflicts=False):
    @lru_cache(maxsize=8192)
    def source_id(key):
        return db.execute("SELECT source_id FROM groups WHERE id=?", (key,)).fetchone()[0]

    @lru_cache(maxsize=8192)
    def embedding_id(ordinal):
        return db.execute("SELECT embedding_id FROM chunks WHERE ordinal=?", (ordinal,)).fetchone()[0]

    if include_local_conflicts:
        db.execute("""
            CREATE TEMP TABLE local_neighbors (
                anchor INTEGER,peer INTEGER,score REAL,matched INTEGER,
                PRIMARY KEY (anchor,peer)
            ) WITHOUT ROWID
        """)
    # Each anchor stays on one path. Keep a bounded subset in memory and
    # use the existing disk ranking for overflow, even on very large scans.
    heaps = {}
    memory_mb = MatrixSettings.load().memory_mb
    # Limit the dense metadata arrays to 1/64 of the scan budget.
    counts, ranks = coverage_metadata(db, include_local_conflicts, memory_mb * 1024**2 // 64, check)
    heap_limit = min(LOCAL_HEAP_ANCHORS, memory_mb * 16) if ranks is not None else 0
    pending = []
    # Scan the primary key in order and keep only the current paragraph pair in memory.
    pair_count = edge_count = spilled_pairs = simple_pairs = 0
    for (short_key, long_key), group in groupby(read_coverage_edges(db, counts), lambda row: row[:2]):
        if pair_count % 256 == 0:
            check()
        adjacency = None
        score, best_edge = -math.inf, None
        for size, edge in enumerate(group, 1):
            if counts is None:
                _, _, short_chunk, long_chunk, similarity, short_count, long_count = edge
            else:
                _, _, short_chunk, long_chunk, similarity = edge
            if size == 1:
                first_short, first_long = short_chunk, long_chunk
            elif size == 2:
                second_short, second_long = short_chunk, long_chunk
            elif size <= COVERAGE_EDGE_LIMIT:
                if size == 3:
                    adjacency = {first_short: [first_long]}
                    adjacency.setdefault(second_short, []).append(second_long)
                adjacency.setdefault(short_chunk, []).append(long_chunk)
            elif size == COVERAGE_EDGE_LIMIT + 1:
                adjacency = None
            if similarity > score:
                score, best_edge = similarity, (short_chunk, long_chunk)
            elif similarity == score:
                best_edge = None
            if size % 1024 == 0:
                check()
        if size > COVERAGE_EDGE_LIMIT:
            matched = disk_matching_size(db, (short_key, long_key), check)
            spilled_pairs += 1
        elif size == 1 or (size > 2 and len(adjacency) == 1):
            matched = 1
            simple_pairs += 1
        elif size == 2:
            matched = 1 if first_short == second_short or first_long == second_long else 2
            simple_pairs += 1
        else:
            matched = matching_size(adjacency, adjacency.__getitem__, check)
        pair_count += 1
        edge_count += size
        if counts is not None:
            short_count, long_count = counts[short_key], counts[long_key]
        qualifies = (matched >= math.floor(short_count * min_coverage + 0.5) if short_count <= 4
                     else matched / short_count >= min_coverage)
        if qualifies:
            yield coverage_match(db, source_id, embedding_id, short_key, long_key, score, matched,
                                 short_count, long_count, best_edge)
        elif include_local_conflicts:
            for anchor, peer in ((short_key, long_key), (long_key, short_key)):
                heap = heaps.get(anchor)
                if heap is None:
                    if len(heaps) >= heap_limit:
                        pending.append((anchor, peer, score, matched))
                        continue
                    heap = heaps[anchor] = []
                # Same order as SQL: score DESC, matched DESC, source_id ASC.
                item = (score, matched, -ranks[peer], peer)
                if len(heap) < LOCAL_CONFLICT_LIMIT:
                    heapq.heappush(heap, item)
                elif item > heap[0]:
                    heapq.heapreplace(heap, item)
            if len(pending) >= LOCAL_CONFLICT_BATCH:
                keep_local_neighbors(db, pending)
    count("coverage_pairs", pair_count)
    count("coverage_edges_streamed", edge_count)
    count("coverage_spilled_pairs", spilled_pairs)
    count("coverage_simple_pairs", simple_pairs)
    if include_local_conflicts:
        keep_local_neighbors(db, pending)
        count("coverage_heap_anchors", len(heaps))
        for anchor, heap in heaps.items():
            pending.extend((anchor, peer, score, matched) for score, matched, _, peer in heap)
            if len(pending) >= LOCAL_CONFLICT_BATCH:
                check()
                db.executemany("INSERT INTO local_neighbors VALUES (?,?,?,?)", pending)
                pending.clear()
        db.executemany("INSERT INTO local_neighbors VALUES (?,?,?,?)", pending)
        heaps.clear()
        neighbors = db.execute("""
            SELECT n.anchor,n.peer,n.score,n.matched,a.chunks,b.chunks
            FROM local_neighbors n
            JOIN paragraph_counts a ON a.paragraph_key=n.anchor
            JOIN paragraph_counts b ON b.paragraph_key=n.peer
            WHERE n.anchor<n.peer OR NOT EXISTS (
                SELECT 1 FROM local_neighbors r WHERE r.anchor=n.peer AND r.peer=n.anchor
            )
        """)
        for anchor, peer, score, matched, a_count, b_count in neighbors:
            check()
            if (a_count, anchor) > (b_count, peer):
                anchor, peer, a_count, b_count = peer, anchor, b_count, a_count
            yield coverage_match(db, source_id, embedding_id, anchor, peer, score, matched,
                                 a_count, b_count) | {"conflict_only": True}
        db.execute("DROP TABLE local_neighbors")


def compare(store, *, threshold, exclude_same_document, block_size, threads,
            consume, checkpoint, min_coverage=None, include_local_conflicts=False):
    """Visit each unordered chunk pair once, streaming at most 500 unique pairs.

    checkpoint(completed_comparisons, completed_chunks) is also the cancellation
    boundary. BLAS uses one bounded thread pool, never nested Python worker pools.
    """
    completed = 0
    near_one = 1.0 - 8 * np.finfo(np.float64).eps
    if min_coverage is not None:
        # Chunk edges for multi-chunk paragraph pairs can span many matrix blocks.
        store.db.execute("""
            CREATE TEMP TABLE coverage_edges (
                short_key INTEGER, long_key INTEGER,
                short_chunk INTEGER, long_chunk INTEGER, score REAL,
                PRIMARY KEY (short_key,long_key,short_chunk,long_chunk)
            ) WITHOUT ROWID
        """)
    with threadpool_limits(limits=threads, user_api="blas"):
        for a_start in range(0, store.count, block_size):
            a = store.read_block(a_start, block_size)
            for b_start in range(0, a_start + 1, block_size):
                checkpoint(completed, a_start)
                b = a if b_start == a_start else store.read_block(b_start, block_size)
                with measure("multiply", "矩阵乘法"):
                    scores = a.values @ b.values.T
                count("matrix_tiles")
                with measure("filter", "阈值过滤及段落对聚合"):
                    np.clip(scores, -1.0, 1.0, out=scores)
                    pending = {}
                    edges = []
                    for i, row in enumerate(scores):
                        # Normalize tiny endpoint rounding errors (e.g. an exact duplicate).
                        row[row >= near_one] = 1.0
                        valid = b.paragraph_keys != a.paragraph_keys[i]
                        if exclude_same_document:
                            valid &= b.document_keys != a.document_keys[i]
                        if a_start == b_start:
                            valid[i:] = False
                        completed += int(np.count_nonzero(valid))
                        valid &= row >= threshold
                        for j in np.flatnonzero(valid):
                            score = float(row[j])
                            if min_coverage is not None:
                                left_count, right_count = a.chunk_counts[i], b.chunk_counts[j]
                                if min(left_count, right_count) > 1:
                                    left_key, right_key = int(a.paragraph_keys[i]), int(b.paragraph_keys[j])
                                    left_chunk, right_chunk = a_start + i, b_start + int(j)
                                    if (left_count, left_key) > (right_count, right_key):
                                        left_key, right_key = right_key, left_key
                                        left_chunk, right_chunk = right_chunk, left_chunk
                                    edges.append((left_key, right_key, left_chunk, right_chunk, score))
                                    if len(edges) >= RESULT_BATCH:
                                        write_coverage_edges(store.db, edges)
                                        edges.clear()
                                    continue
                            left, right = a.paragraph_ids[i], b.paragraph_ids[j]
                            left_e, right_e = a.embedding_ids[i], b.embedding_ids[j]
                            if left > right:
                                left, right, left_e, right_e = right, left, right_e, left_e
                                if min_coverage is not None:
                                    left_count, right_count = right_count, left_count
                            match = dict(left_id=left, right_id=right, similarity=score,
                                         left_embedding_id=left_e, right_embedding_id=right_e)
                            if min_coverage is not None:
                                match.update(matched_chunks=1, left_chunks=left_count, right_chunks=right_count)
                            key = (left, right)
                            old = pending.get(key)
                            if old is None or match["similarity"] > old["similarity"] or (
                                match["similarity"] == old["similarity"]
                                and (left_e, right_e) < (old["left_embedding_id"], old["right_embedding_id"])
                            ):
                                pending[key] = match
                            if len(pending) >= RESULT_BATCH:
                                consume(list(pending.values()))
                                pending.clear()
                        if i % 64 == 0:
                            checkpoint(completed, a_start)
                    if edges:
                        write_coverage_edges(store.db, edges)
                    if pending:
                        consume(list(pending.values()))
                del row, scores, b, pending
                checkpoint(completed, min(a_start + block_size, store.count)
                           if b_start == a_start else a_start)
            del a
    if min_coverage is not None:
        with measure("coverage", "计算一对一匹配覆盖率"):
            batch = []
            for match in covered_pairs(store.db, min_coverage, lambda: checkpoint(completed, store.count),
                                       include_local_conflicts=include_local_conflicts):
                batch.append(match)
                if len(batch) >= RESULT_BATCH:
                    consume(batch)
                    batch = []
            if batch:
                consume(batch)
            store.db.execute("DROP TABLE coverage_edges")
    return completed
