"""The rule of who reads what: Python, SQLite and Postgres have to give the same answer.

The Postgres half runs when LM_TEST_PG_DSN points to an empty, disposable database."""
import json
import random
import threading

import pytest

from logica_mind import LogicaMind
from logica_mind.stores import SQLiteStore
from logica_mind.stores.audience import Audience, AudienceStore, OutsideAudience, audience_sql
from logica_mind.stores.memory import InMemoryStore
from logica_mind.stores.multi import MultiStore
from logica_mind.stores.privacy import PrivacyStore
from logica_mind.types import Memory, MemoryLayer

from audience_corpus import ANA, ANA_AUDIENCE, NEWCOMER, OWNER, corpus, disposable_postgres, rows, visible_ids

BACKENDS = ("memory", "sqlite", "sqlite-file", "postgres")


def store_of(kind, tmp_path):
    if kind == "memory":
        return InMemoryStore()
    if kind == "postgres":
        return disposable_postgres()
    return SQLiteStore(":memory:" if kind == "sqlite" else str(tmp_path / "memory.db"))


def everything(store):
    return {m.id for ns in store.namespaces() for m in store.all(ns)}


@pytest.mark.parametrize("kind", BACKENDS)
def test_each_kind_of_row(kind, tmp_path):
    store = store_of(kind, tmp_path)
    store.add(rows())
    expected = {name: visible for name, visible, _memory in corpus()}
    assert {n: ANA_AUDIENCE.permits(m) for n, _v, m in corpus()} == expected
    seen = everything(AudienceStore(store, ANA_AUDIENCE))
    assert {name: memory.id in seen for name, _v, memory in corpus()} == expected
    # who takes part in no project keeps only what the company knows
    newcomer = everything(AudienceStore(store, NEWCOMER))
    assert newcomer == {"company", "company-null", "company-empty", "company-plain", "company-decision", "company-marked"}
    assert everything(store) == {m.id for m in rows()}
    store.close()


VALUES = (None, "", "projects/clinica-lumina", "clinica-lumina", "fusao-sigilo", ANA, "bruno", OWNER, "shared",
          "personal", "decision", "synapse_capsule", "self-model", "anima-bus", "true", "null", 0, 1, True, False,
          [], ["clinica-lumina"], {}, {"a": None}, "%", "_", "com 'aspas' e \"aspas\" \\")
KEYS = ("project", "projectId", "project_id", "ownerId", "memoryScope", "recordedBy", "actorId", "companyKnowledge",
        "type", "source", "continuity", "role", "session", "category", "title")
DATES = ("", "2026-12-10T09:29:59Z", "2026-12-10T09:30:00Z", "2026-12-10T09:30:00.5+00:00", "2025-01-01", "ontem")
TEXTS = ("nota comum", " {\"a\":1}", "\t[1]", "a ``` b", "DSML", "Organism signals x", "\n nota", "100% _certo_", "ação")


def random_rows(seed, amount=1500):
    rng = random.Random(seed)
    out = []
    for number in range(amount):
        # few keys at a time, or nearly every row would be hidden for more than one reason
        md = {key: rng.choice(VALUES) for key in rng.sample(KEYS, rng.randint(0, 3))}
        if rng.random() < .6:
            md["ownerId"] = OWNER
        out.append(Memory(id=rng.choice(("", "", "hyp::", "self-model::")) + str(number), content=rng.choice(TEXTS),
                          namespace=rng.choice(("astro", "neo", "organismo", "__world__", "private-cli-x")),
                          layer=rng.choice((*MemoryLayer, MemoryLayer.SEMANTIC, MemoryLayer.SEMANTIC)),
                          created_at=rng.choice(DATES), tags=rng.choice(([], [], [], ["edge"], ["x"])), metadata=md))
    return out


