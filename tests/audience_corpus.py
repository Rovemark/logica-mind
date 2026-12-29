"""Rows shaped like the ones a real company keeps, and whether Ana may read each of them.

Ana is a common user of the company `casa`. She takes part in the clinic and in nothing else.
Every hidden row carries the word SIGILO in all the places that could reach a screen: text,
title, session, category, entity, namespace. A test only has to look for that word.
"""
import os

import pytest

from logica_mind.stores.audience import Audience
from logica_mind.types import Memory, MemoryLayer

OWNER, ANA = "casa", "ana"
ANA_AUDIENCE = Audience(OWNER, ANA, ("clinica-lumina", "projects/clinica-lumina"))
# somebody the server resolved, with no project at all
NEWCOMER = Audience(OWNER, "novata", ())

E, S, G, U = MemoryLayer.EPISODIC, MemoryLayer.SEMANTIC, MemoryLayer.GRAPH, MemoryLayer.USER


def disposable_postgres():
    """An empty Postgres store. The tests that use it share the database, so they run one at a time."""
    dsn = os.environ.get("LM_TEST_PG_DSN")
    if not dsn:
        pytest.skip("LM_TEST_PG_DSN is not set")
    from logica_mind.stores.postgres import PostgresStore, _TABELA
    store = PostgresStore(dsn)
    name = store._q("SELECT current_database()", fetch="one")[0]
    assert "test" in name, f"the table is emptied here, so the database has to be a test one, not {name!r}"
    store._q(f"TRUNCATE {_TABELA}", fetch="count")
    return store


def _row(name, visible, content, layer=S, ns="astro", tags=(), when="2026-12-01", **md):
    return name, visible, Memory(id=md.pop("_id", name), namespace=ns, layer=layer, tags=list(tags),
                                 content=content, created_at=f"{when}T10:00:00Z", metadata=md)


