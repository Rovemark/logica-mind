"""Changing the model that understands the memories: no pause, no mixture, no loss.

The Postgres part runs where LM_TEST_PG_DSN points to an empty database with pgvector."""
import os
import threading

import pytest

from logica_mind import LogicaMind
from logica_mind.embeddings.base import Embedder
from logica_mind.stores.base import same_fact, says_it_all
from logica_mind.stores.sqlite import SQLiteStore
from logica_mind.vector_switch import ActiveEmbedder, pick, switch, vector_store

DSN = os.environ.get("LM_TEST_PG_DSN")
postgres = pytest.mark.skipif(not DSN, reason="needs LM_TEST_PG_DSN")


class Toy(Embedder):
    """Each model places the same word somewhere else, like two real models do."""
    name = "toy"

    def __init__(self, model, shift, dim=384):
        self.model, self.shift, self._dim, self.fail = model, shift, dim, False

    @property
    def dim(self):
        return self._dim

    def embed(self, texts):
        if self.fail:
            raise RuntimeError("no network")
        out = []
        for t in texts:
            v = [0.0] * self._dim
            for w in (t or "").lower().split():
                v[(sum(map(ord, w)) * 31 + self.shift) % self._dim] += 1.0
            n = sum(x * x for x in v) ** 0.5 or 1.0
            out.append([x / n for x in v])
        return out


def test_two_facts_that_look_alike_are_two_facts():
    for a, b in (("A reunião com o contador é na terça às 9h.", "A reunião com o contador é na quinta às 14h."),
                 ("O aluguel vence no dia 10.", "O aluguel vence no dia 25."), ("O aluguel vence dia 5.", "O aluguel vence dia 7."),
                 ("Prefere café sem açúcar.", "Prefere café com açúcar."), ("O sócio viaja amanhã.", "O sócio não viaja amanhã."),
                 ("Contrato do cliente A assinado.", "Contrato do cliente B assinado."), ("会议在星期二", "会议在星期四")):
        assert not same_fact(a, b), (a, b)
    assert same_fact("O cliente prefere entregas  pela manhã.", "cliente prefere entrega pela manhã")


class Blur(Embedder):
    name, dim = "blur", 2

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


def test_a_model_that_sees_everything_alike_loses_and_deletes_nothing(tmp_path):
    mind = LogicaMind(store=SQLiteStore(str(tmp_path / "a.db")), embedder=Blur(), namespace="t", track_access=False)
    for day in ("terça", "quinta", "quinta"):
        mind.remember(f"A reunião com o contador é na {day}.")
    assert len(mind.store.all("t")) == 2
    assert mind.forget(query="reunião com o contador na sexta") == 0
    assert mind.forget(query="reunião com o contador na terça") == 1
    assert [m.content for m in mind.store.all("t")] == ["A reunião com o contador é na quinta."]
    assert says_it_all("reunião terça", "A reunião é na terça") and not says_it_all("de para", "de para")


def test_words_do_not_push_a_memory_into_deletion(tmp_path):
    class Half(Blur):
        def embed(self, texts):
            return [[1.0, 0.0] if t.startswith("contrato") else [0.8, 0.6] for t in texts]
    mind = LogicaMind(store=SQLiteStore(str(tmp_path / "a.db")), embedder=Half(), namespace="t", track_access=False)
    mind.remember("O contrato da transportadora vence em junho e traz a multa combinada na reunião.")
    assert mind.forget(query="contrato transportadora") == 0


def test_store_without_room_for_two_models_keeps_the_one_it_has(tmp_path):
    store, old, new = SQLiteStore(str(tmp_path / "a.db")), Toy("old", 0), Toy("new", 7)
    assert vector_store(store) is None and pick(store, old, new) is old
    assert switch(LogicaMind(store=store, embedder=ActiveEmbedder(old)), new) is False


@pytest.fixture
def pg():
    from logica_mind.stores.postgres import PostgresStore, _TABELA
    import psycopg
    with psycopg.connect(DSN, autocommit=True) as con:
        con.execute(f"DROP TABLE IF EXISTS {_TABELA}, {_TABELA}_vectors")
    store = PostgresStore(DSN)
    yield store
    store.close()


ASK = "contrato numero 7 cliente"


def _full(store, n=60):
    old, new = Toy("old", 0), Toy("new", 7)
    mind = LogicaMind(store=store, embedder=ActiveEmbedder(old), namespace="t", track_access=True)
    for i in range(n):
        mind.remember(f"contrato numero {i} cliente", extract=False)
    return mind, old, new