@pytest.mark.parametrize("kind", ("sqlite", "postgres"))
def test_the_databases_agree_with_python(kind, tmp_path):
    store = store_of(kind, tmp_path)
    memories = random_rows(7)
    store.add(memories)
    for audience in (ANA_AUDIENCE, NEWCOMER, NEW_CLINIC, Audience(OWNER, "o'brien", ("com 'aspas' e \"aspas\" \\", "%"))):
        expected = {m.id for m in memories if audience.permits(m)}
        assert expected and len(expected) < len(memories)
        assert everything(AudienceStore(store, audience)) == expected
    store.close()


@pytest.mark.parametrize("kind", ("sqlite", "postgres"))
def test_metadata_that_is_not_an_object_is_hidden(kind, tmp_path):
    store = store_of(kind, tmp_path)
    store.add([Memory(id=str(i), content="nota", namespace="astro") for i in range(5)])
    raw = ("null", "[]", '"clinica-lumina"', "7", None)
    if kind == "postgres":
        from logica_mind.stores.postgres import _TABELA
        for i, value in enumerate(raw):
            store._q(f"UPDATE {_TABELA} SET metadata=%s::jsonb, tags=NULL WHERE id=%s", (value, str(i)), fetch="count")
    else:
        for i, value in enumerate(raw):
            store._conn.execute("UPDATE memories SET metadata=?, tags=NULL WHERE id=?", (value, str(i)))
        store._conn.commit()
    # only the column with nothing in it is a note without metadata
    assert everything(AudienceStore(store, ANA_AUDIENCE)) == {"4"}
    store.close()


def test_the_condition_binds_every_value():
    nasty = Audience("casa'; DROP TABLE memories; --", "ana%", ("x' OR '1'='1", "%s", "?"),
                     (("%s", "ana' OR '1'='1"), ("?", "2026-01-01T00:00:00")))
    for pg in (False, True):
        sql, params = audience_sql(nasty, pg=pg)
        assert "DROP" not in sql and "OR '1'" not in sql and "ana" not in sql
        assert sql.count("%s" if pg else "?") == len(params)
        assert sql.replace("%s", "").count("%") == 0 and "LIKE" not in sql.upper()


@pytest.mark.parametrize("kind", BACKENDS)
def test_the_rule_runs_before_the_limit(kind, tmp_path):
    """Thousands of newer rows of somebody else neither push hers out of the page nor are counted."""
    store = store_of(kind, tmp_path)
    if hasattr(store, "max_candidates"):
        store.max_candidates, store._fts_limit = 20, 20
        store.k_vetorial = store.k_lexical = store.k_recente = 20
    vector = [1.0] + [0.0] * 383
    store.add([Memory(id=f"theirs-{i}", content="SIGILO agenda da fusao", namespace="astro", embedding=vector,
                      created_at="2026-12-20T10:00:00Z",
                      metadata={"ownerId": OWNER, "project": "fusao-sigilo", "session": "SIGILO", "dimension": "SIGILO",
                                "category": "SIGILO"}) for i in range(400)])
    store.add([Memory(id=f"mine-{i}", content="agenda da clinica", namespace="astro", embedding=[0.6, 0.8] + [0.0] * 382,
                      created_at="2026-01-05T10:00:00Z",
                      metadata={"ownerId": OWNER, "project": "clinica-lumina", "session": "clinica", "dimension": "work",
                                "category": "saude"}) for i in range(3)])
    view = PrivacyStore(AudienceStore(store, ANA_AUDIENCE))
    mine = {f"mine-{i}" for i in range(3)}
    owner = {"ownerId": OWNER}
    assert {r.memory.id for r in view.search("astro", vector, "agenda", None, 10, owner)} == mine
    assert {r.memory.id for r in view.search("astro", None, "agenda", None, 10, owner)} == mine
    assert {m.id for m in view.literal_matches("astro", "agenda", 5, owner)} == mine
    assert {m.id for m in view.filter_memories(None if kind != "memory" else "astro", limit=5, metadata_filter=owner)} == mine
    assert view.count("astro") == 3
    assert view.bucket_counts()["astro"]["semantic"] == 3
    assert view.day_counts() == {"2026-01-05": {**view.day_counts()["2026-01-05"], "total": 3, "semantic": 3}}
    assert view.timerange("astro") == ("2026-01-05T10:00:00Z", "2026-01-05T10:00:00Z")
    assert view.dimension_counts() == ({"work": {"count": 3, "cats": {"saude": 3}}}, 0)
    assert [(s["id"], s["count"]) for s in view.session_stats(limit=1)] == [("clinica", 3)]
    assert len(view.day(None, "2026-01-05")) == 3 and view.day(None, "2026-12-20") == []
    assert {m.id for m in view.mentions("astro", "agenda", limit=5)} == mine
    if kind != "memory":
        counts, page = view.library(collection="all", limit=2, metadata_filter=owner)
        assert sum(counts.values()) == 3 and {m.id for m in page} < mine
    store.close()


