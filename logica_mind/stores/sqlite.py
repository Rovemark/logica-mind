"""SQLite store — the zero-dependency default.

Persistent, single-file, stdlib `sqlite3`. Embeddings are stored as JSON and
ranked in-process (vector cosine when present, lexical overlap otherwise), so it
works whether or not an embedder is configured. For large/shared deployments use
`SupabaseStore` (pgvector) instead.

One `sqlite3.Connection` is shared across threads (the dashboard runs under a
ThreadingHTTPServer — one thread per request). `check_same_thread=False` allows
that, but concurrent statements would still interleave cursors on the single
connection, so every public method runs under `self._lock` (execute AND fetch
together). The lock is an RLock so internal calls (search→_candidates) re-enter
safely.
"""
from __future__ import annotations

import array as _array
import functools
import json
import os
import sqlite3
import sys as _sys
import threading
from typing import List, Optional

from ..types import Memory, MemoryLayer, SearchResult
from .base import Store, rank, apply_filter, _tokset, index_words, NOT, not_filters


# ── Embedding storage: BLOB float32 (stdlib array.array) ──────────────────────
# Antes: TEXT/JSON → json.loads de 5000 embeddings/recall custava ~0.85s. Agora BLOB float32:
# desempacota com array.array (10-20× mais rápido, ~5× menor no disco). LEITURA DUAL — rows antigas
# em JSON continuam lidas sem migração. Little-endian canônico (byteswap em big-endian) = portável.
def _pack_embedding(v):
    if v is None:
        return None
    a = _array.array('f', v)
    if _sys.byteorder != 'little':
        a.byteswap()
    return a.tobytes()


def _unpack_embedding(val):
    if not val:
        return None
    if isinstance(val, (bytes, bytearray)):
        a = _array.array('f')
        a.frombytes(bytes(val))
        if _sys.byteorder != 'little':
            a.byteswap()
        return a.tolist()   # List[float] — mantém o contrato (supabase/postgres json.dumps não quebra)
    try:
        return json.loads(val)   # legado: TEXT JSON
    except Exception:
        return None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id          TEXT PRIMARY KEY,
    namespace   TEXT NOT NULL,
    content     TEXT NOT NULL,
    layer       TEXT NOT NULL,
    embedding   TEXT,
    metadata    TEXT,
    importance  REAL DEFAULT 0.5,
    tags        TEXT,
    source_ids  TEXT,
    created_at  TEXT,
    seq              INTEGER,
    access_count     INTEGER DEFAULT 0,
    last_recalled_at TEXT,
    surprise_score   REAL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_mem_ns_layer ON memories (namespace, layer);
