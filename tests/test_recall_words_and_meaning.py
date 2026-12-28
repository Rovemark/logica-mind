"""A memory that says what was asked comes first even when the model misreads the sentence.

27/12/2026: with a vector on every memory, the ranking used only the cosine of an English
model. "aluguel de brinquedos e mesas para aniversários" returned five unrelated memories
while the one about renting toys and tables for parties stayed out of the list."""
from logica_mind import LogicaMind
from logica_mind.embeddings.base import Embedder
from logica_mind.stores.base import blend, index_words, subject_words, word_match
from logica_mind.stores.postgres import PostgresStore
from logica_mind.stores.sqlite import SQLiteStore
from logica_mind.types import Memory

RIGHT = "O negócio da família é locação de itens para festas: brinquedos infláveis, mesas e cadeiras."
ASK = "aluguel de brinquedos e mesas para aniversários"
NOISE = ["Conversa sobre aniversário da empresa ficou para depois.", "Falar de brinde de fim de ano com a equipe.",
         "Pedido para melhorar o programa de pontos.", "Teste do aplicativo com a equipe de entrega."]


# What all-MiniLM-L6-v2 really answers for these sentences (28/12/2026): the wrong one wins.
MEASURED = dict(zip([RIGHT, *NOISE], (0.469, 0.508, 0.42, 0.42, 0.409)))


class Confused(Embedder):
    name, dim = "confused", 2

    def embed(self, texts):
        return [[1.0, 0.0] if t == ASK else [MEASURED[t], (1 - MEASURED[t] ** 2) ** 0.5] for t in texts]


def test_words_bring_the_right_memory_to_the_top(tmp_path):
    mind = LogicaMind(store=SQLiteStore(str(tmp_path / "a.db")), embedder=Confused(), namespace="t", track_access=False)
    for text in [RIGHT, *NOISE]:
        mind.remember(text)
    assert mind.recall(ASK, limit=5)[0].memory.content == RIGHT


def test_postgres_ranks_like_sqlite():
    pairs = [(Memory(content=text, namespace="t"), near) for text, near in MEASURED.items()]
    out = PostgresStore._ranquear_com_sim(pairs, ASK, 5)
    assert out[0].memory.content == RIGHT and out[1].components["similarity"] < out[0].components["similarity"]


def test_same_word_in_plural_accent_and_tense():
    for a, b in (("locação", "locações"), ("viagem", "viagens"), ("papel", "papéis"), ("mensal", "mensais"),
                 ("brinquedo", "Brinquedos"), ("entrega", "entregar"), ("avião", "aviões"), ("table", "tables")):
        assert subject_words(a) == subject_words(b), (a, b)
    assert subject_words("de para com que the of") == []


def test_roots_are_beginnings_so_the_index_finds_them():
    from logica_mind.stores.base import _root, _tokens, fold
    for word in _tokens(fold("locações viagens papéis mensais brinquedos entregar aviões reunião contadora tables")):
        assert word.startswith(_root(word)), word
    assert index_words("de para") == ["de", "para"]


def test_a_common_word_alone_is_not_a_match():
    full, one = word_match("contrato com a transportadora", ["contrato com a transportadora vence em junho", "contrato de aluguel"])
    assert full == 1.0 and one < 0.6
    assert blend(0.5, 0.0) == 0.5 and blend(0.5, 1.0) <= 1.0


def test_a_memory_seen_many_times_does_not_win_every_question(tmp_path):
    """Every recall counts its own results: without a limit the wrong ones feed themselves."""
    mind = LogicaMind(store=SQLiteStore(str(tmp_path / "a.db")), embedder=Confused(), namespace="t", track_access=False)
    for text in [RIGHT, *NOISE]:
        mind.remember(text)
    wrong = [m.id for m in mind.store.all("t") if m.content != RIGHT]
    for _ in range(200):
        mind.store.touch("t", wrong)
    assert mind.recall(ASK, limit=5)[0].memory.content == RIGHT
    mind.store.bump_importance("t", [(i, 1.0) for i in wrong])      # what older versions left behind
    assert RIGHT in [r.memory.content for r in mind.recall(ASK, limit=2)]


def test_use_raises_the_importance_only_up_to_a_ceiling(tmp_path):
    from logica_mind.dreaming import Dreamer
    mind = LogicaMind(store=SQLiteStore(str(tmp_path / "a.db")), embedder=Confused(), namespace="t", track_access=False)
    for text in NOISE[:2]:
        mind.remember(text)
    used, decided = mind.store.all("t")
    mind.store.bump_importance("t", [(decided.id, 0.95)])
    for _ in range(30):
        mind.store.touch("t", [used.id, decided.id])
        Dreamer(mind, prune=False, synthesize_user=False).run()
    now = {m.id: round(m.importance, 2) for m in mind.store.all("t")}
    assert now == {used.id: 0.6, decided.id: 0.95}
