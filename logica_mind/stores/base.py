"""Store interface + shared ranking helpers.

A Store is *where memory lives*. The interface is deliberately small so a backend
can be a local file, SQLite, Postgres/pgvector, a markdown vault, or a cloud API.

Helpers here let any in-process store do a decent hybrid (vector + lexical) rank
without duplicating math. Backends that have native vector search (Supabase) can
ignore them and push the work into the database.
"""
from __future__ import annotations

import math
import re
import unicodedata
from abc import ABC, abstractmethod
from typing import List, Optional, Sequence

from ..types import Memory, MemoryLayer, SearchResult
from .._vector import cosine

_TOKEN_RE = re.compile(r"[a-zà-ÿ0-9]{2,}", re.IGNORECASE)


def _tokset(text: str) -> set:
    return {t.lower() for t in _TOKEN_RE.findall(text)}


def _tokens(text: str) -> List[str]:
    """Tokens WITH repetition (BM25 needs term frequencies, not just presence)."""
    return [t.lower() for t in _TOKEN_RE.findall(text)]


# Words that say nothing about the subject, in the two languages the product speaks.
_EMPTY = frozenset("""de da do das dos em no na nos nas um uma uns umas os as ao aos para pra por pelo pela com sem que
e ou se me te lhe eu ele ela eles elas voce voces meu minha meus minhas seu sua seus suas isso isto esse essa este esta
qual quais quem quando onde como porque foi era ser sao esta estao tem ter mais muito ja nao sim sobre entre ate
the an of to in on at for from by with and or is are was were be been it its this that these those what which who when
where how why do does did my your our their his her as not about""".split())


def fold(text: str) -> str:
    """Lowercase without accents, so that "locação" and "locacao" are the same word."""
    return "".join(c for c in unicodedata.normalize("NFD", (text or "").lower()) if not unicodedata.combining(c))


