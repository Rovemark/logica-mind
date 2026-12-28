"""Change the model that turns memories into vectors without stopping the search.

The model in use keeps answering while the vectors of the new one are prepared beside it,
slowly, and everything changes at once at the end. Interrupted (restart, no network, no
disk), it goes on from where it stopped the next time; until then nothing changes.
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, List, Optional

from .embeddings.base import Embedder

MIN_FREE = 3 * 1024 ** 3


class ActiveEmbedder(Embedder):
    """The embedder everyone holds; the model behind it can change while running."""

    def __init__(self, current: Embedder):
        self.current = current
        self._turn = 0
        self._still = threading.Event()
        self._still.set()

    @property
    def turn(self) -> int:
        """Which model is answering, by count. Waits out the instant of the change."""
        self._still.wait(90)
        return self._turn

    @contextmanager
    def changing_to(self, new: Embedder):
        """The instant of the change: who arrives waits, and starts on the new model."""
        self._still.clear()
        try:
            yield
            self.current = new
            self._turn += 1
        finally:
            self._still.set()

    @property
    def name(self) -> str:
        return self.current.name

    @property
    def model(self) -> Optional[str]:
        return getattr(self.current, "model", None)

    @property
    def dim(self) -> int:
        return self.current.dim

    def embed(self, texts: List[str]) -> List[List[float]]:
        return self.current.embed(texts)

    def embed_one(self, text: str) -> List[float]:
        return self.current.embed_one(text)

    def embed_query(self, text: str) -> List[float]:
        return self.current.embed_query(text)


def vector_store(store):
    """The store that keeps the vectors, when it can hold two models at the same time."""
    first = (getattr(store, "stores", None) or [store])[0]
    return first if callable(getattr(first, "use_new_vectors", None)) else None


def pick(store, old: Embedder, new: Embedder) -> Embedder:
    """The model to answer with now: the one the stored vectors were made with. An empty
    memory starts on the new one, if its files can be had."""
    keeper = vector_store(store)
    if keeper is None:
        return old
    used = keeper.vector_model()
    if used is None and not keeper.has_vectors():
        try:
            new.embed(["warmup"])
            keeper.set_vector_model(new.model)
            return new
        except Exception as e:
            print(f"[logica-mind] {new.model} indisponível agora, usando {old.model} ({e})", file=sys.stderr)
            return old
    return new if used == new.model else old


def switch(mind, new: Embedder, *, status: Optional[dict] = None, batch: int = 16,
           rest: float = 1.0, settle: float = 900.0, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Prepare the vectors of `new` and change to it. `rest` is the pause after each batch, as
    a share of the time it took: the computer belongs to who is using it."""
    keeper, active = vector_store(mind.store), mind.embedder
    if keeper is None or not isinstance(active, ActiveEmbedder) or active.model == new.model:
        return False
    if keeper.vector_model() == new.model:
        with active.changing_to(new):
            pass
        return True
    free = shutil.disk_usage(os.path.dirname(os.path.abspath(keeper.path)) if os.path.isdir(
        os.path.dirname(os.path.abspath(keeper.path))) else os.path.expanduser("~")).free
    if free < MIN_FREE:
        raise RuntimeError("less than 3 GB free on the disk")
    new.embed(["warmup"])                               # downloads and checks the files first
    if new.dim != active.dim:
        raise RuntimeError(f"{new.model} has {new.dim} dimensions and the memory uses {active.dim}")
    keeper.open_new_vectors(new.model)
    state = status if status is not None else {}
    done = 0
    for _ in range(20):                                 # each turn covers what was written during the last
        ids = keeper.without_new_vector()
        if done and len(ids) <= batch:
            break
        state["preparing"] = {"model": new.model, "done": done, "total": done + len(ids)}
        if not ids:
            break
        for i in range(0, len(ids), batch):
            began = time.monotonic()
            rows = keeper.texts_of(ids[i:i + batch])
            vectors = new.embed([text or "" for _, text in rows])
            if len(vectors) != len(rows):
                raise RuntimeError(f"embedder returned {len(vectors)} vectors for {len(rows)} inputs")
            keeper.put_new_vectors([(mid, text, v) for (mid, text), v in zip(rows, vectors)])
            done += len(rows)
            state["preparing"]["done"] = done
            sleep((time.monotonic() - began) * rest)
    keeper.index_new_vectors()
    with active.changing_to(new):
        moment = keeper.use_new_vectors(new.model)
    state.pop("preparing", None)
    state["model"] = new.model
    print(f"[logica-mind] {done} memórias passaram para {new.model}", file=sys.stderr)
    mind.embed_missing()
    sleep(settle)                                       # a write that began before the change has ended by now
    late: dict = {}
    for ns, mid, text in keeper.touched_since(moment):
        late.setdefault(ns, []).append((mid, text or ""))
    for ns, rows in late.items():
        for i in range(0, len(rows), batch):
            chunk = rows[i:i + batch]
            mind.store.set_embeddings(ns, [(m, v) for (m, _), v in zip(chunk, new.embed([t for _, t in chunk]))])
    return True
