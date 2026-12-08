"""Small inverted index for independent lexical and clause candidate retrieval."""

from hashlib import blake2b, sha256
import heapq
import re

from sqlalchemy import String, bindparam, case, func, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import ARRAY

from .profiling import timed
from .text_facts import MAX_TEXT, normalized, prepared_facts

KEY_LIMIT = 64
FACT_LIMIT = 48
POSTING_LIMIT = 48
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
    entries, _ = prepared_facts(body, title or "")
    for fact in entries:
        key = signature("f", "\0".join((fact.frame, fact.dimension, *sorted(fact.scope))))
        variant = signature("v", str(fact.value if isinstance(fact.value, bool) else fact.value.normalize()))
        existing = values.setdefault(key, variant)
        if existing != variant:
            values[key] = ""
    frame_keys = heapq.nsmallest(FACT_LIMIT, (key for key, variant in values.items() if variant))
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


@timed("lexical_lookup", "检索字面与条款候选")
def lexical_candidates(session, term, keys, paragraph_id, document_id, exclude_same_document):
    if not keys:
        return []
    term = term.c
    # Batch bounded index probes in one round trip and ignore common character grams.
    tokens = func.unnest(
        bindparam("keys", type_=ARRAY(String)), bindparam("variants", type_=ARRAY(String)),
    ).table_valued("key", "variant").render_derived()
    hits = select(term.paragraph_id, term.document_id).where(term.term == tokens.c.key).correlate(tokens)
    # For facts, skip the current value via explicit index ranges, including for
    # large repeated groups. Opposing values outrank matching character grams.
    gram_hits = hits.where(tokens.c.variant == "").order_by(term.paragraph_id).limit(POSTING_LIMIT + 1)
    fact_hits = [
        hits.where(tokens.c.variant != "", comparison).order_by(term.variant, term.paragraph_id)
        .limit(CANDIDATE_LIMIT)
        for comparison in (term.variant < tokens.c.variant, term.variant > tokens.c.variant)
    ]
    postings = union_all(gram_hits, *fact_hits).lateral()
    counted = select(
        tokens.c.key.label("term"), postings.c.paragraph_id, postings.c.document_id,
        func.count().over(partition_by=tokens.c.key).label("frequency"),
    ).select_from(tokens.join(postings, true())).subquery()
    fact_hit = func.max(case((counted.c.term.startswith("f"), 1), else_=0))
    matches = select(counted.c.paragraph_id).where(
        or_(counted.c.frequency <= POSTING_LIMIT, counted.c.term.startswith("f")),
        counted.c.paragraph_id != paragraph_id,
    )
    if exclude_same_document:
        matches = matches.where(counted.c.document_id != document_id)
    return session.scalars(matches.group_by(counted.c.paragraph_id)
                           .having(or_(fact_hit == 1, func.count() >= 2))
                           .order_by(fact_hit.desc(), func.count().desc(), counted.c.paragraph_id)
                           .limit(CANDIDATE_LIMIT), {"keys": list(keys), "variants": list(keys.values())}).all()