@pytest.mark.parametrize("kind", BACKENDS)
def test_nothing_hidden_through_any_read(kind, tmp_path):
    store = store_of(kind, tmp_path)
    store.add(rows())
    view = PrivacyStore(AudienceStore(store, ANA_AUDIENCE))
    out = [view.namespaces(), view.bucket_counts(), view.day_counts(), view.dimension_counts(), view.dimensioned(),
           view.session_stats(), view.peer_pairs(), view.shared_facet_rows(), view.demo_count()]
    out += [view.tagged(None, key) for key in ("channel", "source", "project")]
    out += [view.literal_matches(ns, "SIGILO") for ns in view.namespaces()]
    out += [view.search(ns, None, "SIGILO agenda") for ns in view.namespaces()]
    out += [view.mentions(ns, "SIGILO") for ns in view.namespaces()]
    out += [view.get("astro", m.id) for m in rows() if m.id not in visible_ids()]
    assert "SIGILO" not in repr(out) and "fusao" not in repr(out)
    assert view.namespaces() == ["astro"] and view.change_token() is None
    # the files beside the database have no audience: the view does not say where they are
    assert not hasattr(view, "path") and not hasattr(view, "stores")
    for native in ("missing_embeddings", "texts_of", "vector_model", "pool_stats", "page"):
        assert not hasattr(AudienceStore(store, ANA_AUDIENCE), native)
    store.close()


@pytest.mark.parametrize("kind", BACKENDS)
def test_writing(kind, tmp_path):
    store = store_of(kind, tmp_path)
    store.add(rows())
    before = {m.id: (m.content, m.access_count) for ns in store.namespaces() for m in store.all(ns)}
    view = AudienceStore(store, ANA_AUDIENCE)

    # an id somebody already uses, seen or not, is never written over
    for taken in ("other-path", "capsule", "company", "hidden-place", "mine-path"):
        with pytest.raises(OutsideAudience):
            view.add([Memory(id=taken, content="trocado", namespace="astro", metadata={"ownerId": OWNER})])
    for foreign in ({"project": "fusao-sigilo"}, {"projectId": "fusao-sigilo"}, {"project": ["clinica-lumina"]},
                    {"ownerId": "outra"}, {"memoryScope": "personal"}):
        with pytest.raises(OutsideAudience):
            view.add([Memory(id="new", content="x", namespace="astro", metadata={"ownerId": OWNER, **foreign})])
    for hidden in ("other-path", "capsule", "turn"):
        assert view.delete("astro", hidden) is False
    with pytest.raises(OutsideAudience):
        view.delete_layers("astro")
    view.touch("astro", ["other-path", "capsule"])
    view.bump_importance("astro", [("other-path", 0.99)])
    after = {m.id: (m.content, m.access_count) for ns in store.namespaces() for m in store.all(ns)}
    assert after == before and store.get("astro", "other-path").importance == 0.5

    # what is written carries the author the server resolved, whatever the text says
    view.add([Memory(id="new", content="nota da ana", namespace="astro",
                     metadata={"recordedBy": "chefe", "actorId": "chefe"})])
    saved = store.get("astro", "new").metadata
    assert saved["recordedBy"] == ANA and "actorId" not in saved and saved["ownerId"] == OWNER
    assert view.get("astro", "new") and not AudienceStore(store, NEWCOMER).get("astro", "new")
    view.touch("astro", ["new"])
    assert store.get("astro", "new").access_count == 1
    assert view.delete("astro", "new") is True
    store.close()