CREATE INDEX IF NOT EXISTS idx_mem_created  ON memories (namespace, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mem_session  ON memories (namespace, json_extract(metadata, '$.session'));
-- partial expression indexes: dimensioned()/tagged() filter on these JSON keys with
-- IS NOT NULL — without them every facet vote was a full namespace scan.
CREATE INDEX IF NOT EXISTS idx_mem_dim     ON memories (namespace, json_extract(metadata, '$.dimension')) WHERE json_extract(metadata, '$.dimension') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mem_channel ON memories (namespace, json_extract(metadata, '$.channel'))   WHERE json_extract(metadata, '$.channel') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mem_project ON memories (namespace, json_extract(metadata, '$.project'))   WHERE json_extract(metadata, '$.project') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mem_squad   ON memories (namespace, json_extract(metadata, '$.squad'))     WHERE json_extract(metadata, '$.squad') IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mem_source  ON memories (namespace, json_extract(metadata, '$.source'))    WHERE json_extract(metadata, '$.source') IS NOT NULL;
"""


def _locked(fn):
    """Serialize a method against the shared connection (execute→fetch as one
    critical section) so concurrent HTTP threads can't interleave cursors."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class SQLiteStore(Store):
    name = "sqlite"

    def __init__(self, path: str = "logica_mind.db", max_candidates: int = 5000,
                 encryption_key: Optional[str] = None):
        self.path = path
        self.max_candidates = max_candidates
        # reentrant so a locked public method can call another helper that locks
        self._lock = threading.RLock()
        self._closed = False
        if path not in (":memory:", "") and os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        # timeout + WAL + busy_timeout: each lifecycle hook is a separate process
        # opening the same shared db; WAL lets readers run during a writer and
        # busy_timeout makes concurrent writers wait-and-retry instead of dropping
        # the captured turn with 'database is locked'.
        if encryption_key:
            # at-rest encryption via SQLCipher (optional: pip install logica-mind[sqlcipher]).
            # Same dbapi as sqlite3; PRAGMA key must run before any other statement.
            try:
                import sqlcipher3 as _drv                      # type: ignore
            except ImportError as e:  # pragma: no cover
                raise RuntimeError(
                    "encryption_key set but sqlcipher3 is not installed. "
                    "Run: pip install logica-mind[sqlcipher]") from e
            self._conn = _drv.connect(path, check_same_thread=False, timeout=30)
            self._conn.row_factory = _drv.Row
            self._conn.execute("PRAGMA key = '%s'" % encryption_key.replace("'", "''"))
        else:
            self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
            self._conn.row_factory = sqlite3.Row
        if path not in (":memory:", ""):
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            # Durabilidade real contra queda de energia: FULL faz fsync do WAL a cada commit
            # (NORMAL só no checkpoint → corrompeu no apagão de 19/06). fullfsync=ON força o
            # F_FULLFSYNC do macOS (APFS/HFS mentem no fsync() comum, não vão ao disco físico).
            self._conn.execute("PRAGMA fullfsync=ON")
            self._conn.execute("PRAGMA synchronous=FULL")
        if path not in (":memory:", ""):
            # Planner com estatísticas: sem sqlite_stat1 ele escolhia idx_mem_created
            # e varria 53k linhas pra devolver 7.4k (medido: 1.795ms → 44,7ms com
            # ANALYZE). Roda uma vez no boot; optimize mantém depois.
            try:
                self._conn.execute("ANALYZE")
                self._conn.execute("PRAGMA optimize")
            except sqlite3.OperationalError:
                pass
            self._conn.execute("PRAGMA cache_size=-64000")   # 64MB de page cache
            self._conn.execute("PRAGMA mmap_size=268435456")  # 256MB mmap — leitura sem syscall
        self._conn.executescript(_SCHEMA)
        # migrate pre-seq databases (CREATE TABLE IF NOT EXISTS won't add columns)
        for col, defn in [
            ("seq", "INTEGER"),
            ("last_recalled_at", "TEXT"),
            ("surprise_score", "REAL DEFAULT 0.0"),
        ]:
            try:
                self._conn.execute(f"ALTER TABLE memories ADD COLUMN {col} {defn}")
            except sqlite3.OperationalError:
                pass  # column already present
        self._conn.commit()

        # ── FTS5: pré-filtro LEXICAL sobre o corpus INTEIRO ──────────────────────────────────────
        # O _candidates só pega os max_candidates MAIS RECENTES (ORDER BY created_at DESC LIMIT). Num
        # store grande (astro=45k) isso deixa a memória ANTIGA invisível ao rank semântico. A FTS5
        # (external-content, mantida por triggers) devolve candidatos por keyword de TODO o histórico.
        # Capability-detected: sqlite sem FTS5 → self._fts=False → degrada pro comportamento de janela.
        # Triggers cobrem o INSERT OR REPLACE da captura (DELETE+INSERT) — testado: captura não quebra.
        self._fts = False
        self._fts_limit = 3000
        try:
            # DROP+CREATE os triggers (não IF NOT EXISTS): o au tem que ser `AFTER UPDATE OF content` —
            # senão touch()/bump_importance/set_embeddings (UPDATE de access_count/importance/embedding,
            # que NÃO mudam content) re-indexavam o content no FTS a cada recall/reforço = CPU à toa.
            # A tabela memories_fts é preservada (só recria triggers). O INSERT OR REPLACE do add() é
            # DELETE+INSERT → coberto por ai/ad; o au só pega UPDATE direto de content (raro).
            self._conn.executescript(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                "USING fts5(content, content='memories', content_rowid='rowid');\n"
                "DROP TRIGGER IF EXISTS memories_ai;\n"
                "DROP TRIGGER IF EXISTS memories_ad;\n"
                "DROP TRIGGER IF EXISTS memories_au;\n"
                "CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN\n"
                "  INSERT INTO memories_fts(rowid, content) VALUES (new.rowid, new.content);\nEND;\n"
                "CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN\n"
                "  INSERT INTO memories_fts(memories_fts, rowid, content) VALUES('delete', old.rowid, old.content);\nEND;\n"
                "CREATE TRIGGER memories_au AFTER UPDATE OF content ON memories BEGIN\n"
                "  INSERT INTO memories_fts(memories_fts, rowid, content) VALUES('delete', old.rowid, old.content);\n"
                "  INSERT INTO memories_fts(rowid, content) VALUES (new.rowid, new.content);\nEND;")
            # backfill 1× (marcado): rows anteriores à FTS não estão indexadas; os triggers cuidam do resto.
            # NÃO usar count(*) FROM memories_fts como guarda — em external-content isso conta a tabela
            # EXTERNA (memories), NUNCA o índice → o rebuild nunca dispararia (índice ficaria vazio). Marca própria.
            self._conn.execute("CREATE TABLE IF NOT EXISTS _lm_fts_built (v INTEGER)")
            if not self._conn.execute("SELECT count(*) FROM _lm_fts_built").fetchone()[0]:
                self._conn.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
                self._conn.execute("INSERT INTO _lm_fts_built VALUES (1)")
            self._conn.commit()
            self._fts = True
        except sqlite3.OperationalError:
            self._fts = False   # FTS5 não compilado nesta build do sqlite → janela-only (degrada gracioso)

        # Conexão de LEITURA dedicada: reads (recall/search) NÃO podem esperar o lock de ESCRITA — o
        # dream cycle / captura escrevem em lotes longos segurando o RLock e o recall travava dezenas
        # de segundos. WAL já permite ler durante escrita no nível SQLite; aqui damos aos reads uma
        # conexão própria + lock próprio (uma conexão sqlite3 não é usável por 2 threads ao mesmo
        # tempo). Só no caso arquivo+sem-cripto; :memory: (db por-conexão) e SQLCipher reusam a principal.
        if path not in (":memory:", "") and not encryption_key:
            self._rlock = threading.Lock()
            self._rconn = sqlite3.connect(path, check_same_thread=False, timeout=30)
            self._rconn.row_factory = sqlite3.Row
            self._rconn.execute("PRAGMA busy_timeout=30000")
            self._rconn.execute("PRAGMA query_only=ON")   # read-only defensivo
        else:
            self._rlock = self._lock
            self._rconn = self._conn
        # SQLite's built-in LIKE/LOWER only fold ASCII; identifiers and phrases
        # in the Portuguese UI need the same Unicode lower() as the fallback.
        self._rconn.create_function("logica_literal_match", 2,
            lambda content, query: int(str(query).lower() in str(content or "").lower()),
            deterministic=True)

    # ---- (de)serialization -------------------------------------------------
    @staticmethod
    def _row_to_memory(row: sqlite3.Row, with_embeddings: bool = True) -> Memory:
        keys = row.keys()
        m = Memory(
            id=row["id"],
            namespace=row["namespace"],
            content=row["content"],
            layer=MemoryLayer(row["layer"]),
            embedding=(_unpack_embedding(row["embedding"]) if with_embeddings and "embedding" in keys and row["embedding"] else None),
            metadata=json.loads(row["metadata"]) if row["metadata"] else {},
            importance=row["importance"] if row["importance"] is not None else 0.5,
            tags=json.loads(row["tags"]) if row["tags"] else [],
            source_ids=json.loads(row["source_ids"]) if row["source_ids"] else [],
            created_at=row["created_at"],
            access_count=row["access_count"] or 0,
            last_recalled_at=row["last_recalled_at"] if "last_recalled_at" in keys else None,
            surprise_score=float(row["surprise_score"] or 0.0) if "surprise_score" in keys else 0.0,
        )
        sq = row["seq"] if "seq" in keys else None
        if sq is not None:
            m.seq = sq
        return m

    # ---- Store API ---------------------------------------------------------
    @_locked
    def add(self, memories: List[Memory]) -> None:
        rows = [
            (
                m.id, m.namespace, m.content, m.layer.value,
                _pack_embedding(m.embedding),
                json.dumps(m.metadata), m.importance,
                json.dumps(m.tags), json.dumps(m.source_ids),
                m.created_at, getattr(m, "seq", None), m.access_count,
                getattr(m, "last_recalled_at", None),
                getattr(m, "surprise_score", 0.0),
            )
            for m in memories
        ]
        self._conn.executemany(
            "INSERT OR REPLACE INTO memories "
            "(id, namespace, content, layer, embedding, metadata, importance, "
            " tags, source_ids, created_at, seq, access_count, "
            " last_recalled_at, surprise_score) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        self._conn.commit()

    def _candidates(self, namespace: str, layers: Optional[List[MemoryLayer]],
                    metadata_filter: Optional[dict] = None,
                    with_embeddings: bool = True, query_text: str = None) -> List[Memory]:
        where = "namespace = ?"
        wparams: list = [namespace]
        if layers:
            placeholders = ",".join("?" for _ in layers)
            where += f" AND layer IN ({placeholders})"
            wparams += [l.value for l in layers]
        # push metadata filter into SQL so it applies BEFORE the LIMIT window —
        # otherwise an older session's rows could fall outside the newest N
        if metadata_filter:
            for k, v in metadata_filter.items():
                if k.startswith("$"):   # operators ($not): apply_filter in search() applies them
                    continue
                # a None in the filter finds the key absent or null, as matches_filter does
                choices = list(v) if isinstance(v, (list, tuple, set)) else [v]
                if not choices:
                    where += " AND 0"
                    continue
                where += " AND (" + " OR ".join("json_extract(metadata, '$.' || ?) " + ("IS NULL" if c is None else "= ?")
                                                for c in choices) + ")"
                for choice in choices:
                    wparams += [k] if choice is None else [k, choice]
        # seq (persisted, process-monotonic) then rowid break created_at ties by true insertion order.
        recency = (f"SELECT rowid FROM memories WHERE {where} "
                   "ORDER BY created_at DESC, seq DESC, rowid DESC LIMIT ?")
        # FTS: além da janela de recência, inclui os matches LEXICAIS do corpus INTEIRO (memória antiga
        # com keyword casada). O rank() semântico decide por cima; a FTS só BROADENS o pool de candidatos.
        toks = index_words(query_text) if query_text else []
        if self._fts and toks:
            match = " OR ".join('"' + t + '"' + ("" if len(t) < 4 else "*") for t in toks)   # quoted tokens, by beginning
            inside = f" AND rowid IN (SELECT rowid FROM memories WHERE {where})" if self._exact else ""
            sql = (f"SELECT * FROM memories WHERE {where} AND (rowid IN ({recency}) "
                   f"OR rowid IN (SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?{inside} ORDER BY rank LIMIT ?))")
            params = (wparams + wparams + [self.max_candidates, match] + (wparams if self._exact else [])
                      + [self._fts_limit])
        else:
            sql = f"SELECT * FROM memories WHERE {where} ORDER BY created_at DESC, seq DESC, rowid DESC LIMIT ?"
            params = wparams + [self.max_candidates]
        cur = self._rconn.execute(sql, params)   # conexão de LEITURA (chamado só pelo search, sob _rlock)
        return [self._row_to_memory(r, with_embeddings) for r in cur.fetchall()]

    def search(self, namespace, query_embedding, query_text, layers=None, limit=20, metadata_filter=None) -> List[SearchResult]:
        # SEM @_locked de propósito: a LEITURA roda na conexão dedicada (_rconn/_rlock), não no lock de
        # ESCRITA — assim o recall NÃO trava atrás do dream cycle/captura (que seguram o RLock de escrita).
        # SQL already scoped by metadata_filter; apply_filter is a cheap safety net.
        import time as _t
        self._last_read_at = _t.monotonic()   # backpressure: o dream cede quando há conversa/recall ativo
        with self._rlock:
            cands = apply_filter(self._candidates(namespace, layers, metadata_filter, query_text=query_text), metadata_filter)
        return rank(cands, query_embedding, query_text, limit)

    def literal_matches(self, namespace, query, limit=20, metadata_filter=None):
        query = str(query or "").strip()
        if not query:
            return []
        params = [namespace, query]
        def clause(filters):
            parts = []
            for key, value in (filters or {}).items():
                if key == NOT:
                    parts.extend("NOT (" + clause(f) + ")" for f in not_filters(value))
                    continue
                values = list(value) if isinstance(value, (list, tuple, set)) else [value]
                if not values:
                    parts.append("0")
                    continue
                choices = []
                for item in values:
                    if not isinstance(item, (str, int, float, bool, type(None))):
                        raise ValueError("literal lookup metadata must be scalar")
                    choices.append("json_extract(metadata, '$.' || ?) IS ?")
                    params.extend([key, item])
                parts.append("(" + " OR ".join(choices) + ")")
            return " AND ".join(parts) or "1"
        where = clause(metadata_filter)
        cols = ("id, namespace, content, layer, NULL AS embedding, metadata, importance, "
                "tags, source_ids, created_at, seq, access_count, last_recalled_at, surprise_score")
        sql = (f"SELECT {cols} FROM memories WHERE namespace=? AND logica_literal_match(content, ?) "
               "AND NOT EXISTS (SELECT 1 FROM json_each(tags) WHERE value='alias') "
               f"AND ({where}) ORDER BY created_at DESC, seq DESC, rowid DESC LIMIT ?")
        params.append(max(1, min(50, int(limit))))
        with self._rlock:
            return [self._row_to_memory(row, False)
                    for row in self._rconn.execute(sql, params).fetchall()]

    @_locked
    def get(self, namespace: str, memory_id: str) -> Optional[Memory]:
        cur = self._conn.execute(
            "SELECT * FROM memories WHERE namespace = ? AND id = ?", (namespace, memory_id)
        )
        row = cur.fetchone()
        return self._row_to_memory(row) if row else None

    @_locked
    def delete(self, namespace: str, memory_id: str) -> bool:
        cur = self._conn.execute(
            "DELETE FROM memories WHERE namespace = ? AND id = ?", (namespace, memory_id)
        )
        self._conn.commit()
        return cur.rowcount > 0

    @_locked
    def timerange(self, namespace: str, layers=None):
        sql = "SELECT MIN(created_at) AS lo, MAX(created_at) AS hi FROM memories WHERE namespace = ?"
        params: list = [namespace]
        if layers:
            placeholders = ",".join("?" for _ in layers)
            sql += f" AND layer IN ({placeholders})"
            params += [l.value for l in layers]
        row = self._conn.execute(sql, params).fetchone()
        return (row["lo"], row["hi"]) if row else (None, None)

    @_locked
    def delete_layers(self, namespace: str, layers=None) -> int:
        sql = "DELETE FROM memories WHERE namespace = ?"
        params: list = [namespace]
        if layers:
            placeholders = ",".join("?" for _ in layers)
            sql += f" AND layer IN ({placeholders})"
            params += [l.value for l in layers]
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur.rowcount

    def all(self, namespace, layers=None, with_embeddings=True) -> List[Memory]:
        # with_embeddings=False skips parsing the 384-float vector per row — a big
        # win for enumeration/aggregation endpoints (sessions, dimensions, analytics)
        # that only read content/metadata, never similarity.
        #
        # ENUMERATION IS UNCAPPED on purpose: all() feeds the graph (edges), the
        # exporter and aggregations — the max_candidates window belongs to SEARCH
        # ranking only. With the cap, a namespace holding more graph rows than the
        # window silently DROPPED its oldest edges from the graph/dimensions/
        # co-mentions (seen live: 7,471 edges, 2,471 invisible).
        #
        # LÊ PELA CONEXÃO DE LEITURA (_rconn), não pelo lock dos writers. Era
        # @_locked na MESMA RLock do add()/dream — um ciclo de dream de dezenas de
        # segundos serializava o graph_viz ATRÁS dele, e era o maior pedaço do
        # multiplicador que transformava um cálculo de ~6s em 162s medidos. WAL
        # garante leitor consistente durante escrita; search() já usava _rconn.
        #
        # E quando with_embeddings=False, o blob de ~1.5KB/linha nem SAI DO DISCO
        # (antes só se pulava o parse — o I/O era pago do mesmo jeito).
        cols = ("*" if with_embeddings
                else "id, namespace, content, layer, NULL AS embedding, metadata, importance, "
                     "tags, source_ids, created_at, seq, access_count, last_recalled_at, surprise_score")
        sql = f"SELECT {cols} FROM memories WHERE namespace = ?"
        params: list = [namespace]
        if layers:
            placeholders = ",".join("?" for _ in layers)
            sql += f" AND layer IN ({placeholders})"
            params += [l.value for l in layers]
        sql += " ORDER BY created_at DESC, seq DESC, rowid DESC"
        with self._rlock:
            rows = self._rconn.execute(sql, params).fetchall()
        return [self._row_to_memory(r, with_embeddings) for r in rows]

    def demo_count(self, namespace=None):
        scope = "namespace=?" if namespace is not None else "namespace NOT LIKE 'private-cli-%' AND COALESCE(json_extract(metadata,'$.memoryScope'),'shared')<>'personal'"
        with self._rlock:
            return int(self._rconn.execute(f"SELECT COUNT(*) FROM memories WHERE {scope} "
                "AND (json_extract(metadata,'$.demo')=1 OR EXISTS (SELECT 1 FROM json_each(tags) WHERE value='demo'))",
                (namespace,) if namespace is not None else ()).fetchone()[0])

    def peer_pairs(self, namespace=None):
        scope = "namespace=?" if namespace is not None else "namespace NOT LIKE 'private-cli-%' AND COALESCE(json_extract(metadata,'$.memoryScope'),'shared')<>'personal'"
        with self._rlock:
            rows = self._rconn.execute("SELECT namespace,json_extract(metadata,'$.observer'),json_extract(metadata,'$.observed'),COUNT(*) "
                f"FROM memories WHERE {scope} AND layer='user' AND COALESCE(json_extract(metadata,'$.observer'),'')<>'' "
                "AND COALESCE(json_extract(metadata,'$.observed'),'')<>'' GROUP BY 1,2,3", (namespace,) if namespace is not None else ()).fetchall()
        return [{"namespace": ns, "observer": a, "observed": b, "count": n} for ns, a, b, n in rows]

    def peer_memories(self, namespace, observer, observed):
        with self._rlock:
            rows = self._rconn.execute("SELECT id,namespace,content,layer,NULL AS embedding,metadata,importance,tags,source_ids,created_at,seq,access_count,last_recalled_at,surprise_score "
                "FROM memories WHERE namespace=? AND layer='user' AND json_extract(metadata,'$.observer')=? "
                "AND json_extract(metadata,'$.observed')=?", (namespace, observer, observed)).fetchall()
        return [self._row_to_memory(r, False) for r in rows]

    @_locked
    def namespaces(self) -> List[str]:
        cur = self._conn.execute("SELECT DISTINCT namespace FROM memories ORDER BY namespace")
        return [r["namespace"] for r in cur.fetchall()]

    @_locked
    def session_stats(self, namespace: Optional[str] = None,
                      limit: Optional[int] = None, offset: int = 0) -> List[dict]:
        """Per-session rollup computed IN SQL — the sessions endpoint must never load
        the whole store into Python just to GROUP BY session (tens of thousands of
        rows × every namespace stalled the process and tripped the health-probe restart
        loop). Uses the (namespace, $.session) index. Same shape as the base fallback."""
        # window functions need SQLite ≥ 3.25; older engines take the portable path
        try:
            if tuple(int(x) for x in sqlite3.sqlite_version.split(".")[:2]) < (3, 25):
                return Store.session_stats(self, namespace, limit, offset)
        except Exception:
            return Store.session_stats(self, namespace, limit, offset)
        nsclause = "AND namespace = ?" if namespace is not None else ""
        ns_params: list = [namespace] if namespace is not None else []
        # one pass: COUNT/first/last per session + the EARLIEST row's content & source
        sql = (
            "SELECT namespace, sid, cnt, first_at, last_at, first_content, first_source FROM ("
            "  SELECT namespace,"
            "         json_extract(metadata,'$.session') AS sid,"
            "         content AS first_content,"
            "         json_extract(metadata,'$.source') AS first_source,"
            "         COUNT(*)        OVER w AS cnt,"
            "         MIN(created_at) OVER w AS first_at,"
            "         MAX(created_at) OVER w AS last_at,"
            "         ROW_NUMBER()    OVER (PARTITION BY namespace, json_extract(metadata,'$.session')"
            "                               ORDER BY created_at ASC, seq ASC, rowid ASC) AS rn"
            "  FROM memories"
            f"  WHERE json_extract(metadata,'$.session') IS NOT NULL {nsclause}"
            "  WINDOW w AS (PARTITION BY namespace, json_extract(metadata,'$.session'))"
            ") WHERE rn = 1 ORDER BY last_at DESC"
        )
        params = list(ns_params)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params += [int(limit), int(offset)]
        out: List[dict] = []
        index: dict = {}
        for r in self._conn.execute(sql, params).fetchall():
            e = {"id": r["sid"], "namespace": r["namespace"], "count": r["cnt"],
                 "first": r["first_at"], "last": r["last_at"],
                 "first_content": ((r["first_content"] or "").strip()[:60]) or None,
                 "source": r["first_source"], "record": None}
            out.append(e)
            index[(r["namespace"], r["sid"])] = e
        # attach the most-recent structured session record (rare rows) to the page
        if out:
            rec_sql = ("SELECT namespace, json_extract(metadata,'$.session') sid, metadata "
                       "FROM memories WHERE json_extract(metadata,'$.record') IS NOT NULL "
                       f"{nsclause} ORDER BY created_at ASC")
            for rr in self._conn.execute(rec_sql, ns_params).fetchall():
                e = index.get((rr["namespace"], rr["sid"]))
                if not e:
                    continue
                try:
                    md = json.loads(rr["metadata"] or "{}")
                except Exception:
                    md = {}
                e["record"] = {"title": md.get("title"), "status": md.get("status"),
                               "participants": md.get("participants") or [],
                               "metrics": md.get("metrics") or {}, "links": md.get("links") or {}}
        return out

    @_locked
    def set_embeddings(self, namespace: str, pairs) -> int:
        """Bulk-replace embeddings: pairs = [(memory_id, embedding), …]. Fuel for
        reembed() — the dimension migration when the embedder changes."""
        rows = [(_pack_embedding(v), namespace, mid) for mid, v in pairs]
        self._conn.executemany(
            "UPDATE memories SET embedding = ? WHERE namespace = ? AND id = ?", rows)
        self._conn.commit()
        return len(rows)

    def migrate_embeddings_to_blob(self, batch: int = 2000) -> int:
        """Migra embeddings TEXT/JSON legados → BLOB float32 (o formato atual). Resumível (cursor por
        rowid, pula corrompido), com lock POR LOTE (não bloqueia captura/dream pela migração inteira).
        A leitura dual já faz o sistema rodar sem isto — é ganho de disco (~5×) + parse (~8×) pras rows
        históricas. Rode via CLI numa janela quieta, com backup antes. Retorna o nº de rows migradas."""
        import json as _json
        import time as _time
        migrated = 0
        last = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT rowid, embedding FROM memories WHERE rowid > ? "
                    "AND embedding LIKE '[%' ORDER BY rowid LIMIT ?",
                    (last, batch)).fetchall()
                if not rows:
                    return migrated
                ups = []
                for rowid, txt in rows:
                    last = rowid
                    try:
                        v = _json.loads(txt)
                        if isinstance(v, list) and v:
                            ups.append((_pack_embedding(v), rowid))
                    except Exception:
                        pass   # corrompido → deixa como está; o cursor avança (sem loop)
                if ups:
                    self._conn.executemany(
                        "UPDATE memories SET embedding = ? WHERE rowid = ?", ups)
                    self._conn.commit()
                    migrated += len(ups)
            _time.sleep(0.01)   # cede o lock entre lotes pra captura/dream

    @_locked
    def change_token(self, namespace=None) -> str:
        """Cheap token that changes whenever the (namespace's) data changes — fuels
        read-side caches (graph_viz). COUNT catches deletes, MAX(rowid) catches
        inserts; in-place UPDATEs of old rows are rare enough that the dream cycle's
        rewrite pattern (insert+invalidate) still flips the token."""
        # O(1): data_version vira a cada COMMIT de escrita (pega insert/update/
        # delete), MAX(rowid) via índice pega o ponteiro de inserção. O COUNT(*)
        # antigo era um scan de ~81k linhas A CADA request — até nos cache hits.
        if namespace:
            r = self._conn.execute(
                "SELECT COALESCE(MAX(rowid),0) AS m, COUNT(*) AS n FROM memories WHERE namespace = ? ",
                (namespace,)).fetchone()
            return f"{r['n']}:{r['m']}"
        dv = self._conn.execute("PRAGMA data_version").fetchone()[0]
        m = self._conn.execute("SELECT COALESCE(MAX(rowid),0) FROM memories").fetchone()[0]
        return f"{dv}:{m}"

    @_locked
    def touch(self, namespace: str, ids: List[str]) -> None:
        if not ids:
            return
        import datetime as _dt
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        placeholders = ",".join("?" for _ in ids)
        # UPDATE existing rows only — never INSERT; also set last_recalled_at
        self._conn.execute(
            f"UPDATE memories SET access_count = access_count + 1, last_recalled_at = ? "
            f"WHERE namespace = ? AND id IN ({placeholders})",
            [now, namespace, *ids],
        )
        self._conn.commit()

    @_locked
    def bump_importance(self, namespace: str, pairs) -> None:
        """UPDATE-only da importância (NÃO toca embedding). Pro dream reforçar sem carregar/reescrever
        os vetores — o add() gravaria embedding=NULL quando None (= data-loss). Espelha touch()."""
        if not pairs:
            return
        self._conn.executemany(
            "UPDATE memories SET importance = ? WHERE namespace = ? AND id = ?",
            [(float(imp), namespace, mid) for (mid, imp) in pairs],
        )
        self._conn.commit()

    @_locked
    def count(self, namespace, layers=None) -> int:
        sql = "SELECT COUNT(*) AS n FROM memories WHERE namespace = ?"
        params: list = [namespace]
        if layers:
            placeholders = ",".join("?" for _ in layers)
            sql += f" AND layer IN ({placeholders})"
            params += [l.value for l in layers]
        return self._conn.execute(sql, params).fetchone()["n"]

    @_locked
    def bucket_counts(self):
        """All per-namespace, per-layer counts in ONE SQL query — no row/embedding
        materialization. Powers the sidebar + stats without loading thousands of
        Memory objects. Returns {namespace: {layer: n}}."""
        out: dict = {}
        for r in self._conn.execute(
                "SELECT namespace, layer, COUNT(*) AS n FROM memories GROUP BY namespace, layer"):
            out.setdefault(r["namespace"], {})[r["layer"]] = r["n"]
        return out

    @_locked
    def day_counts(self, namespace=None, exclude_layers=None):
        """Per-day, per-layer counts in ONE SQL query — powers the calendar heatmap
        without materializing rows. namespace None = every namespace; exclude_layers
        drops layers (e.g. 'graph') from the buckets. Returns {day: {total, <layer>}}."""
        sql = "SELECT substr(created_at,1,10) AS d, layer, COUNT(*) AS n FROM memories WHERE created_at <> ''"
        params: list = []
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        if exclude_layers:
            ph = ",".join("?" for _ in exclude_layers)
            sql += f" AND layer NOT IN ({ph})"
            params += list(exclude_layers)
        sql += " GROUP BY d, layer"
        out: dict = {}
        for r in self._conn.execute(sql, params):
            e = out.setdefault(r["d"], {"total": 0, "episodic": 0, "semantic": 0, "graph": 0, "user": 0})
            e[r["layer"]] = e.get(r["layer"], 0) + r["n"]
            e["total"] += r["n"]
        return out

    @_locked
    def day(self, namespace=None, date=None, layers=None, with_embeddings=False):
        """Every memory created on a given UTC day (YYYY-MM-DD) — date filter is in
        SQL (substr(created_at,1,10)=?) so it is NOT capped by the _candidates 5000
        window. namespace=None scans GLOBALLY across all namespaces (__all__ view)."""
        sql = "SELECT * FROM memories WHERE substr(created_at,1,10) = ?"
        params: list = [date]
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        if layers:
            ph = ",".join("?" for _ in layers)
            sql += f" AND layer IN ({ph})"
            params += [l.value for l in layers]
        sql += " ORDER BY created_at DESC, seq DESC, rowid DESC"
        cur = self._conn.execute(sql, params)
        return [self._row_to_memory(r, with_embeddings) for r in cur.fetchall()]

    @_locked
    def dimension_counts(self, namespace=None):
        """({dimension: {count, cats:{category:count}}}, uncategorized) aggregated in
        SQL — NOT capped by the 5000 _candidates window (store.all() missed most of
        the categorized corpus, so the Profile grid read near-empty)."""
        where = ""
        params: list = []
        if namespace:
            where = " WHERE namespace = ?"
            params.append(namespace)
        sql = ("SELECT json_extract(metadata,'$.dimension') d, "
               "json_extract(metadata,'$.category') c, count(*) n FROM memories"
               + where + " GROUP BY d, c")
        agg: dict = {}
        uncategorized = 0
        for d, c, n in self._conn.execute(sql, params).fetchall():
            if not d:
                uncategorized += n
                continue
            e = agg.setdefault(d, {"count": 0, "cats": {}})
            e["count"] += n
            if c:
                e["cats"][c] = e["cats"].get(c, 0) + n
        return agg, uncategorized

    def dimensioned(self, namespace=None):
        """[(content, dimension)] for every categorized (non-edge) memory — SQL,
        uncapped — so entity→dimension mapping sees the whole corpus."""
        sql = ("SELECT content, json_extract(metadata,'$.dimension') d FROM memories "
               "WHERE json_extract(metadata,'$.dimension') IS NOT NULL "
               "AND (tags IS NULL OR (tags NOT LIKE '%\"edge\"%' AND tags NOT LIKE '%\"alias\"%'))")
        params: list = []
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        # conexão de leitura: alimenta agregados do grafo; não pode esperar o dream
        with self._rlock:
            rows = self._rconn.execute(sql, params).fetchall()
        return [(c, d) for c, d in rows if c and d]

    def filter_memories(self, namespace=None, layers=None, dimension=None, category=None,
                        session=None, limit=200, offset=0, with_embeddings=False,
                        metadata_filter=None):
        """Memories filtered by metadata (dimension / category / session) in SQL —
        newest first, NOT capped by the 5000 candidate window (so clicking a
        dimension on the Profile finds its older categorized memories, not [])."""
        sql = "SELECT * FROM memories WHERE 1=1"
        params: list = []
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        if layers:
            ph = ",".join("?" for _ in layers)
            sql += f" AND layer IN ({ph})"
            params += [l.value for l in layers]
        if dimension:
            sql += " AND json_extract(metadata,'$.dimension') = ?"
            params.append(dimension)
        if category:
            sql += " AND json_extract(metadata,'$.category') = ?"
            params.append(category)
        if session:
            sql += " AND json_extract(metadata,'$.session') = ?"
            params.append(session)
        for key, value in (metadata_filter or {}).items():
            # Values remain bound. Privacy filters must run BEFORE LIMIT/OFFSET
            # or a neighboring actor's newest rows can starve this page.
            if key == "$not":
                conditions = value if isinstance(value, list) else [value]
                for condition in conditions:
                    if condition == {"memoryScope": "personal"}:
                        sql += " AND COALESCE(json_extract(metadata,'$.memoryScope'),'shared') <> ?"
                        params.append("personal")
                continue
            if key not in ("ownerId", "project", "actorId", "memoryScope"):
                continue
            sql += f" AND json_extract(metadata,'$.{key}') " + ("IS NULL" if value is None else "= ?")
            if value is not None:
                params.append(value)
        sql += " ORDER BY created_at DESC, seq DESC, rowid DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        # The read connection, as all(): neither waits for the dream nor shares a statement with
        # another thread, which would answer one person with the parameters of somebody else.
        with self._rlock:
            rows = self._rconn.execute(sql, params).fetchall()
        return [self._row_to_memory(r, with_embeddings) for r in rows]

    @_locked
    def library(self, **options):
        from ..library import library_queries, COLLECTIONS
        counts_sql, page_sql = library_queries('memories', '*', **options)
        counts = dict.fromkeys(COLLECTIONS, 0)
        counts.update(dict(self._conn.execute(*counts_sql).fetchall()))
        rows = [self._row_to_memory(r, False) for r in self._conn.execute(*page_sql).fetchall()]
        return counts, rows

    def shared_facet_rows(self):
        from ..library import shared_prose_where
        with self._rlock:
            rows = self._rconn.execute(
                "SELECT content,metadata FROM memories WHERE " + shared_prose_where() +
                " AND (json_extract(metadata,'$.channel') IS NOT NULL OR json_extract(metadata,'$.source') IS NOT NULL"
                " OR json_extract(metadata,'$.project') IS NOT NULL OR json_extract(metadata,'$.squad') IS NOT NULL)"
                " AND NOT EXISTS (SELECT 1 FROM json_each(tags) WHERE value IN ('alias','edge'))").fetchall()
        return [(r[0], json.loads(r[1] or '{}')) for r in rows]

    def shared_facets(self, key):
        if key not in ("channel", "source", "project", "squad", "dimension"):
            return []
        with self._rlock:
            rows = self._rconn.execute(
                f"SELECT content,json_extract(metadata,'$.{key}') FROM memories "
                "WHERE namespace NOT LIKE 'private-cli-%' "
                "AND COALESCE(json_extract(metadata,'$.memoryScope'),'shared') <> 'personal' "
                f"AND json_extract(metadata,'$.{key}') IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM json_each(tags) WHERE value IN ('alias','edge'))").fetchall()
        return [(r[0], r[1]) for r in rows if r[0] and r[1]]

    @_locked
    def mentions(self, namespace, name, limit=0, with_embeddings=False):
        """Candidate memories that may mention `name` — a fast SQL LIKE pre-filter so
        the entity-detail/hover path (/api/node) doesn't load+tokenise the WHOLE
        namespace (O(N) per hover). Returns a SUPERSET: every token of the name appears
        as a substring in content, OR the raw name appears in the metadata JSON (graph
        subject/object). The caller still runs the precise token match on this small
        set, so correctness is unchanged. namespace=None searches GLOBALLY (__all__)."""
        if not name or not name.strip():
            return []
        toks = list(_tokset(name)) or [name.strip().lower()]
        sql = "SELECT * FROM memories WHERE 1=1"
        params: list = []
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        token_clause = " AND ".join("content LIKE ?" for _ in toks)
        sql += f" AND (({token_clause}) OR metadata LIKE ?)"
        params += [f"%{t}%" for t in toks]
        params.append(f"%{name}%")
        sql += " ORDER BY created_at DESC, seq DESC, rowid DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        cur = self._conn.execute(sql, params)
        return [self._row_to_memory(r, with_embeddings) for r in cur.fetchall()]

    def tagged(self, namespace=None, key="channel"):
        """(content, value) pairs for memories carrying metadata[key] — fuel for the
        per-entity facet voting (channel / project / squad / …): whatever tag the host
        application writes on its memories can colour & organize the graph. Whitelisted
        keys only (the key is interpolated into the json_extract path)."""
        if key not in ("channel", "project", "squad", "skill", "source"):
            return []
        sql = (f"SELECT content, json_extract(metadata,'$.{key}') v FROM memories "
               f"WHERE json_extract(metadata,'$.{key}') IS NOT NULL AND content IS NOT NULL")
        params: list = []
        if namespace:
            sql += " AND namespace = ?"
            params.append(namespace)
        # conexão de leitura, como all() — mesmo motivo, mesmo padrão
        with self._rlock:
            rows = self._rconn.execute(sql, params).fetchall()
        return [(c, v) for c, v in rows if c and v]

    def page(self, namespace=None, layers=None, limit=100, offset=0):
        """A bounded page of memories (newest first) — LIMIT/OFFSET in SQL so a list
        view materializes ~100 rows instead of every row. namespace=None pages
        GLOBALLY across all namespaces (for the __all__ view)."""
        sql = "SELECT * FROM memories"
        params: list = []
        where = []
        if namespace:
            where.append("namespace = ?")
            params.append(namespace)
        if layers:
            ph = ",".join("?" for _ in layers)
            where.append(f"layer IN ({ph})")
            params += [l.value for l in layers]
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params += [int(limit), int(offset)]
        with self._rlock:   # same reason as filter_memories
            rows = self._rconn.execute(sql, params).fetchall()
        return [self._row_to_memory(r) for r in rows]

    def close(self) -> None:
        # A file-backed store owns TWO handles. Leaving the read connection open
        # keeps WAL/files locked on Windows even after the service closes Mind.
        # Use the same writer -> reader lock order as the store lifecycle.
        with self._lock, self._rlock:
            if self._closed:
                return
            try:
                if self._rconn is not self._conn:
                    self._rconn.close()
            finally:
                self._conn.close()
            self._closed = True
