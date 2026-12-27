"""MultiStore — write to several backends, merge on read.

This is the "multi-armazém" switch: turn on SQLite + Obsidian + Supabase at once.
Writes fan out to every store. Reads query each store, merge by id, and keep the
best score. The first store is treated as primary for get()/delete() fast paths,
but delete() is attempted on all so nothing is orphaned.
"""
from __future__ import annotations

import sys

from typing import Dict, List, Optional

from ..types import Memory, SearchResult
from .base import Store


class MultiStore(Store):
    name = "multi"

    def __init__(self, stores: List[Store], *, require_primary: bool = False):
        if not stores:
            raise ValueError("MultiStore needs at least one store.")
        self.stores = stores
        self.require_primary = require_primary

    def add(self, memories: List[Memory]) -> None:
        if not memories:
            return
        successes = 0
        primary_error = None
        for index, s in enumerate(self.stores):
            try:
                s.add(memories)
                successes += 1
            except Exception as e:  # one backend down shouldn't lose the write
                if index == 0:
                    primary_error = e
                print(f"[logica-mind] MultiStore.add: {s.name} failed: {e}", file=sys.stderr)
        # Mirrors are still attempted, but cannot acknowledge a canonical write
        # while the explicitly required primary is unavailable.
        if self.require_primary and primary_error is not None:
            raise RuntimeError("Canonical memory store did not confirm the write") from primary_error
        if successes == 0:
            raise RuntimeError("No memory store confirmed the write") from primary_error

    def search(self, namespace, query_embedding, query_text, layers=None, limit=20, metadata_filter=None) -> List[SearchResult]:
        merged: Dict[str, SearchResult] = {}
        emb_by_id: Dict[str, list] = {}
        for s in self.stores:
            try:
                for r in s.search(namespace, query_embedding, query_text, layers, limit, metadata_filter):
                    mid = r.memory.id
                    if r.memory.embedding and mid not in emb_by_id:
                        emb_by_id[mid] = r.memory.embedding
                    prev = merged.get(mid)
                    if prev is None or r.score > prev.score:
                        merged[mid] = r
            except Exception as e:
                print(f"[logica-mind] MultiStore.search: {s.name} failed: {e}", file=sys.stderr)
        results = sorted(merged.values(), key=lambda r: r.score, reverse=True)[:limit]

        # A winner can come from a vector-less store (e.g. Obsidian's lexical hit
        # outscoring the vector store). Back-fill its embedding so downstream
        # rerankers (MMR) don't silently drop it for lacking a vector.
        for r in results:
            if r.memory.embedding:
                continue
            emb = emb_by_id.get(r.memory.id)
            if emb is None:
                for s in self.stores:
                    try:
                        m = s.get(namespace, r.memory.id)
                    except Exception:
                        m = None
                    if m and m.embedding:
                        emb = m.embedding
                        break
            if emb:
                r.memory.embedding = emb
        return results

    def literal_matches(self, namespace, query, limit=20, metadata_filter=None):
        # Use bounded native queries, not all() on every SQL-backed replica.
        rows = {}
        successes = 0
        for index, store in enumerate(self.stores):
            # Match all(): write-only secondaries must not scan their corpus.
            # A standalone/primary store still honours the literal-read contract.
            if index > 0 and getattr(store, "mirror_only", False):
                continue
            try:
                found = store.literal_matches(namespace, query, limit, metadata_filter)
                successes += 1
                for memory in found:
                    rows.setdefault((memory.namespace, memory.id), memory)
            except Exception as error:
                if index == 0 and self.require_primary:
                    raise RuntimeError("Canonical memory store unavailable") from error
                # A replica failure must not hide a successful canonical lookup.
                # Driver messages may contain DSNs: do not log their payload.
        if not successes:
            raise RuntimeError("No memory store completed literal lookup")
        return sorted(rows.values(), key=lambda m: (m.created_at or "", m.id),
                      reverse=True)[:max(1, min(50, int(limit)))]

    def get(self, namespace: str, memory_id: str) -> Optional[Memory]:
        for s in self.stores:
            m = s.get(namespace, memory_id)
            if m:
                return m
        return None

    def delete(self, namespace: str, memory_id: str) -> bool:
        deleted = False
        for s in self.stores:
            try:
                deleted = s.delete(namespace, memory_id) or deleted
            except Exception as e:
                print(f"[logica-mind] MultiStore.delete: {s.name} failed: {e}", file=sys.stderr)
        return deleted

    def all(self, namespace, layers=None, with_embeddings=True) -> List[Memory]:
        seen: Dict[str, Memory] = {}
        for index, s in enumerate(self.stores):
            # Obsidian can be configured as a human-readable write mirror. The
            # primary already contains the same logical rows, so enumerating a
            # mirror with tens of thousands of Markdown files is pure duplicate
            # work. A standalone ObsidianStore still implements all() normally.
            if index > 0 and getattr(s, "mirror_only", False):
                continue
            try:
                rows = s.all(namespace, layers, with_embeddings=with_embeddings)
            except TypeError:
                rows = s.all(namespace, layers)   # store predates the kwarg
            for m in rows:
                seen.setdefault(m.id, m)
        return list(seen.values())

    def demo_count(self, namespace=None):
        if all(getattr(s, "mirror_only", False) for s in self.stores[1:]):
            return self.stores[0].demo_count(namespace)
        return super().demo_count(namespace)

    def peer_pairs(self, namespace=None):
        if all(getattr(s, "mirror_only", False) for s in self.stores[1:]):
            return self.stores[0].peer_pairs(namespace)
        return super().peer_pairs(namespace)

    def peer_memories(self, namespace, observer, observed):
        if all(getattr(s, "mirror_only", False) for s in self.stores[1:]):
            return self.stores[0].peer_memories(namespace, observer, observed)
        return super().peer_memories(namespace, observer, observed)

    def namespaces(self) -> List[str]:
        out = set()
        for s in self.stores:
            try:
                out.update(s.namespaces())
            except Exception:
                pass
        return sorted(out)

    def session_stats(self, namespace=None, limit=None, offset=0):
        # Delegate to the first backend that computes this IN the store (SQLite's
        # indexed GROUP BY) rather than merging every backend's full row set in Python.
        for s in self.stores:
            if type(s).session_stats is not Store.session_stats:
                try:
                    return s.session_stats(namespace, limit, offset)
                except Exception as e:
                    print(f"[logica-mind] MultiStore.session_stats: {s.name} failed: {e}", file=sys.stderr)
        # no SQL-capable backend → the primary store's base rollup (single store, no merge)
        return self.stores[0].session_stats(namespace, limit, offset)

    def timerange(self, namespace, layers=None):
        # fold each child's cheap MIN/MAX instead of materializing rows via all()
        lo = hi = None
        for s in self.stores:
            try:
                a, b = s.timerange(namespace, layers)
            except Exception:
                continue
            if a and (lo is None or a < lo):
                lo = a
            if b and (hi is None or b > hi):
                hi = b
        return (lo, hi)

    def delete_layers(self, namespace, layers=None) -> int:
        # delete from every backend; report the max removed by any one of them
        # (they hold the same logical set, so summing would double-count)
        counts = []
        for s in self.stores:
            try:
                counts.append(s.delete_layers(namespace, layers))
            except Exception as e:
                print(f"[logica-mind] MultiStore.delete_layers: {s.name} failed: {e}", file=sys.stderr)
        return max(counts) if counts else 0

    def touch(self, namespace: str, ids: List[str]) -> None:
        # SÓ o PRIMARY (stores[0] = SQLite): as stats de acesso (access_count/last_recalled_at) que o
        # ranking/forget usam vivem no store primário. Os secundários (ex.: Obsidian) são MIRROR humano-
        # legível e o touch deles fazia get()-scan do vault por id → ~4.5s POR RECALL (era o gargalo real
        # do recall, > que a busca inteira). Atualizar a frontmatter do mirror não vale esse custo no
        # caminho quente. update-only, nunca insere onde não existia.
        try:
            self.stores[0].touch(namespace, ids)
        except Exception:
            pass

    def bump_importance(self, namespace: str, pairs) -> None:
        # SÓ o PRIMARY (stores[0] = SQLite), como o touch(): importância vive no store primário; escrever
        # no mirror Obsidian custaria um get-scan do vault por id. UPDATE-only, nunca insere.
        try:
            self.stores[0].bump_importance(namespace, pairs)
        except Exception:
            pass

    # Fast read aggregations — delegate to the PRIMARY store that supports them
    # (the children hold the same logical set; summing would double-count). The
    # primary is SQLite, which answers these with one SQL query instead of
    # materializing rows in every backend.
    def bucket_counts(self):
        for s in self.stores:
            if hasattr(s, "bucket_counts"):
                return s.bucket_counts()
        out = {}
        for ns in self.namespaces():
            out[ns] = {m.layer.value: 0 for m in []}
        return out

    def day_counts(self, namespace=None, exclude_layers=None):
        for s in self.stores:
            if hasattr(s, "day_counts"):
                return s.day_counts(namespace, exclude_layers)
        return {}

    def day(self, namespace=None, date=None, layers=None, with_embeddings=False):
        for s in self.stores:
            if hasattr(s, "day"):
                return s.day(namespace, date, layers, with_embeddings)
        return [m for m in self.all(namespace, layers, with_embeddings)
                if (m.created_at or "").startswith(date or "")]

    def dimension_counts(self, namespace=None):
        for s in self.stores:
            if hasattr(s, "dimension_counts"):
                return s.dimension_counts(namespace)
        return {}, 0

    def filter_memories(self, namespace=None, layers=None, dimension=None, category=None,
                        session=None, limit=200, offset=0, with_embeddings=False,
                        metadata_filter=None):
        for s in self.stores:
            if hasattr(s, "filter_memories"):
                return s.filter_memories(namespace, layers, dimension, category,
                                         session, limit, offset, with_embeddings,
                                         metadata_filter)
        return []

    def library(self, **options):
        # Counts and page must come from the SAME canonical primary, never mirrors.
        primary = self.stores[0]
        if not callable(getattr(primary, 'library', None)):
            raise RuntimeError('canonical store does not support the memory library')
        return primary.library(**options)

    def mentions(self, namespace, name, limit=0, with_embeddings=False):
        for s in self.stores:
            if hasattr(s, "mentions"):
                return s.mentions(namespace, name, limit=limit, with_embeddings=with_embeddings)
        return self.all(namespace, with_embeddings=with_embeddings)   # correct (slow) fallback

    def shared_facet_rows(self):
        native = getattr(self.stores[0], "shared_facet_rows", None)
        return native() if callable(native) else None

    def shared_facets(self, key):
        native = getattr(self.stores[0], "shared_facets", None)
        return native(key) if callable(native) else None

    def tagged(self, namespace=None, key="channel"):
        for s in self.stores:
            if hasattr(s, "tagged"):
                return s.tagged(namespace, key)
        return []

    def change_token(self, namespace=None):
        for s in self.stores:
            if hasattr(s, "change_token"):
                return s.change_token(namespace)
        return None

    def missing_embeddings(self, limit=20000):
        native = getattr(self.stores[0], "missing_embeddings", None)
        return native(limit) if callable(native) else []

    def set_embeddings(self, namespace, pairs):
        n = 0
        pairs = list(pairs)
        for s in self.stores:
            if hasattr(s, "set_embeddings"):
                n = max(n, s.set_embeddings(namespace, pairs))
        return n

    def dimensioned(self, namespace=None):
        for s in self.stores:
            if hasattr(s, "dimensioned"):
                return s.dimensioned(namespace)
        return []

    def page(self, namespace, layers=None, limit=100, offset=0):
        for s in self.stores:
            if hasattr(s, "page"):
                return s.page(namespace, layers, limit, offset)
        return self.all(namespace, layers)[offset:offset + limit]

    def close(self) -> None:
        for s in self.stores:
            s.close()
