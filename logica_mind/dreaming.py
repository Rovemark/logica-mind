"""Dreaming — sleep-time memory consolidation.

Run this periodically (cron, idle loop, or `mind.dream()`), the way a brain
consolidates during sleep. One cycle:

  1. CONSOLIDATE  distill recent episodic turns into durable semantic facts (LLM)
  2. REINFORCE    raise importance of memories that keep getting recalled
  3. DECAY/FORGET drop weak, stale, never-recalled episodic traces
  4. SYNTHESIZE   reconcile observations into the dialectic user model

Everything is graceful: with no LLM, step 1 is skipped and the rest still run.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass, asdict, field
from typing import List, Optional, TYPE_CHECKING

from .types import Memory, MemoryLayer, now_iso
from .stores.base import USED_IMPORTANCE
from ._vector import recency_score
from .core import _age_seconds

if TYPE_CHECKING:
    from .core import LogicaMind

# content-type → forgetting half-life in days. None = permanent (never decays).
# A decision is load-bearing and should survive; a handoff is transient. Type is
# read from metadata["type"] or any matching tag; unknown types use the global HL.
_HALF_LIVES = {
    "decision": None, "milestone": None, "identity": None, "preference": None,
    "project": 120.0, "feature": 120.0, "bugfix": 90.0, "discovery": 90.0,
    "note": 60.0, "problem": 45.0, "handoff": 30.0, "status": 14.0, "transient": 7.0,
}

_DREAM_JOURNAL_LOCK = threading.Lock()


def _half_life_for(mem, default_days):
    """Resolve a memory's forgetting half-life from its type. Returns None to mean
    'permanent' (skip pruning), a float of days, or the global default if unknown."""
    md = mem.metadata or {}
    t = (md.get("type") or md.get("content_type") or "").lower().strip()
    if t in _HALF_LIVES:
        return _HALF_LIVES[t]
    for tag in (mem.tags or []):
        if str(tag).lower() in _HALF_LIVES:
            return _HALF_LIVES[str(tag).lower()]
    return default_days


@dataclass
class DreamReport:
    episodic_processed: int = 0
    distilled: int = 0
    graph_edges: int = 0
    reinforced: int = 0
    forgotten: int = 0
    derived: int = 0
    inferred: int = 0
    evolved: int = 0
    user_synthesized: bool = False
    timestamp: str = field(default_factory=now_iso)
    namespace: str = ""
    consolidation_state: str = 'idle'
    eligible_pending: int = 0
    skipped_technical: int = 0
    failed_batches: int = 0
    routing: list = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


def _journal_path(store) -> Optional[str]:
    """Sidecar JSON file next to the SQLite DB, or None for in-memory stores.

    A MultiStore has no .path of its own — dig into its children and use the
    first one that has a real on-disk path (the SQLite primary), so dreaming
    persists even when SQLite is wrapped behind Obsidian/Supabase fan-out.
    """
    p = getattr(store, "path", None)
    if (not p or p in (":memory:", "")) and getattr(store, "stores", None):
        for child in store.stores:
            cp = getattr(child, "path", None)
            if cp and cp not in (":memory:", ""):
                p = cp
                break
    if not p or p in (":memory:", ""):
        return None
    base = os.path.splitext(p)[0]
    return base + "_dream_journal.json"


def save_dream(report: DreamReport, store) -> None:
    """Append a DreamReport to the sidecar dream journal file."""
    path = _journal_path(store)
    if not path:
        return
    try:
        with _DREAM_JOURNAL_LOCK:
            existing = []
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        existing = json.load(f)
                    if not isinstance(existing, list):
                        existing = []
                except Exception as read_err:
                    # 🔴 DIÁRIO CORROMPIDO NÃO PODE PARALISAR O SONHO PRA SEMPRE.
                    # Como estava, um json.load quebrado estourava a função inteira: o ciclo falhava,
                    # tentava de novo no próximo, e o erro se repetia INDEFINIDAMENTE — queimando CPU
                    # (medido: 65-93% no processo) e derrubando a latência do recall junto (6,8 s).
                    # Medido em produção: 3 bytes de lixo colados no fim inutilizaram 200 ciclos.
                    # Agora: guarda o arquivo ruim pra perícia e recomeça, em vez de travar.
                    try:
                        os.replace(path, path + ".corrupt")
                    except Exception:
                        pass
                    print(f"[logica-mind] dream journal corrompido ({read_err}) — "
                          f"movido para {os.path.basename(path)}.corrupt e recomeçado",
                          file=sys.stderr)
                    existing = []
            existing.append(report.to_dict())
            # keep only the last 200 dream cycles
            existing = existing[-200:]
            # ESCRITA ATÔMICA (tmp + replace): a corrupção veio de um `open(w)` interrompido/concorrente,
            # que deixa o arquivo pela metade. Com tmp+replace, ou o conteúdo novo aparece inteiro, ou
            # o antigo continua intacto — nunca um meio-termo inválido.
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(existing, f, ensure_ascii=False)
            os.replace(tmp, path)
    except Exception as e:
        print(f"[logica-mind] could not save dream journal ({e})", file=sys.stderr)


def load_dreams(store, namespace: Optional[str] = None, limit: int = 50) -> List[dict]:
    """Load recent dream reports from the sidecar file."""
    path = _journal_path(store)
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            all_reports = json.load(f)
        if namespace:
            all_reports = [r for r in all_reports if r.get("namespace") == namespace or not r.get("namespace")]
        return list(reversed(all_reports[-limit:]))
    except Exception:
        return []


def dream_summary(store, namespace: Optional[str] = None) -> dict:
    """Aggregate totals across ALL retained dream cycles (namespace-filtered), so
    the UI summary shows real numbers, not just the fetched page."""
    out = {"cycles": 0, "distilled": 0, "reinforced": 0, "forgotten": 0,
           "derived": 0, "inferred": 0, "graph_edges": 0, "ops": 0}
    path = _journal_path(store)
    if not path or not os.path.exists(path):
        return out
    try:
        with open(path, "r", encoding="utf-8") as f:
            reports = json.load(f)
        if namespace:
            reports = [r for r in reports if r.get("namespace") == namespace or not r.get("namespace")]
        out["cycles"] = len(reports)
        for r in reports:
            for k in ("distilled", "reinforced", "forgotten", "derived", "inferred", "graph_edges"):
                out[k] += int(r.get(k) or 0)
        out["ops"] = sum(out[k] for k in ("distilled", "reinforced", "forgotten", "derived", "inferred", "graph_edges"))
    except Exception:
        pass
    return out


class Dreamer:
    def __init__(
        self,
        mind: "LogicaMind",
        episodic_batch: int = 40,
        reinforce: bool = True,
        prune: bool = True,
        prune_floor: float = 0.15,
        synthesize_user: bool = True,
        derive_user: bool = True,
        infer_links: bool = False,
        evolve: bool = False,
        extract_graph: bool = False,
        prune_layers: Optional[List[MemoryLayer]] = None,
    ):
        self.mind = mind
        self.episodic_batch = episodic_batch
        self.do_reinforce = reinforce
        self.do_prune = prune
        self.prune_floor = prune_floor
        self.do_user = synthesize_user
        self.do_derive = derive_user
        self.do_infer = infer_links
        self.do_evolve = evolve
        self.extract_graph = extract_graph
        # which layers decay/forget (configurable per-layer policy); episodic by
        # default. GRAPH and USER are NEVER raw-pruned here: hard-deleting graph
        # edges would destroy the temporal history (point-in-time / contradictions
        # rely on *closing* edges, not deleting them) and deleting USER rows would
        # wipe the dialectic model. Their lifecycle is the graph's valid_to /
        # DialecticUserModel.synthesize() / explicit forget_about().
        requested = prune_layers if prune_layers is not None else [MemoryLayer.EPISODIC]
        self.prune_layers = [l for l in requested
                             if l not in (MemoryLayer.GRAPH, MemoryLayer.USER)]
        if len(self.prune_layers) != len(requested):
            print("[logica-mind] dreaming: GRAPH/USER cannot be hard-pruned "
                  "(temporal/user invariants); ignoring those layers", file=sys.stderr)

    def run(self) -> DreamReport:
        report = DreamReport(namespace=self.mind.namespace)
        self._consolidate(report)
        if self.do_reinforce:
            self._reinforce(report)
        if self.do_prune:
            self._prune(report)
        # derive observations from recent turns BEFORE synthesizing, so the profile
        # reflects them (the deriver feeds the dialectic model)
        if self.do_derive:
            report.derived = self.mind.derive()
        if self.do_infer:
            report.inferred = self.mind.infer_links()
        if self.do_evolve:
            self._evolve(report)
        if self.do_user:
            report.user_synthesized = bool(self.mind.user.synthesize())
        report.routing = list(getattr(self.mind.llm, 'routing_receipts', []))[-20:]
        save_dream(report, self.mind.store)
        return report

    # ---- 1. consolidate ----------------------------------------------------
    def _consolidate(self, report: DreamReport) -> None:
        m = self.mind
        llm_ready = getattr(m.extractor, "name", "") == "llm" and getattr(m.llm, "available", False)
        # Without an LLM there is nothing to distill. Do NOT touch the batch:
        # marking it consolidated here would permanently exclude these raw turns
        # from a future LLM-enabled dream, making offline capture write-only.
        if not llm_ready:
            report.consolidation_state = 'disabled'
            return
        from .library import consolidation_evidence, is_atomic_prose
        from .extract.llm import LLMExtractor
        from .extract.base import ExtractOp
        # Group before extraction AND dedup: another company/project must never
        # influence what is learned or receive the resulting memory.
        groups = {}
        episodic = []
        for event in m.store.all(m.namespace, [MemoryLayer.EPISODIC]):
            if (event.metadata or {}).get("consolidated"):
                continue
            evidence = consolidation_evidence(event)
            if evidence:
                episodic.append((event, evidence))
            else:
                report.skipped_technical += 1
        report.eligible_pending = len(episodic)
        episodic.sort(key=lambda item: item[0].created_at or "", reverse=True)
        for event, evidence in episodic[:self.episodic_batch]:
            md = event.metadata or {}
            key = (md.get('ownerId'), md.get('project'), md.get('actorId') if md.get('memoryScope') == 'personal' else None)
            groups.setdefault(key, []).append((event, evidence))
        for (owner, project, actor), records in groups.items():
            scope = {'ownerId': owner, 'project': project}
            if actor:
                scope['actorId'] = actor
                scope['memoryScope'] = 'personal'
            joined = "\n\n".join(text for _, text in records)
            existing = [r.memory for r in m.store.search(m.namespace, m._embed(joined), joined,
                        [MemoryLayer.SEMANTIC], 12, scope or None)]
            # A failed/invalid model reply cannot fall back to the full transcript
            # as a semantic fact, nor mark the evidence as processed.
            extractor = LLMExtractor(m.llm, max_existing=m.extractor.max_existing,
                        system=m.extractor.system, strict=True) if isinstance(m.extractor, LLMExtractor) else m.extractor
            facts = extractor.extract(joined, existing)
            if getattr(extractor, 'failed', False):
                report.failed_batches += 1
                continue
            valid = [f for f in facts if f.op not in (ExtractOp.DELETE, ExtractOp.NOOP) and is_atomic_prose(f.content)]
            # Nonempty unusable output is not a successful consolidation.
            if facts and not valid:
                report.failed_batches += 1
                continue
            source_ids = [event.id for event, _ in records]
            for fact in valid:
                emb = m._embed(fact.content)
                if m._find_duplicate(fact.content, emb, MemoryLayer.SEMANTIC, scope or None):
                    continue
                meta = {**scope, 'source': 'dream-consolidation', 'evidenceKind': 'extracted',
                        'collection': 'knowledge'}
                if getattr(fact, 'kind', 'fact') in ('decision', 'preference'):
                    meta['memoryKind'] = fact.kind
                    meta['type'] = fact.kind
                if getattr(fact, "category", None):
                    meta["category"] = fact.category
                if getattr(fact, "dimension", None):
                    meta["dimension"] = fact.dimension
                m.store.add([Memory(content=fact.content, namespace=m.namespace,
                    layer=MemoryLayer.SEMANTIC, importance=max(0.5, fact.importance),
                    embedding=emb, source_ids=source_ids, metadata=meta, tags=["distilled"])])
                report.distilled += 1
            if self.extract_graph and m.graph_extractor.available and valid:
                try:
                    from .graph.temporal import TemporalGraph
                    from .stores.evidence import EvidenceStore
                    graph = TemporalGraph(EvidenceStore(m.store, scope), m.namespace, m.embedder)
                    report.graph_edges += len(graph.ingest_text(
                        '\n'.join(f.content for f in valid), m.graph_extractor, source_ids=source_ids))
                except Exception as e:
                    print(f'[logica-mind] scoped dream graph extraction failed ({type(e).__name__})', file=sys.stderr)
            # Source text survives, with provenance. No raw data is deleted.
            for event, _ in records:
                event.metadata = dict(event.metadata or {})
                event.metadata["consolidated"] = True
            m.store.add([event for event, _ in records])
            report.episodic_processed += len(records)
        report.consolidation_state = ('degraded' if report.episodic_processed else 'failed') if report.failed_batches else ('completed' if report.episodic_processed else 'idle')
        report.routing = list(getattr(m.llm, 'routing_receipts', []))[-20:]

    # ---- 2. reinforce ------------------------------------------------------
    def _reinforce(self, report: DreamReport) -> None:
        m = self.mind
        changed: List[Memory] = []
        # with_embeddings=False: só lemos importance/access_count — carregar os 43k×384 embeddings (que
        # nem tocamos) era metade do 127% CPU/ciclo que prendia a GIL e degradava o recall. (fix Camada 0)
        for mem in m.store.all(m.namespace, with_embeddings=False):
            if mem.access_count <= 0:
                continue
            # up to a ceiling: this runs every cycle on the same count, and without one every
            # memory that ever came up in a search ended as important as a decision
            new_imp = min(USED_IMPORTANCE, mem.importance + min(0.30, mem.access_count * 0.02))
            if new_imp > mem.importance:
                mem.importance = new_imp
                changed.append(mem)
        if changed:
            # bump_importance (UPDATE-only) em vez de add(): add() gravaria embedding=NULL (o mem veio
            # sem vetor) = APAGARIA o embedding de toda memória reforçada = data-loss. (fix Camada 0)
            m.store.bump_importance(m.namespace, [(x.id, x.importance) for x in changed])
            report.reinforced = len(changed)

    # ---- 3. decay / forget -------------------------------------------------
    def _evolve(self, report: DreamReport, limit: int = 40) -> None:
        """A-MEM-style self-organizing metadata: a memory with no life/work
        dimension inherits one from its nearest neighbours (majority vote over the
        k most similar memories that DO have a dimension). Fully offline and
        deterministic — it lets the keyless path acquire categorization over time
        without an LLM. Fail-soft: a memory with no embedding is skipped."""
        from collections import Counter
        m = self.mind
        sem = m.store.all(m.namespace, [MemoryLayer.SEMANTIC])
        undimensioned = [x for x in sem if not (x.metadata or {}).get("dimension")]
        for mem in undimensioned[:limit]:
            if not mem.embedding:
                continue
            try:
                hits = m.store.search(m.namespace, mem.embedding, mem.content,
                                      [MemoryLayer.SEMANTIC], 6)
            except Exception:
                continue
            votes = Counter()
            for h in hits:
                if h.memory.id == mem.id:
                    continue
                d = (h.memory.metadata or {}).get("dimension")
                if d and h.score >= 0.45:                 # only confident neighbours vote
                    votes[d] += 1
            if votes:
                md = dict(mem.metadata or {})
                md["dimension"] = votes.most_common(1)[0][0]
                md["dimension_source"] = "neighbor-evolved"
                mem.metadata = md
                m.store.add([mem])                        # upsert by id
                report.evolved += 1

    def _prune(self, report: DreamReport) -> None:
        m = self.mind
        # decay/forget the configured layers (episodic by default; semantic too if
        # asked). Belt-and-suspenders even if a future caller bypasses the __init__
        # filter: never raw-delete a USER row, and never delete an OPEN graph edge
        # (valid_to is None) — those are governed by synthesize()/valid_to, not decay.
        for mem in m.store.all(m.namespace, self.prune_layers, with_embeddings=False):
            if mem.layer == MemoryLayer.USER:
                continue
            if mem.layer == MemoryLayer.GRAPH and (mem.metadata or {}).get("valid_to") is None:
                continue
            # content-type-aware half-life: a recorded decision should outlive a
            # transient handoff. The type comes from metadata/tags; durable types
            # decay slowly (or never), ephemeral ones fast. Falls back to the global
            # half-life when no type is known.
            hl = _half_life_for(mem, m.half_life_days)
            if hl is None:                       # type marked permanent → never decays
                continue
            # frequent recall extends a memory's life (access-reinforcement), up to 3x
            hl *= min(3.0, 1.0 + 0.5 * mem.access_count)
            rec = recency_score(_age_seconds(mem.created_at), hl)
            strength = mem.importance * rec
            if mem.access_count == 0 and strength < self.prune_floor:
                if m.store.delete(m.namespace, mem.id):
                    report.forgotten += 1