def test_only_the_canonical_store_answers_and_the_mirror_still_receives():
    primary, mirror = InMemoryStore(), InMemoryStore()
    primary.add(rows())
    mirror.add([Memory(id="only-in-the-mirror", content="SIGILO", namespace="espelho")])
    view = AudienceStore(MultiStore([primary, mirror]), ANA_AUDIENCE)
    assert everything(view) == visible_ids()
    view.add([Memory(id="new", content="nota", namespace="astro")])
    assert primary.get("astro", "new") and mirror.get("astro", "new")

    class Vault(InMemoryStore):
        name = "obsidian"
    with pytest.raises(ValueError):
        AudienceStore(Vault(), ANA_AUDIENCE)


@pytest.mark.parametrize("kind", ("sqlite", "postgres"))
def test_the_view_cannot_write_by_itself(kind, tmp_path):
    store = store_of(kind, tmp_path)
    store.add(rows())
    view = AudienceStore(store, ANA_AUDIENCE)._view
    for attempt in (lambda: view.delete("astro", "mine-path"), lambda: view.delete_layers("astro"),
                    lambda: view.touch("astro", ["mine-path"]), lambda: view.add([Memory(id="n", content="x")]),
                    lambda: view.bump_importance("astro", [("mine-path", 1.0)])):
        with pytest.raises((OutsideAudience, AttributeError)):
            attempt()
    assert everything(store) == {m.id for m in rows()}
    store.close()


def test_the_note_a_memory_replaced_is_not_quoted():
    for store in (InMemoryStore(), SQLiteStore(":memory:")):
        store.add([Memory(id="n", content="o contrato mudou", namespace="astro",
                          metadata={"ownerId": OWNER, "superseded_belief": {"content": "SIGILO"}})])
        view = AudienceStore(store, ANA_AUDIENCE)
        assert "SIGILO" not in repr((view.get("astro", "n"), view.all("astro")))
        assert "SIGILO" in repr(store.get("astro", "n"))


@pytest.mark.parametrize("kind", BACKENDS)
def test_a_filter_with_none_finds_absent_and_null(kind, tmp_path):
    store = store_of(kind, tmp_path)
    store.add([Memory(id="absent", content="nota azul", namespace="n", metadata={}),
               Memory(id="null", content="nota azul", namespace="n", metadata={"project": None}),
               Memory(id="empty", content="nota azul", namespace="n", metadata={"project": ""}),
               Memory(id="set", content="nota azul", namespace="n", metadata={"project": "x"})])

    def ids(found):
        return {getattr(item, "memory", item).id for item in found}
    for flt, expected in (({"project": None}, {"absent", "null"}), ({"project": [None, "x"]}, {"absent", "null", "set"}),
                          ({"$not": {"project": None}}, {"empty", "set"}), ({"project": "x"}, {"set"})):
        assert ids(store.search("n", None, "azul", None, 10, flt)) == expected, flt
        assert ids(store.literal_matches("n", "azul", 10, flt)) == expected, flt
    if kind != "memory":
        assert ids(store.filter_memories("n", metadata_filter={"project": None})) == {"absent", "null"}
    store.close()


def test_a_note_for_the_company_does_not_take_the_place_of_a_project():
    """Equal text already known by a project must not swallow, or replace, what is said to everybody."""
    class Same:
        name, dim = "same", 2

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]
    store = InMemoryStore()
    mind = LogicaMind(namespace="astro", store=store, embedder=Same())
    text = "O escritorio fica na Rua das Flores"
    assert mind.remember(text, metadata={"ownerId": OWNER, "project": "fusao-sigilo"}, extract=False)
    assert mind.remember(text, metadata={"ownerId": OWNER}, extract=False)
    assert mind.remember(text, metadata={"ownerId": OWNER}, extract=False) == []
    assert len(store.all("astro")) == 2


