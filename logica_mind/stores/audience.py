"""What a person without the administrator role may read, applied inside the database.

The Mind keeps one corpus for the whole company. An administrator reads all of it; everybody
else reads the memory of the projects they take part in, what they wrote themselves and what
the company knows. The gateway proves who is asking (`Audience`), and every read of that
request goes through `AudienceStore`: the rule runs in SQL BEFORE any LIMIT, count or group,
so a row that is not theirs neither appears nor takes the place of one that is.

The rule is written once, as a small tree (`_rule`). SQLite, Postgres and the Python path are
three readings of that same tree, never three copies of the rule. When in doubt it hides: a
row without a project is shown only when it is plainly knowledge, with no mark of a machine
or of a conversation, or when the Mind module recorded it on purpose for the company.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, replace
from typing import List, Optional, Tuple

from ..types import Memory
from .base import Store, apply_filter, rank
from .privacy import PRIVATE_PREFIX, personal_primary

PROJECT_KEYS = ("project", "projectId", "project_id")
COMPANY_MARK = "companyKnowledge"   # recorded on purpose for everybody, stamped by the gateway
AUTHOR_MARK = "recordedBy"          # who wrote it, resolved by the server and never by the browser
# Drawers every agent reads: the lessons of the company (synapses/company-lessons.js), the signals of
# the machine (synapses/memory-telemetry.js) and the internal ones ("__world__").
_EVERYBODYS_DRAWERS = ("empresa", "organismo")
_NOBODY = "\0"                      # no id of a person has this character

# The machine talking about itself: nobody's knowledge, not even inside a project.
_SIGNAL_TYPES = ("self_model", "self-model", "telemetry", "heartbeat")
# All a plain note of the company carries. Any other key (role, session, source, kind, channel,
# agent...) says a machine or a conversation wrote the row, and then it stays hidden.
_PLAIN_KEYS = ("ownerId", "memoryScope", *PROJECT_KEYS, "type", "category", "dimension", "memoryKind",
               "title", "supersedes", "superseded_belief", "pinned", "snooze_until")
_PLAIN_TYPES = ("fact", "knowledge", "note", "preference", "decision", "decisao", "recorded_decision")
_BLANK = " \t\r\n"


class OutsideAudience(ValueError):
    """A write that would reach a row, or a project, the person does not see."""


class SharedDrawer(OutsideAudience):
    """A write in a drawer that teaches every agent, by somebody who does not administer."""


class IdInUse(OutsideAudience):
    """The id already has a row, visible to them or not."""


@dataclass(frozen=True)
class Audience:
    """Who is reading, as resolved by the server. `projects` holds every accepted spelling. `since`
    says when a project was born, for the spellings of one created with nothing in it: an older row
    with that name was written for another project, that had the name before."""
    owner: str
    actor: str
    projects: Tuple[str, ...] = ()
    since: Tuple[Tuple[str, str], ...] = ()

    def permits(self, memory: Memory) -> bool:
        return _holds(_rule(self), memory)


# ── the rule ─────────────────────────────────────────────────────────────────
def _births(since):
    names = {}
    for name, born in since:
        names.setdefault(born, []).append(name)
    return sorted((born, tuple(group)) for born, group in names.items())


def _rule(audience):
    projects = audience.projects
    no_project = ("and", *[("empty", key) for key in PROJECT_KEYS])
    theirs = ("and", ("or", *[("text", key, projects) for key in PROJECT_KEYS]),
              *[("or", ("empty", key), ("text", key, projects)) for key in PROJECT_KEYS],
              *[("not", ("and", ("before", born), ("or", *[("text", key, names) for key in PROJECT_KEYS])))
                for born, names in _births(audience.since)])
    author = ("or", ("text", AUTHOR_MARK, (audience.actor,)),
              ("and", ("empty", AUTHOR_MARK), ("text", "actorId", (audience.actor,))))
    plain = ("and",
             ("column", "layer", ("semantic",)),
             ("not", ("starts", "namespace", "__")),
             ("not", ("has", "id", "::")),
             ("untagged",),
             ("only", _PLAIN_KEYS),
             ("or", ("empty", "type"), ("text", "type", _PLAIN_TYPES)),
             *[("not", ("starts", "content", mark)) for mark in ("{", "[")],
             *[("not", ("has", "content", mark)) for mark in ("```", "<tool_call>", "DSML")])
    return ("and",
            ("not", ("starts", "namespace", PRIVATE_PREFIX)),
            ("or", ("empty", "memoryScope"), ("text", "memoryScope", ("shared",))),
            ("or", ("empty", "ownerId"), ("text", "ownerId", (audience.owner,))),
            ("not", ("or",
                     ("column", "namespace", ("organismo",)),
                     ("starts", "id", "self-model::"),
                     ("text", "source", ("anima-bus",)),
                     ("text", "continuity", ("self-model",)),
                     ("text", "type", _SIGNAL_TYPES))),
            ("or", theirs,
             ("and", no_project, ("or", author, ("true", COMPANY_MARK), plain))),
            # the text comes last: reading it is what costs, and few rows get this far
            ("not", ("starts", "content", "Organism signals")))


def _column(memory, name):
    return memory.layer.value if name == "layer" else str(getattr(memory, name) or "")


def _holds(node, memory) -> bool:
    """The rule read in Python."""
    kind, args = node[0], node[1:]
    md = memory.metadata or {}
    if not isinstance(md, dict):
        return False
    if kind == "and":
        return all(_holds(item, memory) for item in args)
    if kind == "or":
        return any(_holds(item, memory) for item in args)
    if kind == "not":
        return not _holds(args[0], memory)
    if kind == "empty":     # a missing key, an explicit null and "" say the same thing: nothing
        return md.get(args[0]) is None or md.get(args[0]) == ""
    if kind == "text":
        return isinstance(md.get(args[0]), str) and md[args[0]] in args[1]
    if kind == "true":
        return md.get(args[0]) is True
    if kind == "only":
        return all(value is None or key in args[0] for key, value in md.items())
    if kind == "untagged":
        return not memory.tags
    if kind == "before":    # a row without a date is older than everything
        return (memory.created_at or "") < args[0]
    if kind == "column":
        return _column(memory, args[0]) in args[1]
    if kind == "starts":
        return _column(memory, args[0]).lstrip(_BLANK).startswith(args[1])
    if kind == "has":
        return args[1] in _column(memory, args[0])
    raise ValueError(kind)


def audience_sql(audience: Audience, pg: bool = False):
    """(condition, params): the same rule for a WHERE. Values are always bound; the only names
    written into the text are the constants of this file. Neither LIKE nor "%" is used, so no
    wildcard typed by somebody means anything."""
    params: list = []

    def bind(value):
        params.append(value)
        return "%s" if pg else "?"

    def bind_list(values):
        values = list(values)
        return f"= ANY({bind(values)}::text[])" if pg else f"IN (SELECT value FROM json_each({bind(json.dumps(values))}))"

    md = "metadata" if pg else "COALESCE(metadata,'{}')"

    def sql(node) -> str:
        kind, args = node[0], node[1:]
        if kind in ("and", "or"):
            return "(" + f" {kind.upper()} ".join(sql(item) for item in args) + ")"
        if kind == "not":
            return f"NOT {sql(args[0])}"
        if kind == "empty":
            return (f"(NULLIF({md}->>'{args[0]}','') IS NULL)" if pg else
                    f"(COALESCE(json_type({md},'$.{args[0]}'),'null')='null' OR "
                    f"(json_type({md},'$.{args[0]}')='text' AND json_extract({md},'$.{args[0]}')=''))")
        if kind == "text":
            return (f"COALESCE(jsonb_typeof({md}->'{args[0]}')='string' AND {md}->>'{args[0]}' {bind_list(args[1])}, FALSE)"
                    if pg else
                    f"COALESCE(json_type({md},'$.{args[0]}')='text' AND json_extract({md},'$.{args[0]}') {bind_list(args[1])}, 0)")
        if kind == "true":
            return (f"COALESCE({md}->'{args[0]}'='true'::jsonb, FALSE)" if pg else
                    f"COALESCE(json_type({md},'$.{args[0]}')='true', 0)")
        if kind == "only":
            return (f"(jsonb_strip_nulls(COALESCE({md},'{{}}'::jsonb) - {bind(list(args[0]))}::text[]) = '{{}}'::jsonb)"
                    if pg else
                    f"(NOT EXISTS (SELECT 1 FROM json_each({md}) AS entry WHERE entry.type<>'null' "
                    f"AND entry.key NOT {bind_list(args[0])}))")
        if kind == "untagged":
            return ("(COALESCE(tags,'[]'::jsonb) IN ('[]'::jsonb,'null'::jsonb))" if pg else
                    "(COALESCE(tags,'') IN ('','[]','null'))")
        if kind == "before":    # compared as Python does, whatever language the database speaks
            return f"(COALESCE(created_at,''){' COLLATE ' + chr(34) + 'C' + chr(34) if pg else ''} < {bind(args[0])})"
        if kind == "column":
            return f"({args[0]} {bind_list(args[1])})"
        if kind == "starts":
            left = "left" if pg else "substr"
            position = str(len(args[1])) if pg else f"1,{len(args[1])}"
            return f"({left}(ltrim({args[0]},{bind(_BLANK)}),{position})={bind(args[1])})"
        if kind == "has":
            return f"({'strpos' if pg else 'instr'}({args[0]},{bind(args[1])})>0)"
        raise ValueError(kind)

    condition = sql(_rule(audience))
    # Metadata that is not an object says nothing we can trust: hidden. CASE also keeps the
    # operators away from a value they would fail on.
    if pg:
        return f"CASE WHEN jsonb_typeof(COALESCE(metadata,'{{}}'::jsonb))='object' THEN {condition} ELSE FALSE END", params
    return f"CASE WHEN json_type({md})='object' THEN {condition} ELSE 0 END", params


def reader_of(memory: Memory) -> Optional[Audience]:
    """The person with the least access among those who will read this row, or None when only the
    administrators will. What such a person cannot see does not make the row redundant."""
    md = memory.metadata or {}
    if not md.get("ownerId"):
        return None     # a Mind outside the LogicaOS has no audiences
    projects = tuple({md[key]: None for key in PROJECT_KEYS if isinstance(md.get(key), str) and md[key]})
    for actor in (_NOBODY, md.get(AUTHOR_MARK) or md.get("actorId")):
        if isinstance(actor, str):
            audience = Audience(md["ownerId"], actor, projects)
            if audience.permits(memory):
                return audience
    return None


def is_everybodys_drawer(namespace) -> bool:
    name = str(namespace or "").strip().lower()
    return name in _EVERYBODYS_DRAWERS or name.startswith("__")


# ── the views ────────────────────────────────────────────────────────────────
def _clean(memory: Memory) -> Memory:
    """The note a memory replaced may have belonged to another project: its text is not shown."""
    if "superseded_belief" not in (memory.metadata or {}):
        return memory
    return replace(memory, metadata={k: v for k, v in memory.metadata.items() if k != "superseded_belief"})


def _only_select(sql):
    if not sql.lstrip()[:7].upper().startswith("SELECT"):
        raise OutsideAudience("the audience view only reads")


class _SqliteReader:
    """A connection on which the table `memories` is only what the person may read."""

    def __init__(self, connection, condition, params, hint):
        self._connection, self._params = connection, params
        self._with = (f"WITH memories AS {hint}(SELECT rowid AS rowid, * FROM main.memories "
                      f"WHERE {condition}) ")

    def execute(self, sql, params=()):
        _only_select(sql)
        return self._connection.execute(self._with + sql, [*self._params, *params])


def _sqlite_view(store, audience):
    import sqlite3
    condition, params = audience_sql(audience)
    # Without the hint a table named twice is copied whole before the namespace narrows it.
    hint = "NOT MATERIALIZED " if sqlite3.sqlite_version_info >= (3, 35) else ""
    view = copy.copy(store)
    view._conn = _SqliteReader(store._conn, condition, params, hint)
    view._rconn = _SqliteReader(store._rconn, condition, params, hint)
    return view


def _postgres_view(store, audience):
    from .postgres import _TABELA
    condition, params = audience_sql(audience, pg=True)
    head = f"WITH {_TABELA} AS NOT MATERIALIZED (SELECT * FROM {_TABELA} WHERE {condition}) "
    run = store._q

    def read(sql, values=None, fetch="all"):
        _only_select(sql)
        return run(head + sql, [*params, *(values or [])], fetch)

    view = copy.copy(store)
    view._q = read
    view._pool = None   # whatever does not pass through `_q` has no way to the database
    return view


class _FilteredStore(Store):
    """The same view for a store that has no SQL of its own."""

    def __init__(self, store, audience):
        self._store, self._audience, self.name = store, audience, store.name

    def add(self, memories):
        raise OutsideAudience("the audience view only reads")

    def delete(self, namespace, memory_id):
        raise OutsideAudience("the audience view only reads")

    def all(self, namespace, layers=None, with_embeddings=True):
        return [_clean(m) for m in self._store.all(namespace, layers, with_embeddings=with_embeddings)
                if self._audience.permits(m)]

    def get(self, namespace, memory_id):
        found = self._store.get(namespace, memory_id)
        return _clean(found) if found and self._audience.permits(found) else None

    def namespaces(self):
        return [ns for ns in self._store.namespaces() if self.all(ns, with_embeddings=False)]

    def search(self, namespace, query_embedding, query_text, layers=None, limit=20, metadata_filter=None):
        return rank(apply_filter(self.all(namespace, layers), metadata_filter), query_embedding, query_text, limit)


def audience_view(store, audience):
    """The read side: the canonical store itself, seeing only the rows of `audience`."""
    build = {"sqlite": _sqlite_view, "postgres": _postgres_view}.get(store.name)
    if build is None:
        return _FilteredStore(store, audience)
    view = build(store, audience)
    view._exact = True   # no index or word search picks its best rows before the rule applies
    plain = store._row_to_memory
    view._row_to_memory = lambda *args, **kwargs: _clean(plain(*args, **kwargs))
    return view


# Everything a read may ask of the canonical store beyond the common interface.
_NATIVE_READS = frozenset((
    "bucket_counts", "day", "day_counts", "dimension_counts", "dimensioned", "filter_memories",
    "library", "mentions", "shared_facet_rows", "shared_facets", "tagged",
))


class AudienceStore(Store):
    """Reads what the person may see; writes to the same store, never over a row they do not see.

    Only the canonical store answers: a mirror for people to read (Obsidian) holds the company's
    whole memory and cannot apply the rule. `path` and the like are not exposed on purpose, because
    the files kept beside the database (names of sessions, diary of dreams) have no audience.
    """

    def __init__(self, store, audience: Audience):
        self._raw = store
        self._primary = personal_primary(store)
        self._audience = audience
        self._view = audience_view(self._primary, audience)
        self.name = self._primary.name

    def __getattr__(self, name):
        if name in _NATIVE_READS:
            return getattr(self._view, name)
        raise AttributeError(name)

    def change_token(self, namespace=None):
        return None   # nothing read here is kept for later: it would outlive the permission

    # ---- reads -------------------------------------------------------------
    def search(self, *args, **kwargs):
        found = self._view.search(*args, **kwargs)
        moment = getattr(self._view, "_last_read_at", None)
        if moment is not None:
            self._primary._last_read_at = moment   # the dream still gives way to who is asking
        return found

    def get(self, namespace, memory_id) -> Optional[Memory]:
        return self._view.get(namespace, memory_id)

    def literal_matches(self, namespace, query, limit=20, metadata_filter=None):
        return self._view.literal_matches(namespace, query, limit, metadata_filter)

    def all(self, namespace, layers=None, with_embeddings=True) -> List[Memory]:
        return self._view.all(namespace, layers, with_embeddings=with_embeddings)

    def namespaces(self) -> List[str]:
        return self._view.namespaces()

    def count(self, namespace, layers=None) -> int:
        return self._view.count(namespace, layers)

    def timerange(self, namespace, layers=None):
        return self._view.timerange(namespace, layers)

    def session_stats(self, namespace=None, limit=None, offset=0):
        return self._view.session_stats(namespace, limit, offset)

    def demo_count(self, namespace=None) -> int:
        return self._view.demo_count(namespace)

    def peer_pairs(self, namespace=None):
        return self._view.peer_pairs(namespace)

    def peer_memories(self, namespace, observer, observed):
        return self._view.peer_memories(namespace, observer, observed)

    # ---- writes ------------------------------------------------------------
    @staticmethod
    def _known(store, ids, namespace=None) -> set:
        """Which of these ids `store` has: the canonical store sees them all, the view only its own."""
        ids = list(ids)
        if store.name == "postgres":
            from .postgres import _TABELA
            sql, values = f"SELECT id FROM {_TABELA} WHERE id = ANY(%s)", [ids]
            if namespace is not None:
                sql, values = sql + " AND namespace=%s", [ids, namespace]
            return {row[0] for row in store._q(sql, values)}
        if store.name == "sqlite":
            sql, values = "SELECT id FROM memories WHERE id IN (SELECT value FROM json_each(?))", [json.dumps(ids)]
            if namespace is not None:
                sql, values = sql + " AND namespace=?", [*values, namespace]
            with store._lock:
                return {row[0] for row in store._conn.execute(sql, values).fetchall()}
        names = store.namespaces() if namespace is None else [namespace]
        return {i for ns in names for i in ids if store.get(ns, i) is not None}

    def add(self, memories) -> None:
        """New rows only, signed by the author. An id somebody already uses is refused: the store
        would replace the row behind it, including one this person cannot see."""
        audience = self._audience
        for memory in memories:
            if is_everybodys_drawer(memory.namespace):
                raise SharedDrawer("this drawer is read by every agent")
            md = dict(memory.metadata or {})
            if md.get("ownerId") not in (None, "", audience.owner) or md.get("memoryScope") not in (None, "", "shared"):
                raise OutsideAudience("this memory belongs to another scope")
            if any(md.get(key) not in (None, "", *audience.projects) for key in PROJECT_KEYS):
                raise OutsideAudience("this project is not one of yours")
            md.pop("actorId", None)
            memory.metadata = {**md, "ownerId": audience.owner, AUTHOR_MARK: audience.actor}
        if self._known(self._primary, [m.id for m in memories]):
            raise IdInUse("this memory id is already in use")
        self._raw.add(memories)

    def delete(self, namespace, memory_id) -> bool:
        return bool(self._known(self._view, [memory_id], namespace)) and self._raw.delete(namespace, memory_id)

    def delete_layers(self, namespace, layers=None) -> int:
        raise OutsideAudience("clearing memories is not available here")

    def touch(self, namespace, ids) -> None:
        self._raw.touch(namespace, sorted(self._known(self._view, ids, namespace)))

    def bump_importance(self, namespace, pairs) -> None:
        pairs = list(pairs or [])
        mine = self._known(self._view, [p[0] for p in pairs], namespace)
        self._raw.bump_importance(namespace, [p for p in pairs if p[0] in mine])