def corpus():
    own = {"ownerId": OWNER}
    return [
        # ── (a) the memory of a project she takes part in, in both spellings
        _row("mine-path", True, "Agenda da clinica abre as oito", project="projects/clinica-lumina", **own),
        _row("mine-slug", True, "Agenda da clinica fecha as seis", project="clinica-lumina", **own),
        _row("mine-id-key", True, "Agenda da clinica no sabado", projectId="clinica-lumina", **own),
        _row("mine-turn", True, "Paciente pediu a agenda por mensagem", E, project="projects/clinica-lumina",
             role="user", session="sessao-da-clinica", actorId="bruno", memoryScope="shared", **own),
        _row("mine-capsule", True, "Resultado da agenda da clinica", E, project="clinica-lumina",
             type="synapse_capsule", collection="executions", session="execucao-da-clinica", category="saude", **own),
        # ── (b) no project, written by her
        _row("hers", True, "Prefiro reunioes de manha", E, recordedBy=ANA, role="user", session="minha-sessao", **own),
        _row("hers-old", True, "Anotacao antiga da Ana sobre agenda", U, actorId=ANA, **own),
        _row("hers-null", True, "Anotacao da Ana com projeto nulo", project=None, recordedBy=ANA, **own),
        # ── (c) what the company knows
        _row("company", True, "O escritorio fica na Rua das Flores", category="lugar", dimension="work", **own),
        _row("company-null", True, "O expediente comeca as nove", project=None, role=None, session=None,
             kind=None, collection=None, continuity=None, source=None, **own),
        _row("company-empty", True, "O cafe fica no segundo andar", project="", projectId=None, **own),
        _row("company-plain", True, "A empresa nasceu em 2019"),
        _row("company-decision", True, "Decidimos atender so por agenda", type="decision", memoryKind="decision", **own),
        _row("company-marked", True, "Regra da casa: responder no mesmo dia", recordedBy="chefe", role="user",
             companyKnowledge=True, **own),

        # ── projects of other people
        _row("other-path", False, "SIGILO agenda do contrato", project="projects/fusao-sigilo", category="SIGILO", **own),
        _row("other-slug", False, "SIGILO agenda da fusao", project="fusao-sigilo", dimension="SIGILO", **own),
        _row("other-id-key", False, "SIGILO agenda por id", project_id="fusao-sigilo", **own),
        _row("other-hers", False, "SIGILO escrito por ela, em projeto do qual saiu", project="fusao-sigilo",
             recordedBy=ANA, **own),
        _row("other-marked", False, "SIGILO marcado, mas de um projeto", project="fusao-sigilo", companyKnowledge=True, **own),
        _row("other-both", False, "SIGILO com dois projetos", project="clinica-lumina", projectId="fusao-sigilo", **own),
        _row("other-dot", False, "SIGILO da raiz", project=".", **own),
        _row("other-core", False, "SIGILO do nucleo", project="synapses", **own),
        _row("other-case", False, "SIGILO de grafia diferente", project="Clinica-Lumina ", **own),
        _row("other-list", False, "SIGILO de lista", project=["clinica-lumina"], **own),
        _row("other-number", False, "SIGILO de numero", project=0, **own),
        _row("other-false", False, "SIGILO de falso", project=False, **own),
        # ── work of a project that never said which project
        _row("capsule", False, "SIGILO resultado da execucao", E, type="synapse_capsule", collection="executions",
             session="projeto-SIGILO", title="SIGILO", project=None, **own),
        _row("capsule-bare", False, '{"capsule_id":"c1","task":"SIGILO"}', **own),
        _row("mentor", False, "SIGILO parecer do mentor", type="mentor_review", **own),
        _row("record", False, "SIGILO registro da rodada", E, record=True, title="SIGILO", session="rodada-SIGILO",
             participants=[{"name": "SIGILO"}], **own),
        _row("contribution", False, "SIGILO parte da rodada", E, tags=["contribution"], of_record="r1", **own),
        _row("turn", False, "SIGILO conversa de outra pessoa sobre agenda", E, role="user", session="conversa-SIGILO", **own),
        _row("turn-signed", False, "SIGILO conversa assinada", E, role="assistant", actorId="bruno", **own),
        _row("note-signed", False, "SIGILO nota de outra pessoa", recordedBy="bruno", **own),
        _row("note-stolen", False, "SIGILO nota com autor trocado", recordedBy="bruno", actorId=ANA, **own),
        _row("hypothesis", False, "SIGILO hipotese automatica", _id="hyp::astro::1", kind="hypothesis", continuity="heartbeat", **own),
        _row("insight", False, "SIGILO percepcao de outro agente", ns="__world__", continuity="world-insights",
             visibility="company", agent="neo", **own),
        _row("insight-bare", False, "SIGILO percepcao sem marca", ns="__world__", **own),
        _row("dream", False, "SIGILO fato consolidado no sonho", source="dream-consolidation", collection="knowledge",
             tags=["distilled"], **own),
        _row("inferred", False, "SIGILO ligacao inferida", tags=["inferred"]),
        _row("tool", False, "<tool_call>SIGILO</tool_call>", **own),
        _row("code", False, "Trecho ```SIGILO```", **own),
        _row("unknown-mark", False, "SIGILO com marca desconhecida", papel="x", **own),
        _row("unknown-type", False, "SIGILO de tipo desconhecido", type="lesson", **own),
        _row("marked-text", False, "SIGILO com a marca em texto", companyKnowledge="true", role="user", **own),
        _row("marked-one", False, "SIGILO com a marca em numero", companyKnowledge=1, role="user", **own),
        # ── the machine talking about itself, even inside a project of hers
        _row("signals", False, "Organism signals (janela 10min): SIGILO", E, ns="organismo", source="anima-bus", **own),
        _row("signals-mine", False, "SIGILO sinais do organismo", E, source="anima-bus", project="clinica-lumina", **own),
        _row("self", False, "SIGILO eu", U, _id="self-model::astro::v1", continuity="self-model", **own),
        # ── people: the profile of the owner, their Life, another company, a private conversation
        _row("profile", False, "SIGILO perfil do dono", U, _id="user-profile::astro", tags=["profile"]),
        _row("observation", False, "SIGILO observacao sobre o dono", U, **own),
        _row("life", False, "SIGILO tarefa pessoal", tags=["logica-life", "owner:casa"], source="logica-life",
             origem="logica-life", user_id="casa", session="life", **own),
        _row("foreign", False, "SIGILO de outra empresa", ownerId="outra", project="clinica-lumina"),
        _row("personal", False, "SIGILO conversa particular", E, memoryScope="personal", actorId=ANA, **own),
        _row("partition", False, "SIGILO particao pessoal", E, ns="private-cli-abc-astro", recordedBy=ANA, **own),
        # ── the graph does not say which project an edge came from
        _row("edge", False, "SIGILO trabalha em Fusao", G, tags=["edge"], subject="SIGILO", predicate="works_at",
             object="Fusao", valid_from="2026-01-01T00:00:00Z", confidence=1.0),
        _row("alias", False, "SIGILO apelido", G, tags=["alias"], alias="SIGILO", canonical="Fusao"),
        _row("hidden-place", False, "SIGILO", ns="gaveta-SIGILO", project="fusao-sigilo", **own),
        _row("old-day", False, "SIGILO de um dia so dele", when="2020-02-02", project="fusao-sigilo", **own),
    ]


def rows():
    return [memory for _name, _visible, memory in corpus()]


def visible_ids():
    return {memory.id for _name, visible, memory in corpus() if visible}