def _root(word: str) -> str:
    """The beginning a word keeps through plural, gender and tense (brinquedo/brinquedos,
    locação/locações, viagem/viagens). Always a prefix of the word, so an index finds it."""
    if len(word) < 5 or word.isdigit():
        return word
    for ending in ("oes", "aes", "ao"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[: -len(ending)]
    for ending, cut in (("ais", 2), ("eis", 2), ("ens", 2), ("al", 1), ("el", 1), ("em", 1)):
        if word.endswith(ending):
            return word[:-cut]
    if word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    if len(word) > 5 and word[-1] == "r" and word[-2] in "aei":
        word = word[:-1]
    return word[:-1] if len(word) > 4 and word[-1] in "aeo" else word


def subject_words(text: str) -> List[str]:
    """The words of a text that carry its subject, by root, with repetition."""
    return [_root(t) for t in _TOKEN_RE.findall(fold(text)) if t not in _EMPTY]


def index_words(query: str, limit: int = 12) -> List[str]:
    """What to look for in a word index, in the order it was asked. A query made only of
    empty words still looks for them, as it always did."""
    return list(dict.fromkeys(subject_words(query)))[:limit] or sorted(_tokset(fold(query)))[:limit]


def word_match(query: str, docs: Sequence[str]) -> List[float]:
    """How much of what the query asks each text really says, in [0, 1].

    The share of the query's words found in the text, each one worth its rarity among the
    candidates. Unlike a normalized BM25, the best of a bad batch does not become 1: a text
    with one common word out of four stays low."""
    n, wanted = len(docs), set(subject_words(query))
    if not n or not wanted:
        return [0.0] * n
    have = [wanted & set(subject_words(d)) for d in docs]
    worth = {w: math.log(1 + (n + 0.5) / (sum(w in h for h in have) + 0.5)) for w in wanted}
    total = sum(worth.values())
    return [sum(worth[w] for w in h) / total for h in have]


# Small words that turn a sentence into its opposite. They carry no subject, but they matter here.
_OPPOSITES = frozenset("nao sem com nunca jamais nem not no without with never none".split())


def _claim(text: str):
    plain = fold(text)
    exact = {t for t in re.findall(r"\w+", plain) if t in _OPPOSITES or t.isdigit() or not t.isascii()}
    return set(subject_words(text)), exact, set(re.findall(r"(?<=\w )[A-Z]\b", text or ""))


def same_fact(a: str, b: str) -> bool:
    """Do two texts that look alike really say the same? A model puts "meeting on Tuesday at 9"
    and "meeting on Thursday at 14" almost together: dropping the second as a repeat loses it."""
    return _claim(a) == _claim(b)


def says_it_all(query: str, text: str) -> bool:
    """Every word that carries the subject of the query is in the text."""
    wanted, have = set(subject_words(query)), set(subject_words(text))
    return bool(wanted) and wanted <= have


# The importance that use alone can give to a memory.
USED_IMPORTANCE = 0.6

# How far a full match of words carries a memory towards the top.
WORD_WEIGHT = 0.6


def blend(meaning: float, words: float) -> float:
    """Meaning and words together. The words only raise, so an English model that does not
    understand the sentence no longer buries the memory that says exactly what was asked."""
    return meaning + (1.0 - meaning) * WORD_WEIGHT * words if words > 0 else meaning


def bm25_scores(query: str, docs: Sequence[str], k1: float = 1.5, b: float = 0.75) -> List[float]:
    """Okapi BM25 over a candidate batch, normalized to [0, 1] so it blends with
    cosine. Term frequency + IDF + length normalization beat plain Jaccard overlap
    on corpora with repeated/rare terms and varying lengths. IDF is computed over
    the candidate set (not the whole corpus) — an approximation that's correct for
    re-ranking a recall pool and needs no global stats."""
    n = len(docs)
    qtoks = _tokset(query)
    if not n or not qtoks:
        return [0.0] * n
    doc_toks = [_tokens(d) for d in docs]
    df: dict = {}
    for dt in doc_toks:
        for t in set(dt):
            df[t] = df.get(t, 0) + 1
    avgdl = (sum(len(dt) for dt in doc_toks) / n) or 1.0
    out: List[float] = []
    for dt in doc_toks:
        dl = len(dt) or 1
        tf: dict = {}
        for t in dt:
            tf[t] = tf.get(t, 0) + 1
        s = 0.0
        for t in qtoks:
            f = tf.get(t)
            if not f:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
        out.append(s)
    mx = max(out) or 1.0
    return [s / mx for s in out]


# entity names too short/common to use for entity-linking (avoid 'ai' ∈ 'rain')
_BOOST_STOP = {"the", "a", "an", "is", "of", "to", "in", "on", "it", "us",
               "and", "or", "ai", "do"}


def entity_tokset(name: str):
    """Tokens of a graph-entity name, or None if it shouldn't be used for
    entity-linking (empty / <3 chars / stopword). Single policy shared by the
    entity-boost (core) and the NodeDistanceReranker so they never diverge."""
    nl = (name or "").strip()
    if not nl or len(nl) < 3 or nl.lower() in _BOOST_STOP:
        return None
    ts = frozenset(_tokset(nl))
    return ts or None


def lexical_score(query: str, content: str) -> float:
    """Jaccard token overlap in [0, 1] — the no-embedding fallback."""
    q, c = _tokset(query), _tokset(content)
    if not q or not c:
        return 0.0
    inter = len(q & c)
    if not inter:
        return 0.0
    return inter / len(q | c)


def similarity(memory: Memory, query_embedding: Optional[Sequence[float]], query_text: str) -> float:
    """Best available similarity for one memory, always in [0, 1].

    Falls back to lexical overlap when there is no vector OR when the two
    vectors have different dimensions (e.g. the embedder was swapped on existing
    data). The lexical fallback keeps dedup and recall working during a migration
    instead of silently returning 0 for every legacy memory."""
    if (
        query_embedding
        and memory.embedding
        and len(query_embedding) == len(memory.embedding)
    ):
        return max(0.0, cosine(query_embedding, memory.embedding))
    return lexical_score(query_text, memory.content)


NOT = "$not"   # filter key: a filter (or list of filters) the memory must NOT match


def not_filters(value) -> List[dict]:
    """The filters under a ``$not`` key. An empty one is dropped: it would exclude everything."""
    filters = value if isinstance(value, (list, tuple)) else [value]
    return [f for f in filters if isinstance(f, dict) and f]


def matches_filter(memory: Memory, metadata_filter: Optional[dict]) -> bool:
    """True if the memory's metadata matches every key/value in the filter.

    A list value means "metadata[key] is one of these", and None means the key says
    nothing: absent or an explicit null. Used for scoping recall by session/run or any
    custom attribute. ``$not`` excludes what matches the
    filters under it. Stores that build their own query from the filter skip keys
    starting with "$" there and let this function apply them."""
    if not metadata_filter:
        return True
    md = memory.metadata or {}
    for k, v in metadata_filter.items():
        if k == NOT:
            if any(matches_filter(memory, f) for f in not_filters(v)):
                return False
            continue
        actual = md.get(k)
        if isinstance(v, (list, tuple, set)):
            if actual not in v:
                return False
        elif actual != v:
            return False
    return True


def apply_filter(memories: Sequence[Memory], metadata_filter: Optional[dict]) -> List[Memory]:
    if not metadata_filter:
        return list(memories)
    return [m for m in memories if matches_filter(m, metadata_filter)]


def rank(
    memories: Sequence[Memory],
    query_embedding: Optional[Sequence[float]],
    query_text: str,
    limit: int,
) -> List[SearchResult]:
    """Rank a candidate set by similarity. Final importance/recency weighting is
    applied later by the core; stores return raw similarity so the core can
    re-rank consistently across backends.

    Vector path: cosine. No-vector path: BM25 over the candidate batch (computed
    once for all candidates, since BM25 needs cross-document term statistics)."""
    mems = list(memories)
    # which candidates can use a vector vs need the lexical fallback
    use_vec = [
        bool(query_embedding) and bool(m.embedding) and len(query_embedding) == len(m.embedding)
        for m in mems
    ]
    lex = bm25_scores(query_text, [m.content for m in mems]) if not all(use_vec) else None
    # PERF: cosseno de TODOS os candidatos vetoriais numa única operação BLAS (numpy) em vez de um
    # loop Python O(N×D) chamando cosine() por memória. Com max_candidates=5000 × 384d o loop puro
    # pendurava o recall em dezenas de segundos (o /api/recall travava >45s → cegava o resto). numpy
    # já vem via sentence-transformers; sem ele, cai no caminho antigo (paridade). Semântica idêntica.
    vec = _batch_cosine(query_embedding, mems, use_vec)
    words = word_match(query_text, [m.content for m in mems]) if any(use_vec) else None
    scored = []
    for i, m in enumerate(mems):
        if use_vec[i]:
            s = blend(vec[i], words[i])
        else:
            s = lex[i] if lex is not None else 0.0
        if s <= 0.0:
            continue
        parts = {"similarity": round(s, 4)}
        if use_vec[i]:
            parts["meaning"] = round(vec[i], 4)
        scored.append(SearchResult(memory=m, score=s, components=parts))
    scored.sort(key=lambda r: r.score, reverse=True)
    return scored[:limit]


def _batch_cosine(query_embedding, mems, use_vec):
    """Cosseno de todos os candidatos com use_vec de uma vez (numpy) → {i: score em [0,1]}.
    Fallback puro-Python (idêntico ao loop antigo) se numpy não estiver disponível."""
    idxs = [i for i in range(len(mems)) if use_vec[i]]
    if not idxs:
        return {}
    try:
        import numpy as np
    except Exception:
        return {i: max(0.0, cosine(query_embedding, mems[i].embedding)) for i in idxs}
    M = np.asarray([mems[i].embedding for i in idxs], dtype=np.float32)   # (K, D)
    q = np.asarray(query_embedding, dtype=np.float32)                     # (D,)
    dots = M @ q
    denom = np.linalg.norm(M, axis=1) * np.linalg.norm(q)
    with np.errstate(divide="ignore", invalid="ignore"):
        cos = np.where(denom > 0.0, dots / denom, 0.0)
    cos = np.clip(cos, 0.0, None)   # espelha o max(0.0, ...) do cosine() original
    return {idxs[k]: float(cos[k]) for k in range(len(idxs))}


class Store(ABC):
    """Abstract storage backend."""

    name: str = "store"
    # A view of part of the rows sets this: an index that picks its best rows from the whole table
    # and only then drops the ones outside the view would answer with almost nothing.
    _exact: bool = False

    @abstractmethod
    def add(self, memories: List[Memory]) -> None:
        """Insert or upsert (by id) a batch of memories."""

    @abstractmethod
    def search(
        self,
        namespace: str,
        query_embedding: Optional[List[float]],
        query_text: str,
        layers: Optional[List[MemoryLayer]] = None,
        limit: int = 20,
        metadata_filter: Optional[dict] = None,
    ) -> List[SearchResult]:
        """Return up to `limit` candidates ranked by raw similarity, optionally
        restricted to memories whose metadata matches `metadata_filter`."""

    @abstractmethod
    def get(self, namespace: str, memory_id: str) -> Optional[Memory]:
        ...

    def literal_matches(self, namespace, query, limit=20, metadata_filter=None):
        """Bounded literal UI lookup, independent of semantic candidate windows.

        SQL stores override this to filter before LIMIT without loading vectors.
        The fallback is for small/non-SQL stores. Bookkeeping aliases are not UI
        memories. Literal %, _ and ! have no wildcard meaning.
        """
        query = str(query or "").strip().lower()
        if not query:
            return []
        rows = [m for m in self.all(namespace, with_embeddings=False)
                if query in m.content.lower() and "alias" not in (m.tags or [])
                and matches_filter(m, metadata_filter)]
        rows.sort(key=lambda m: (m.created_at or "", m.id), reverse=True)
        return rows[:max(1, min(50, int(limit)))]

    @abstractmethod
    def delete(self, namespace: str, memory_id: str) -> bool:
        ...

    @abstractmethod
    def all(self, namespace: str, layers: Optional[List[MemoryLayer]] = None,
            with_embeddings: bool = True) -> List[Memory]:
        ...

    @abstractmethod
    def namespaces(self) -> List[str]:
        """All namespaces present in this store (e.g. one per agent/clone)."""

    def demo_count(self, namespace=None) -> int:
        names = [namespace] if namespace is not None else [ns for ns in self.namespaces() if not ns.startswith("private-cli-")]
        return sum(1 for ns in names for m in self.all(ns, with_embeddings=False)
                   if (m.metadata or {}).get("demo") or "demo" in (m.tags or []))

    def peer_pairs(self, namespace: Optional[str] = None) -> List[dict]:
        if namespace is None:
            return [p for ns in self.namespaces() if not ns.startswith("private-cli-") for p in self.peer_pairs(ns)]
        pairs = {}
        for m in self.all(namespace, [MemoryLayer.USER], with_embeddings=False):
            md = m.metadata or {}
            a, b = md.get("observer"), md.get("observed")
            if a and b:
                key = (a, b)
                pairs.setdefault(key, {"namespace": namespace, "observer": a, "observed": b, "count": 0})
                pairs[key]["count"] += 1
        return list(pairs.values())

    def peer_memories(self, namespace: str, observer: str, observed: str) -> List[Memory]:
        return [m for m in self.all(namespace, [MemoryLayer.USER], with_embeddings=False)
                if (m.metadata or {}).get("observer") == observer and (m.metadata or {}).get("observed") == observed]

    def count(self, namespace: str, layers: Optional[List[MemoryLayer]] = None) -> int:
        return len(self.all(namespace, layers))

    def session_stats(self, namespace: Optional[str] = None,
                      limit: Optional[int] = None, offset: int = 0) -> List[dict]:
        """Per-session rollup for the sessions list: one dict per distinct
        metadata.session — {id, namespace, count, first, last, source, first_content,
        record}, newest-active first. `namespace=None` spans all namespaces.

        Default implementation materializes all() (fine for small/in-process stores);
        SQL-backed stores OVERRIDE this with an indexed GROUP BY so the sessions
        endpoint never has to load the whole store into Python just to group it."""
        namespaces = [namespace] if namespace is not None else self.namespaces()
        sess: dict = {}
        for ns in namespaces:
            for m in self.all(ns, with_embeddings=False):
                md = m.metadata or {}
                sid = md.get("session")
                if not sid:
                    continue
                e = sess.setdefault((ns, sid), {"id": sid, "namespace": ns, "count": 0,
                                                "first": None, "last": None, "source": None,
                                                "first_content": None, "record": None,
                                                "_src": {}, "_rec_at": None})
                e["count"] += 1
                src = md.get("source")
                if src:
                    e["_src"][src] = e["_src"].get(src, 0) + 1
                if md.get("record") and (e["_rec_at"] is None or (m.created_at or "") >= e["_rec_at"]):
                    e["_rec_at"] = m.created_at or ""
                    e["record"] = {"title": md.get("title"), "status": md.get("status"),
                                   "participants": md.get("participants") or [],
                                   "metrics": md.get("metrics") or {}, "links": md.get("links") or {}}
                c = m.created_at or ""
                if c and (e["first"] is None or c < e["first"]):
                    e["first"] = c
                    if not e["first_content"] and m.content:
                        e["first_content"] = m.content.strip()[:60]
                if c and (e["last"] is None or c > e["last"]):
                    e["last"] = c
        out = []
        for e in sess.values():
            e["source"] = max(e["_src"], key=e["_src"].get) if e["_src"] else None
            e.pop("_src", None)
            e.pop("_rec_at", None)
            out.append(e)
        out.sort(key=lambda x: x["last"] or "", reverse=True)
        if limit is not None:
            out = out[int(offset):int(offset) + int(limit)]
        return out

    def timerange(self, namespace: str, layers: Optional[List[MemoryLayer]] = None):
        """(min_created_at, max_created_at) for a namespace, or (None, None) if
        empty. Default scans all() — fine for in-process stores; backends with a
        candidate cap or a network cost (Supabase) override with a cheap MIN/MAX so
        the value is TRUE (not bounded by a fetch window) and no rows are pulled."""
        cs = [m.created_at for m in self.all(namespace, layers) if m.created_at]
        return (min(cs), max(cs)) if cs else (None, None)

    def delete_layers(self, namespace: str, layers: Optional[List[MemoryLayer]] = None) -> int:
        """Bulk-delete every memory in `namespace` (optionally restricted to
        `layers`) in one pass. Default loops over delete(); backends with a set
        DELETE override this. Returns the number removed."""
        ids = [m.id for m in self.all(namespace, layers)]
        return sum(int(self.delete(namespace, i)) for i in ids)

    def touch(self, namespace: str, ids: List[str]) -> None:
        """Best-effort: bump access_count of EXISTING memories only — never
        insert. Default is a no-op; stores that can do a cheap in-place update
        override this. Recall uses it instead of add() so a read never writes a
        memory into a backend that didn't already hold it."""
        pass

    def bump_importance(self, namespace: str, pairs) -> None:
        """UPDATE-only da importância (pairs = [(id, importance), ...]). Default SEGURO: get→set→add,
        onde get() traz o embedding, então add() o preserva (nada de data-loss). Stores com UPDATE
        barato (SQLite) sobrescrevem. Usado pelo dream em vez de add() ao reforçar sem carregar vetor."""
        for mid, imp in (pairs or []):
            m = self.get(namespace, mid)
            if m is not None:
                m.importance = imp
                self.add([m])

    def close(self) -> None:  # optional resource cleanup
        pass