def _found(mind, text):
    """First place, and by the vector: question and memory in the space of the same model."""
    top = mind.store.search("t", mind.embedder.embed_query(text), text, None, 3)[0]
    return top.memory.content == text and top.components["meaning"] > 0.99


def _right(mind):
    return _found(mind, ASK)


@postgres
def test_empty_memory_starts_on_the_new_model(pg):
    old, new = Toy("old", 0), Toy("new", 7)
    new.fail = True
    assert pick(pg, old, new) is old and pg.vector_model() is None
    new.fail = False
    assert pick(pg, old, new) is new and pg.vector_model() == "new" and pick(pg, old, new) is new


@postgres
def test_the_search_answers_during_the_whole_change(pg):
    mind, old, new = _full(pg)
    assert pick(pg, old, new) is old and _right(mind)
    wrong, stop, turns = [], threading.Event(), []

    def reader():
        while not stop.is_set():
            r = mind.recall(ASK, limit=3) if len(turns) % 2 else mind.recall_across(ASK, limit=3)
            turns.append(1)
            if not r or r[0].memory.content != ASK:
                wrong.append([x.memory.content for x in r])
    threads = [threading.Thread(target=reader) for _ in range(3)]
    [t.start() for t in threads]
    seen = {}

    def pause(_):
        if not seen:                                    # written in the middle of the change
            seen["x"] = mind.remember("bilhete escrito durante a troca", extract=False)
    status = {}
    assert switch(mind, new, status=status, batch=7, sleep=pause) is True
    stop.set(); [t.join() for t in threads]
    assert not wrong and len(turns) > 5
    assert pg.vector_model() == "new" and status == {"model": "new"} and mind.embedder.model == "new"
    assert _right(mind) and _found(mind, "bilhete escrito durante a troca")
    assert pg.missing_embeddings() == [] and len(pg.all("t")) == 61
    for m in pg.all("t"):
        assert sum(a * b for a, b in zip(m.embedding, new.embed([m.content])[0])) > 0.999
    # a new start finds everything in place
    from logica_mind.stores.postgres import PostgresStore
    again = PostgresStore(DSN)
    assert pick(again, old, new) is new and not again._has_column("new_embedding")
    assert again._q("SELECT count(*) FROM pg_indexes WHERE indexname IN ('idx_lmpg_vec','idx_lmpg_new_vec')", fetch="one")[0] == 1
    again.close()


@postgres
def test_an_interrupted_change_goes_on_and_changes_nothing_before(pg):
    mind, old, new = _full(pg)
    count = []

    def cut(_):
        count.append(1)
        if len(count) == 3:
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        switch(mind, new, batch=10, sleep=cut)
    assert pg.vector_model() is None and mind.embedder.model == "old" and _right(mind)
    assert len(pg.without_new_vector()) == 30
    edited = pg.all("t")[0]
    edited.content = "texto trocado depois"
    edited.embedding = old.embed([edited.content])[0]
    pg.add([edited])                                    # its prepared vector is no longer valid
    assert switch(mind, new, batch=10, sleep=lambda _: None) is True
    assert _found(mind, "texto trocado depois") and _right(mind)


@postgres
def test_half_done_for_another_model_starts_again(pg):
    mind, old, new = _full(pg, 12)
    pg.open_new_vectors("other")
    pg.put_new_vectors([(m.id, m.content, [1.0] * 384) for m in pg.all("t")])
    assert switch(mind, new, sleep=lambda _: None) is True and _right(mind)


@postgres
def test_a_late_write_of_the_old_model_is_fixed(pg):
    mind, old, new = _full(pg, 12)
    late = pg.all("t")[3]

    def settle(seconds):
        if seconds == 900.0:
            late.embedding = old.embed([late.content])[0]
            pg.add([late])
    assert switch(mind, new, sleep=settle) is True
    now = pg.get("t", late.id)
    assert sum(a * b for a, b in zip(now.embedding, new.embed([now.content])[0])) > 0.999


@postgres
def test_no_network_or_disk_leaves_everything_as_it_was(pg, monkeypatch):
    mind, old, new = _full(pg, 9)
    new.fail = True
    with pytest.raises(RuntimeError):
        switch(mind, new, sleep=lambda _: None)
    new.fail = False
    import logica_mind.vector_switch as vs
    monkeypatch.setattr(vs, "MIN_FREE", 1 << 62)
    with pytest.raises(RuntimeError):
        switch(mind, new, sleep=lambda _: None)
    assert not pg._has_column("new_embedding") and _right(mind)