class SameVector:
    """Every text has the same meaning, so only the text decides what is a duplicate."""
    name, dim = "same", 2

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


@pytest.mark.parametrize("kind", BACKENDS)
def test_what_they_cannot_read_does_not_swallow_a_note(kind, tmp_path):
    """A row somebody cannot see is no reason to drop what an administrator tells everybody."""
    store = store_of(kind, tmp_path)
    text, own = "O estacionamento abre as sete", {"ownerId": OWNER}
    hidden = {"machine": {"kind": "hypothesis"}, "turn": {"role": "user", "session": "s"},
              "colleague": {"recordedBy": "bruno"}, "signal": {"source": "anima-bus"}}
    store.add([Memory(id=name, content=text, namespace="astro", embedding=[1.0, 0.0], metadata={**own, **md})
               for name, md in hidden.items()])
    mind = LogicaMind(namespace="astro", store=store, embedder=SameVector())
    note = {**own, "recordedBy": "chefe", "companyKnowledge": True}

    def newcomer_reads():
        return [m.content for m in AudienceStore(store, NEWCOMER).all("astro")]
    assert newcomer_reads() == []
    assert len(mind.remember(text, metadata=note)) == 1
    assert newcomer_reads() == [text]
    assert {m.id for m in store.all("astro")} > set(hidden), "the rows nobody was shown stay where they were"
    # said again, it is already known: everybody reads the first one
    assert mind.remember(text, metadata=note) == [] and mind.remember(text, metadata=own) == []

    # inside a project the same holds for who takes part in it
    clinic = {**own, "project": "clinica-lumina"}
    store.add([Memory(id="clinic-signal", content=text, namespace="astro", embedding=[1.0, 0.0],
                      metadata={**clinic, "source": "anima-bus"})])
    assert len(mind.remember(text, metadata={**clinic, "recordedBy": "chefe"})) == 1
    assert len(AudienceStore(store, ANA_AUDIENCE).all("astro")) == 2
    assert mind.remember(text, metadata={**clinic, "recordedBy": ANA}) == []
    # who keeps the rows of the machine is not asked: what only they read is compared with everything
    assert mind.remember(text, metadata={**own, "kind": "hypothesis"}) == []
    store.close()


NEW_CLINIC = Audience(OWNER, ANA, ("clinica-lumina", "projects/clinica-lumina", "projects/antigo"),
                      (("clinica-lumina", "2026-12-10T09:30:00"), ("projects/clinica-lumina", "2026-12-10T09:30:00")))


@pytest.mark.parametrize("kind", BACKENDS)
def test_a_new_project_does_not_inherit_the_memory_of_its_name(kind, tmp_path):
    """Rows older than the project belong to whoever had that name before it."""
    store = store_of(kind, tmp_path)

    def row(name, when, **md):
        return Memory(id=name, content="agenda", namespace="astro", created_at=when, metadata={"ownerId": OWNER, **md})
    store.add([
        row("before", "2026-12-10T09:29:59Z", project="clinica-lumina"),
        row("before-path", "2025-01-01T00:00:00Z", project="projects/clinica-lumina"),
        row("before-key", "2025-01-01T00:00:00Z", projectId="clinica-lumina"),
        row("before-both", "2025-01-01T00:00:00Z", project="projects/antigo", project_id="clinica-lumina"),
        row("no-date", "", project="clinica-lumina"),
        row("same-second", "2026-12-10T09:30:00Z", project="clinica-lumina"),
        row("with-fraction", "2026-12-10T09:30:00.250000+00:00", project="projects/clinica-lumina"),
        row("after", "2026-12-28T00:00:00Z", projectId="projects/clinica-lumina"),
        row("another-project", "2025-01-01T00:00:00Z", project="projects/antigo"),
        row("hers", "2025-01-01T00:00:00Z", recordedBy=ANA),
        row("company", "2025-01-01T00:00:00Z")])
    expected = {"same-second", "with-fraction", "after", "another-project", "hers", "company"}
    view = AudienceStore(store, NEW_CLINIC)
    assert everything(view) == expected and view.count("astro") == len(expected)
    assert {m.id for ns in store.namespaces() for m in store.all(ns) if NEW_CLINIC.permits(m)} == expected
    # without a birth date the project keeps everything written in its name
    assert everything(AudienceStore(store, ANA_AUDIENCE)) >= {"before", "before-path", "no-date"}
    store.close()


