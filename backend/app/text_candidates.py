"""Small inverted index for independent lexical and clause candidate retrieval."""

from hashlib import blake2b, sha256
import heapq
import re

from sqlalchemy import JSON, String, bindparam, case, column, func, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import ARRAY

from .profiling import timed
from .text_facts import MAX_TEXT, normalized, prepared_facts

KEY_LIMIT = 64
FACT_LIMIT = 48
POSTING_LIMIT = 48
POPULARITY_CACHE_SIZE = 65_536
CANDIDATE_LIMIT = 12
NON_TEXT = re.compile(r"[^\w]+", re.UNICODE)


def signature(prefix, text):
    return prefix + blake2b(text.encode(), digest_size=12).hexdigest()


@timed("search_features", "生成正文摘要与检索特征")
def search_keys(body, title="", *, fuzzy=True):
    if not body:
        return {}
    digest = "e" + sha256(body.encode()).hexdigest()
    if not fuzzy:
        return {digest: ""}
    # Select stable keys for overlapping text. Shared statement frames do not
    # depend on their numeric value or whether the statement allows the action.
    values = {}
    _, index = prepared_facts(body, (title or "")[:512])
    for (frame, dimension, scope), group in index.items():
        key = signature("f", "\0".join((frame, dimension, *sorted(scope))))
        # Canonicalize interval order. Equal endpoints with different operators
        # must still be retrievable (e.g. <10 and >=10).
        parts = sorted(fact.op + str(fact.value if isinstance(fact.value, bool) else fact.value.normalize())
                       for fact in group)
        values[key] = signature("v", "|".join(parts))
    frame_keys = heapq.nsmallest(FACT_LIMIT, values)
    chars = NON_TEXT.sub("", normalized(body[:MAX_TEXT]))
    grams = {chars[i:i + 3] for i in range(len(chars) - 2)}
    gram_keys = (signature("g", gram) for gram in grams)
    return {
        digest: "",
        **{key: values[key] for key in frame_keys},
        **dict.fromkeys(heapq.nsmallest(KEY_LIMIT, gram_keys), ""),
    }


def exact_lookup(table, key, paragraph_id, document_id, exclude_same_document):
    peer = table.alias().c
    query = select(peer.paragraph_id).where(peer.term == key)
    if exclude_same_document:
        # Indexed document ranges avoid scanning a large same-document group.
        return func.coalesce(*(
            query.where(comparison).order_by(peer.document_id, peer.paragraph_id).limit(1).scalar_subquery()
            for comparison in (peer.document_id < document_id, peer.document_id > document_id)
        ))
    return query.where(peer.paragraph_id < paragraph_id).order_by(peer.paragraph_id).limit(1).scalar_subquery()


def reject_common_grams(session, term, anchors, popularity):
    grams = {key for _, _, _, keys in anchors for key, variant in keys.items() if not variant}
    unknown = grams - popularity.keys()
    if unknown:
        # Test only for a 49th posting using the (term, paragraph_id) index.
        grams_to_check = func.unnest(bindparam("grams", type_=ARRAY(String))).column_valued("gram")
        over_limit = select(term.paragraph_id).where(term.term == grams_to_check).offset(POSTING_LIMIT).limit(1).exists()
        results = session.execute(select(grams_to_check, over_limit), {"grams": sorted(unknown)})
        popularity.update((key, is_common) for key, is_common in results)
    common = {key for key in grams if popularity[key]}
    for key in grams:
        popularity.move_to_end(key)
    while len(popularity) > POPULARITY_CACHE_SIZE:
        popularity.popitem(last=False)
    return common


@timed("lexical_lookup", "检索字面与条款候选")
def lexical_candidates(session, term, anchors, exclude_same_document, popularity):
    if not anchors:
        return {}
    table = term
    term = table.c
    common = reject_common_grams(session, term, anchors, popularity)
    inputs = []
    for paragraph_id, document_id, digest, keys in anchors:
        keys = {key: variant for key, variant in keys.items() if key not in common}
        inputs.append(dict(paragraph_id=paragraph_id, document_id=document_id, digest=digest,
                           keys=list(keys), variants=list(keys.values())))
    batch = func.json_to_recordset(bindparam("anchors", type_=JSON)).table_valued(
        column("paragraph_id", String), column("document_id", String), column("digest", String),
        column("keys", ARRAY(String)), column("variants", ARRAY(String)),
    ).render_derived(with_types=True)
    tokens = func.unnest(batch.c["keys"], batch.c.variants).table_valued("key", "variant").render_derived()
    hits = select(term.paragraph_id).where(
        term.term == tokens.c.key, term.paragraph_id != batch.c.paragraph_id,
    ).correlate(tokens, batch)
    if exclude_same_document:
        hits = hits.where(term.document_id != batch.c.document_id)
    gram_hits = hits.where(tokens.c.variant == "").limit(POSTING_LIMIT)
    # Apply document scope before limiting each opposing value range.
    fact_hits = [
        hits.where(tokens.c.variant != "", comparison).order_by(term.variant, term.paragraph_id)
        .limit(CANDIDATE_LIMIT)
        for comparison in (term.variant < tokens.c.variant, term.variant > tokens.c.variant)
    ]
    postings = union_all(gram_hits, *fact_hits).lateral()
    fact_hit = func.max(case((tokens.c.key.startswith("f"), 1), else_=0))
    matches = select(postings.c.paragraph_id).select_from(tokens.join(postings, true()))
    matches = matches.group_by(postings.c.paragraph_id).having(or_(fact_hit == 1, func.count() >= 2))
    matches = matches.order_by(fact_hit.desc(), func.count().desc(), postings.c.paragraph_id)
    exact = exact_lookup(table, batch.c.digest, batch.c.paragraph_id, batch.c.document_id, exclude_same_document)
    peers = matches.correlate(batch).limit(CANDIDATE_LIMIT).subquery()
    candidates = select(func.array_agg(peers.c.paragraph_id)).correlate(batch).scalar_subquery()
    query = select(batch.c.paragraph_id, exact, candidates)
    return {pid: (exact_peer, set(peers or ()))
            for pid, exact_peer, peers in session.execute(query, {"anchors": inputs})}