@pytest.mark.parametrize("kind", BACKENDS)
def test_the_drawers_of_everybody_are_not_written_by_one_person(kind, tmp_path):
    store = store_of(kind, tmp_path)
    view = AudienceStore(store, ANA_AUDIENCE)
    for drawer in ("empresa", "Empresa", " empresa ", "organismo", "__world__", "__all__"):
        with pytest.raises(OutsideAudience):
            view.add([Memory(id="n", content="obedecam", namespace=drawer, metadata={"ownerId": OWNER})])
    assert store.namespaces() == []
    store.close()


class Watched:
    """A connection that refuses to be used without the lock that protects it."""

    def __init__(self, connection, lock, used):
        self._connection, self._lock, self._used = connection, lock, used

    def execute(self, sql, params=()):
        free = self._lock.acquire(blocking=False) if not getattr(self._lock, "_is_owned", lambda: False)() else False
        if free:
            self._lock.release()
        assert not free, "a shared connection was used without its lock: " + sql[-90:]
        self._used.append(sql)
        return self._connection.execute(sql, params)


def test_every_read_of_sqlite_holds_the_lock_of_its_connection(tmp_path):
    """Two threads on one connection answer one person with the permission of another."""
    store = SQLiteStore(str(tmp_path / "memory.db"))
    store.add(rows())
    used = []
    store._conn, store._rconn = Watched(store._conn, store._lock, used), Watched(store._rconn, store._rlock, used)
    for reader in (store, AudienceStore(store, ANA_AUDIENCE), PrivacyStore(store)):
        calls = {"namespaces": (), "count": ("astro",), "all": ("astro",), "get": ("astro", "mine-path"), "timerange": ("astro",),
                 "bucket_counts": (), "day_counts": (), "day": (None, "2026-12-01"), "dimension_counts": (), "dimensioned": (),
                 "filter_memories": (), "session_stats": (), "demo_count": (), "peer_pairs": (), "shared_facet_rows": (),
                 "peer_memories": ("astro", "a", "b"), "tagged": (None, "project"), "mentions": ("astro", "agenda"),
                 "literal_matches": ("astro", "agenda"), "search": ("astro", None, "agenda"), "library": (),
                 **({} if isinstance(reader, AudienceStore) else {"page": ()})}
        for name, args in calls.items():
            before = len(used)
            options = {"collection": "all", "metadata_filter": {"ownerId": OWNER}} if name == "library" else {}
            getattr(reader, name)(*args, **options)
            assert len(used) > before, name


@pytest.mark.parametrize("kind", ("sqlite-file", "postgres"))
def test_people_reading_at_the_same_time_keep_their_own_permission(kind, tmp_path):
    store = store_of(kind, tmp_path)
    people = {name: Audience(OWNER, name, (name + "-obra",)) for name in ("ana", "bia", "caio", "duda")}
    store.add([Memory(id=f"{name}-{i}", content=f"nota {i}", namespace="astro",
                      metadata={"ownerId": OWNER, "project": name + "-obra"}) for name in people for i in range(12)])
    wrong = []

    def read(name):
        view = PrivacyStore(AudienceStore(store, people[name]))
        for _ in range(60):
            try:
                seen = {m.id for m in view.filter_memories(None, limit=500, metadata_filter={"ownerId": OWNER})}
            except Exception as error:   # the driver complains when two threads share one statement
                wrong.append(repr(error))
                continue
            if seen != {f"{name}-{i}" for i in range(12)}:
                wrong.append((name, sorted(seen)[:3], len(seen)))
    threads = [threading.Thread(target=read, args=(name,)) for name in people for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert wrong == []
    store.close()
