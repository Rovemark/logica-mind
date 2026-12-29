"""Self-hosted dashboard for Logica Mind — store-wide (all agents / clones).

Zero-dependency: stdlib http.server serves a single-page app over a tiny JSON API
backed by a LogicaMind instance and its store. Launch with `mind.serve()` or the
`logica-mind ui` CLI.

Endpoints (all accept ?namespace=, default __all__ = aggregate across agents):
    GET /                       the dashboard SPA
    GET /api/namespaces         agents/clones with per-layer counts
    GET /api/stats              aggregate or per-namespace counts
    GET /api/recall?q=&limit=   ranked recall (one namespace or across all)
    GET /api/memories?layer=    raw memories
    GET /api/graph?history=     {nodes, links} — general graph or per namespace
    GET /api/user               dialectic user profile (per namespace)
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from . import audience as _audience_gate
from ..stores.audience import AUTHOR_MARK, COMPANY_MARK, IdInUse, OutsideAudience, SharedDrawer
from ..types import MemoryLayer, SearchResult
from ..stores.base import _tokset


class _BoundedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer com TETO de threads.

    O ThreadingHTTPServer cria UMA THREAD POR REQUISIÇÃO, sem limite nenhum. Se um
    handler trava — tipicamente esperando o lock do store enquanto uma operação longa
    (dream/consolidação) o segura — a thread não morre, e cada requisição nova empilha
    mais uma. Medido em produção: **3.803 threads / 2,9 GB / `/api/recall` devolvendo
    HTTP 000**, enquanto `/api/health` (arquivo estático) seguia 200 em 0,5 ms e
    escondia o colapso. O processo não se recupera sozinho: abre thread mais rápido do
    que consegue fechar.

    Com teto, o pior caso deixa de ser vazamento (morte progressiva do processo) e vira
    FILA (fica lento e volta ao normal quando a operação longa solta o lock). Somado ao
    `Handler.timeout`, uma conexão travada devolve a vaga em vez de segurá-la pra sempre.

    Tamanho do pool: LOGICA_MIND_MAX_WORKERS (default 32).
    """

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            n = int(os.environ.get("LOGICA_MIND_MAX_WORKERS", "32") or 32)
        except ValueError:
            n = 32
        self._pool = ThreadPoolExecutor(max_workers=max(4, n), thread_name_prefix="lm-http")

    # Substitui o "uma thread por request" do ThreadingMixIn pelo pool limitado.
    def process_request(self, request, client_address):
        self._pool.submit(self._serve_one, request, client_address)

    def _serve_one(self, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self):
        try:
            self._pool.shutdown(wait=False)
        except Exception:
            pass
        super().server_close()



def _sem_nul(valor):
    """PostgreSQL text never holds a NUL byte: one NUL anywhere in a body made /api/remember answer 500.
    Every caller reaches the store through here, so the byte is dropped once, keeping the rest of the text."""
    if isinstance(valor, str):
        return valor.replace("\x00", "")
    if isinstance(valor, list):
        return [_sem_nul(v) for v in valor]
    if isinstance(valor, dict):
        return {_sem_nul(k): _sem_nul(v) for k, v in valor.items()}
    return valor

def _session_names_path(store) -> str | None:
    p = getattr(store, "path", None)
    if not p or p in (":memory:", ""):
        # MultiStore (and other wrappers) have no .path of their own — fall back
        # to the first child store that has one, so session names persist next to
        # the db instead of silently no-op'ing (rename / Claude-import).
        for child in getattr(store, "stores", None) or []:
            cp = getattr(child, "path", None)
            if cp and cp not in (":memory:", ""):
                p = cp
                break
    if not p or p in (":memory:", ""):
        return None
    return os.path.splitext(p)[0] + "_session_names.json"


def _load_session_names(store) -> dict:
    path = _session_names_path(store)
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_session_names(store, names: dict) -> None:
    path = _session_names_path(store)
    if not path:
        return
    # ATOMIC write (tmp + os.replace), like _save_settings: /api/sessions now writes
    # this file from the hot, concurrently-served list handler under ThreadingHTTPServer.
    # A plain open('w')+json.dump could interleave with a concurrent writer and leave a
    # torn file → _load_session_names swallows the JSONDecodeError, returns {}, and every
    # manual rename is silently lost. os.replace is atomic, so readers never see a partial.
    try:
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(names, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


# ---- persisted user settings (LLM choice + dream cadence) -------------------
DREAM_DEFAULTS = {"interval_hours": 3.0, "batch": 40, "auto": True}


def _settings_path(store) -> "str | None":
    p = _session_names_path(store)        # reuse the MultiStore-aware path resolver
    return p.replace("_session_names.json", "_settings.json") if p else None


def _load_settings(store) -> dict:
    path = _settings_path(store)
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_settings(store, data: dict) -> None:
    path = _settings_path(store)
    if not path:
        return
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def _auto_name_session(mind, namespace: str, session_id: str) -> str:
    """Generate an auto-name from the session's first user message."""
    for m in sorted(mind.store.all(namespace, with_embeddings=False), key=lambda x: x.created_at or ""):
        md = m.metadata or {}
        if md.get("session") != session_id:
            continue
        role = md.get("role", "")
        if role in ("user", "") and m.content:
            txt = m.content.strip()
            # strip common prefixes like "User: " or "[user]"
            txt = re.sub(r"^(?:user|human|you):\s*", "", txt, flags=re.IGNORECASE)
            return txt[:60] + ("…" if len(txt) > 60 else "")
    return session_id[:16]


# Incremental cache for the Claude Code title scan. Titles are broadcast events keyed
# by sessionId, scattered across transcripts; scanning every file on each /api/sessions
# call would be wasteful. We remember each file's (mtime, size) and only re-parse the
# ones that changed, and memoize the built index behind a short TTL — so a hot, polled
# /api/sessions doesn't re-stat the whole ~/.claude/projects tree every request.
# All access is under _CLAUDE_TITLE_LOCK: the server is ThreadingHTTPServer, and the
# cache dicts are module-global mutable state (naked iteration would risk
# "dictionary changed size during iteration"). _SNAMES_LOCK serializes the
# load→modify→save of session_names.json so a rename can't be lost to a racing writer.
_CLAUDE_TITLE_CACHE: dict = {"file_sigs": {}, "custom": {}, "ai": {}, "titles": None, "scanned_at": -1e9}
_CLAUDE_TITLE_LOCK = threading.Lock()
_SNAMES_LOCK = threading.Lock()
_CLAUDE_TITLE_TTL = 15.0   # seconds; a fresh scan at most this often on the polled path


def _index_claude_titles(ttl: float = _CLAUDE_TITLE_TTL) -> dict:
    """Map Claude Code session_id → {'name', 'kind'} using the session's REAL title.
    Claude Code records titles as broadcast events (keyed by sessionId, not necessarily
    in that session's own transcript file):
        {"type":"custom-title","customTitle":..,"sessionId":..}  — user-set (wins)
        {"type":"ai-title","aiTitle":..,"sessionId":..}          — AI-generated
    Returns {} when ~/.claude/projects is absent (non-Claude-Code hosts). Memoized for
    `ttl` seconds; within a scan, only files whose (mtime, size) changed are re-parsed.
    Pass ttl=0 to force a fresh scan (explicit /api/sessions/claude-import)."""
    base = os.path.expanduser("~/.claude/projects")
    if not os.path.isdir(base):
        return {}
    with _CLAUDE_TITLE_LOCK:
        cache = _CLAUDE_TITLE_CACHE
        now = _time.monotonic()
        if cache["titles"] is not None and (now - cache["scanned_at"]) < ttl:
            return cache["titles"]              # inside the TTL window → skip the walk
        try:
            walker = os.walk(base)
        except OSError:
            return cache["titles"] or {}
        for root, _dirs, fnames in walker:
            for fn in fnames:
                if not fn.endswith(".jsonl"):
                    continue
                p = os.path.join(root, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                if cache["file_sigs"].get(p) == sig:
                    continue                    # unchanged → keep cached contributions
                try:
                    # errors="replace": a stray invalid UTF-8 byte would otherwise raise
                    # UnicodeDecodeError (a ValueError, NOT caught by `except OSError`)
                    # mid-iteration and abort the whole scan.
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            # cheap prefilter: skip the (many, huge) non-title lines
                            # before paying for a JSON parse
                            if '"custom-title"' not in line and '"ai-title"' not in line:
                                continue
                            try:
                                o = json.loads(line)
                            except Exception:
                                continue
                            sid = o.get("sessionId")
                            if not sid:
                                continue
                            if o.get("type") == "custom-title" and o.get("customTitle"):
                                cache["custom"][sid] = str(o["customTitle"]).strip()
                            elif o.get("type") == "ai-title" and o.get("aiTitle"):
                                cache["ai"][sid] = str(o["aiTitle"]).strip()
                except OSError:
                    continue
                # stamp the signature only AFTER a fully successful read, so a mid-file
                # failure doesn't mark the file "done" and drop the title events past it.
                cache["file_sigs"][p] = sig
        titles: dict = {}
        for sid, name in cache["ai"].items():
            if name:
                titles[sid] = {"name": name[:80], "kind": "ai"}
        for sid, name in cache["custom"].items():   # user-set title overrides the AI one
            if name:
                titles[sid] = {"name": name[:80], "kind": "custom"}
        cache["titles"] = titles
        cache["scanned_at"] = now
        return titles


_CLAUDE_FALLBACK_IDS = 500
_CLAUDE_FALLBACK_BYTES = 262144
_CLAUDE_FALLBACK_DIRS = 256
_CLAUDE_FALLBACK_ENTRIES = 8192
_CLAUDE_SESSION_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _fallback_claude_titles(known_sids) -> dict:
    """Read selected transcript files using non-following, anchored descriptors."""
    import stat
    from itertools import islice
    allowed = set(sorted(s for s in (known_sids or ())
                         if isinstance(s, str) and _CLAUDE_SESSION_ID.fullmatch(s))[:_CLAUDE_FALLBACK_IDS])
    if not allowed or not getattr(os, 'O_NOFOLLOW', 0) or not getattr(os, 'O_DIRECTORY', 0):
        return {}
    if os.open not in os.supports_dir_fd or os.scandir not in os.supports_fd:
        return {}
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    pending = []
    titles = {}
    budget = _CLAUDE_FALLBACK_BYTES
    directories = entries = 0
    home_fd = claude_fd = None
    try:
        # HOME is the trusted configured anchor. Refuse symlinks for both
        # .claude and projects, and use dirfd for every subsequent child.
        home_fd = os.open(os.path.expanduser('~'), flags)
        claude_fd = os.open('.claude', flags, dir_fd=home_fd)
        pending.append(os.open('projects', flags, dir_fd=claude_fd))
        os.close(claude_fd); claude_fd = None
        os.close(home_fd); home_fd = None
        while pending and budget > 0 and directories < _CLAUDE_FALLBACK_DIRS and entries < _CLAUDE_FALLBACK_ENTRIES:
            root_fd = pending.pop()
            directories += 1
            try:
                with os.scandir(root_fd) as iterator:
                    for entry in islice(iterator, _CLAUDE_FALLBACK_ENTRIES - entries):
                        entries += 1
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if directories + len(pending) < _CLAUDE_FALLBACK_DIRS:
                                    try:
                                        pending.append(os.open(entry.name, flags, dir_fd=root_fd))
                                    except OSError:
                                        pass
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        filename = entry.name
                        if not filename.endswith('.jsonl') or filename[:-6] not in allowed:
                            continue
                        sid = filename[:-6]
                        if sid in titles or budget <= 0:
                            continue
                        fd = None
                        try:
                            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0), dir_fd=root_fd)
                            if not stat.S_ISREG(os.fstat(fd).st_mode):
                                continue
                            with os.fdopen(fd, 'rb') as stream:
                                fd = None
                                while budget > 0:
                                    line = stream.readline(min(budget, 16384) + 1)
                                    if not line:
                                        break
                                    budget -= len(line)
                                    if len(line) > 16384 or not line.endswith(b'\n'):
                                        break
                                    try:
                                        obj = json.loads(line)
                                        msg = obj.get('message') or obj
                                        if msg.get('role') != 'user':
                                            continue
                                        content = msg.get('content', '')
                                        if isinstance(content, list):
                                            content = ' '.join(b.get('text', '') for b in content
                                                if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str))
                                        if isinstance(content, str) and content.strip():
                                            text = content.strip()
                                            titles[sid] = {'name': text[:80] + ('…' if len(text) > 80 else ''), 'kind': 'first-message'}
                                            break
                                    except (ValueError, TypeError, AttributeError):
                                        continue
                        except OSError:
                            continue
                        finally:
                            if fd is not None:
                                os.close(fd)
            finally:
                os.close(root_fd)
            if budget <= 0 or len(titles) == len(allowed):
                break
    except (OSError, TypeError, NotImplementedError):
        pass
    finally:
        for fd in pending:
            os.close(fd)
        if claude_fd is not None:
            os.close(claude_fd)
        if home_fd is not None:
            os.close(home_fd)
    return titles


def _try_import_claude_sessions(session_names: dict, known_sids=None, ttl: float = _CLAUDE_TITLE_TTL, fallback=None) -> int:
    """Capture each Claude Code session's REAL title (custom > ai) into session_names,
    for every session that HAS one. `known_sids` (when given) scopes the capture to the
    sessions that actually exist in this store — otherwise we'd persist a name for every
    Claude session on the machine, bloating the file. Never clobbers a manual rename
    (auto=False); refreshes auto entries and upgrades ai→custom. Returns how many changed."""
    changed = 0
    titles = dict(fallback or {})
    titles.update(_index_claude_titles(ttl=ttl))  # explicit titles outrank a first message
    for sid, info in titles.items():
        if known_sids is not None and sid not in known_sids:
            continue                            # not a session in this store — skip
        cur = session_names.get(sid)
        if cur and cur.get("auto") is False:
            continue                            # a human named it — leave it
        if cur and cur.get("name") == info["name"] and cur.get("kind") == info["kind"]:
            continue                            # already captured, unchanged
        session_names[sid] = {"name": info["name"], "source": "claude-code",
                              "auto": True, "kind": info["kind"]}
        changed += 1
    return changed


_CAPTURE_STATE = {"running": False, "at": -1e9}


def _kick_claude_capture(store, known_sids) -> None:
    """Fire the Claude-title capture in the BACKGROUND so the sessions list never waits
    on it. The first cold scan reads every transcript (seconds on a big ~/.claude history);
    blocking the request on it is exactly what made /sessions "hang then die". Names are
    already persisted in _session_names.json, so the request renders instantly from disk;
    this refresh (throttled, single-flight) just picks up new/changed titles for next time."""
    sids = set(known_sids or ())
    # An empty page grants no session IDs and must not consume the throttle.
    if not sids:
        return
    now = _time.monotonic()
    with _SNAMES_LOCK:
        if _CAPTURE_STATE["running"] or (now - _CAPTURE_STATE["at"]) < _CLAUDE_TITLE_TTL:
            return
        _CAPTURE_STATE["running"] = True
        _CAPTURE_STATE["at"] = now

    def _work():
        try:
            titles = _index_claude_titles(ttl=0)  # no file lock held during disk reads
            with _SNAMES_LOCK:
                existing = _load_session_names(store)
            missing = sids.difference(titles).difference(existing)
            fallback = _fallback_claude_titles(missing)
            with _SNAMES_LOCK:
                names = _load_session_names(store)
                if _try_import_claude_sessions(names, sids, fallback=fallback):
                    _save_session_names(store, names)
        except Exception:
            pass
        finally:
            with _SNAMES_LOCK:
                _CAPTURE_STATE["running"] = False

    try:
        threading.Thread(target=_work, name="claude-title-capture", daemon=True).start()
    except Exception:
        with _SNAMES_LOCK:
            _CAPTURE_STATE["running"] = False


_HERE = os.path.dirname(__file__)
_DIST = os.path.join(_HERE, "dist")          # built React/Vite app (preferred)
_ALL = ("", "__all__", "*", "all")
_NS_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")   # a well-formed namespace id

# ── camada BANCO DE DADOS ───────────────────────────────────────────────────────────
# O Mind ganhou uma segunda camada, com contrato próprio: a Memória guarda o que
# SIGNIFICA (semelhança, dedup a 0.92, curva de esquecimento) e o Banco de dados guarda o
# que É (tabela, filtro exato, transação, nunca deduplica, nunca esquece).
#
# O despacho entra no COMEÇO do do_GET/do_POST, antes da cadeia de ifs deste arquivo,
# e o módulo devolve None quando o caminho não é dele. É um ramo, não 800 linhas.
#
# Import preguiçoso e tolerante: appliance sem psycopg tem que subir com a memória
# funcionando e o Banco de dados devolvendo 503, nunca em laço de reinício.
_banco = None
_banco_erro = None
_ponte = None
_ponte_thread = None
try:
    from ..banco import servico as _banco   # noqa: E402
    from ..banco import ponte as _ponte     # noqa: E402
except Exception as _e:                            # pragma: no cover
    _banco_erro = type(_e).__name__
_MIME = {
    ".html": "text/html; charset=utf-8", ".js": "application/javascript",
    ".mjs": "application/javascript", ".css": "text/css", ".json": "application/json",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
    ".ico": "image/x-icon", ".woff2": "font/woff2", ".woff": "font/woff",
    ".map": "application/json", ".webp": "image/webp", ".txt": "text/plain",
}


def _dist_index() -> str:
    """Built SPA index if present, else the legacy single-file dashboard."""
    built = os.path.join(_DIST, "index.html")
    path = built if os.path.exists(built) else os.path.join(_HERE, "index.html")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


# kept as an alias so any external caller / test importing _load_index still works
_load_index = _dist_index


def _safe_static(url_path: str):
    """Resolve a URL path to a file inside dist/ (path-traversal safe), or None."""
    if not os.path.isdir(_DIST):
        return None
    rel = url_path.lstrip("/")
    full = os.path.normpath(os.path.join(_DIST, rel))
    if not (full == _DIST or full.startswith(_DIST + os.sep)) or not os.path.isfile(full):
        return None
    return full


def _strip(mem_dict: dict) -> dict:
    mem_dict = dict(mem_dict)
    mem_dict.pop("embedding", None)
    from ..library import present
    return present(mem_dict)


def _is_internal(m) -> bool:
    """Internal bookkeeping rows (entity aliases) — kept in the GRAPH layer but
    never shown as real memories in listings/changelog/calendar."""
    return "alias" in (m.tags or [])


def _spotlight_memories(mind, query, limit, scope=None):
    """UI lookup: literal identifiers first, semantic suggestions afterwards.

    Never change recall's semantic scoring, load the entire SQL corpus or
    borrow namespaces outside the caller's authorized Store view.
    """
    from ..continuity.self_model import hide_self_model
    limit = max(1, min(50, int(limit)))
    filters = hide_self_model(scope)
    exact = {}
    for namespace in mind.store.namespaces():
        for memory in mind.store.literal_matches(namespace, query, limit, filters):
            if not _is_internal(memory):
                exact[(memory.namespace, memory.id)] = memory
    literals = sorted(exact.values(), key=lambda m: (m.created_at or "", m.id), reverse=True)
    result = [SearchResult(m, 1.0, {"literal": 1.0}) for m in literals[:limit]]
    seen = {(m.namespace, m.id) for m in literals}
    # Keep semantic discovery when the query has fewer literal matches.
    if len(result) < limit:
        for hit in mind.recall_across(query, limit=limit, metadata_filter=filters):
            key = (hit.memory.namespace, hit.memory.id)
            if key not in seen and not _is_internal(hit.memory):
                seen.add(key)
                result.append(hit)
                if len(result) >= limit:
                    break
    return result


# in-process API metrics for the Analytics view — the dashboard's server
# self-measures the requests it serves (count, latency, errors). Reset per process.
_OPS = {"requests": 0, "errors": 0, "total_ms": 0.0}
_AUDIENCE_GRAPH_GATE = threading.Semaphore(1)


def _storage_unavailable(error) -> bool:
    """Driver categories only: their messages may contain private DSNs and SQL."""
    return isinstance(error, (ConnectionError, TimeoutError, OSError)) or (
        type(error).__module__.startswith(("psycopg", "psycopg_pool")) and
        (type(error).__name__ in ("OperationalError", "InterfaceError", "PoolTimeout", "PoolClosed")
         or str(getattr(error, "sqlstate", "") or "").startswith("08")))


class _Http400(Exception):
    """A client-input error → 400, kept distinct from a server-side 500 so a bad
    query param (e.g. limit=abc) returns a clean 400 instead of leaking a 500."""


def make_handler(mind, allow_writes: bool = True, token: str = None, *, _personal=None, _audience=None):
    token = token if token is not None else os.environ.get("LOGICA_MIND_TOKEN")
    # The same canonical database is exposed through a restricted namespace view.
    # Shared aggregations, exports, MCP and discovery never see personal partitions.
    import copy
    from ..stores.privacy import PrivacyStore, PRIVATE_PREFIX, personal_prefix, personal_primary
    raw_mind = mind
    prefix = personal_prefix(_personal["ownerId"], _personal["actorId"]) if _personal else None
    # Banco-only handler fixtures/hosts have no memory Store and keep their
    # independent delegated-token path; personal memory is unavailable there.
    if hasattr(raw_mind, "store") and callable(getattr(raw_mind, "for_namespace", None)):
        view = copy.copy(raw_mind)
        shared_store = raw_mind.store
        if _audience:
            from ..stores.audience import AudienceStore
            shared_store = AudienceStore(raw_mind.store, _audience)
        view.store = PrivacyStore(shared_store, prefix)
        default_ns = prefix + raw_mind.namespace if prefix else raw_mind.namespace
        mind = view.for_namespace(default_ns)
        if _audience:
            # Nothing is kept between two requests of a person, so the calculation is made every
            # time: one at a time in the process, as it already is for the company's graph.
            mind._viz_gate = mind._viz_quick_gate = _AUDIENCE_GRAPH_GATE

    # Bounded per-handler cache: owner/project/namespace never share a result.
    # Single-flight also prevents navigation/remounts from spawning duplicate calls.
    reflection_cache = {}
    reflection_lock = threading.Lock()

    def _reflection(target, scope):
        key = (target.namespace, tuple(sorted(scope.items())))
        with reflection_lock:
            cached = reflection_cache.get(key)
            if cached and cached[0] > _time.monotonic():
                return {**cached[1], "cached": True}
            effective = target
            discovery_error = False
            if not getattr(target.llm, "available", False):
                try:
                    from ..providers import auto_llm
                    llm = auto_llm()
                    if llm is not None and getattr(llm, "available", False):
                        if getattr(llm, "name", "") == "logica-router":
                            llm.source = "mind-reflection"
                        effective = target.with_llm(llm)
                except Exception:
                    discovery_error = True
            result = effective.reflect_result(window=12, metadata_filter=scope)
            if discovery_error and result["mode"] == "digest":
                result["reason"] = "model_error"
            result.update(namespace=target.namespace, generatedAt=_time.time(), cached=False)
            if len(reflection_cache) >= 64:
                reflection_cache.pop(next(iter(reflection_cache)))
            ttl = 300 if result["mode"] in ("synthesis", "empty") else 30
            reflection_cache[key] = (_time.monotonic() + ttl, result)
            return result

    def _namespace(value):
        ns = str(value or raw_mind.namespace)
        if ns.startswith(PRIVATE_PREFIX):
            raise _Http400("reserved memory namespace")
        if prefix and ns not in _ALL and not _NS_RE.fullmatch(ns):
            raise _Http400("invalid namespace")
        return prefix + ns if prefix and ns not in _ALL else ns

    _PERSONAL_GET = {"/api/recall", "/api/context", "/api/memories"}
    _PERSONAL_POST = {"/api/log", "/api/forget"}

    _LAYER_VALUES = {l.value for l in MemoryLayer}

    def first(qs, key, default=""):
        return (qs.get(key, [default])[0] or default).strip()

    def _int(qs, key, default):
        try:
            return int(first(qs, key, str(default)))
        except (ValueError, TypeError):
            raise _Http400(f"invalid integer for '{key}'")

    def _float(qs, key, default):
        try:
            return float(first(qs, key, str(default)))
        except (ValueError, TypeError):
            raise _Http400(f"invalid number for '{key}'")

    def layers_of(qs):
        layer = first(qs, "layer")
        if not layer:
            return None
        if layer not in _LAYER_VALUES:
            raise _Http400(f"invalid layer '{layer}' (expected one of {sorted(_LAYER_VALUES)})")
        return [MemoryLayer(layer)]

    def _multiuser():
        return os.environ.get("LOGICAOS_MULTIUSER", "1").strip().lower() not in ("0", "false", "no")

    def _scope_values(owner=None, project=None, *, required=False):
        owner = str(owner or "").strip()
        project = str(project or "").strip()
        if len(owner) > 160 or len(project) > 300 or any(ord(ch) < 32 for ch in owner + project):
            raise _Http400("invalid owner/project scope")
        if required and not owner:
            raise _Http400("owner scope required in multiuser mode (use owner or ownerId)")
        return {k: v for k, v in (("ownerId", owner), ("project", project)) if v}

    def _write_scope(body):
        md = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        owner = body.get("ownerId") or body.get("owner") or md.get("ownerId") or md.get("owner_id")
        project = body.get("project") or md.get("project") or md.get("project_id")
        scope = _scope_values(owner, project, required=_multiuser())
        if _personal:
            if owner != _personal["ownerId"] or project:
                raise _Http400("personal memory owner/project mismatch")
            scope.update(_personal)
        return scope

    def _write_metadata(body):
        md = dict(body.get("metadata")) if isinstance(body.get("metadata"), dict) else {}
        md.pop("owner_id", None)
        md.pop("project_id", None)
        md.update(_write_scope(body))
        return md

    def _read_scope(qs):
        scope = _scope_values(
            first(qs, "owner") or first(qs, "ownerId"),
            first(qs, "project") or first(qs, "projectId"),
            required=_multiuser(),
        )
        if _personal:
            if scope.get("ownerId") != _personal["ownerId"] or scope.get("project"):
                raise _Http400("personal memory owner/project mismatch")
            scope.update(_personal)
        return scope

    _MULTIUSER_SAFE_POST = {
        "/api/remember", "/api/add", "/api/log", "/api/forget",
        "/api/ingest", "/api/record", "/api/heartbeat/beat", "/api/mcp/dispatch",
    }
    _MULTIUSER_SAFE_GET = {
        "/api/health", "/api/namespaces", "/api/recall", "/api/context",
        "/api/memories", "/api/library", "/api/predict", "/api/graph",
    }

    def _names(ns, is_all):
        """The namespaces a read should span: all of them in __all__ mode, else one."""
        return mind.store.namespaces() if is_all else [ns]

    def _user_ns(ns, is_all):
        """The dialectic user model is about ONE namespace. In __all__ mode pick the
        namespace that actually HAS a profile (the richest one) — and resolve it the
        SAME way for both the displayed profile and the ask box, so they never point
        at different users (the bug where the shown profile and the answer disagreed)."""
        if not is_all:
            return ns
        best, best_len = mind.namespace, -1
        for n in mind.store.namespaces():
            p = mind.for_namespace(n).user_profile() or ""
            if len(p) > best_len:
                best, best_len = n, len(p)
        return best

    # GET endpoints that expose memory CONTENT (or spend LLM $) require auth on a
    # non-loopback caller — loopback stays trusted so the local dashboard works
    # with zero config. Only the namespace list (counts, no content) is anonymous;
    # the SPA shell and static assets aren't under /api/ so they stay open too.
    _PUBLIC_GET = {"/api/namespaces", "/api/health"}
    _LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
    # public READ-ONLY mode (LOGICA_MIND_PUBLIC=1): every GET /api is open so the
    # dashboard works as a public live demo / read-only board, while writes stay
    # gated exactly as before. Off by default — opt-in for a shareable deployment.
    _PUBLIC_READ = os.environ.get("LOGICA_MIND_PUBLIC", "").lower() in ("1", "true", "yes")

    class Handler(BaseHTTPRequestHandler):
        # Teto de socket: sem isto, um cliente que abre a conexão e trava (ou some sem
        # fechar) segura a thread do handler PARA SEMPRE. Com timeout, a thread morre e
        # devolve a vaga do pool. Ajustável por LOGICA_MIND_HTTP_TIMEOUT.
        timeout = float(os.environ.get("LOGICA_MIND_HTTP_TIMEOUT", "120") or 120)

        def log_message(self, *args):
            pass

        def _bearer_ok(self) -> bool:
            # constant-time check of a valid `Authorization: Bearer <token>` header.
            # Only meaningful when a token is configured.
            if not token:
                return False
            auth = self.headers.get("Authorization", "")
            return auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], token)

        def _authed(self) -> bool:
            # READ auth: loopback callers are trusted; otherwise a valid bearer token.
            # This keeps the local dashboard and the loopback memory pipeline working
            # with zero config (reads expose content but never mutate state).
            if self.client_address and self.client_address[0] in _LOOPBACK:
                return True
            return self._bearer_ok()

        def _can_write(self) -> bool:
            # WRITE auth (defense-in-depth): when a token IS configured, EVERY writer
            # must present it — INCLUDING loopback. That stops a local process that
            # doesn't hold the token (a compromised same-host service) from mutating
            # memory just by virtue of running on the box. When NO token is configured
            # we fall back to the read rule (loopback trusted) so a token-less
            # deployment behaves exactly as before — zero regression, fail-soft.
            if token:
                return self._bearer_ok()
            return self._authed()

        def _company_gateway(self) -> bool:
            """Deck autenticado falando pelo tenant único deste appliance.

            A capability não desliga o multiusuário global: exige loopback, o Bearer privado do
            próprio Mind e uma marca que só o gateway do Deck envia. Assim as páginas analíticas
            antigas continuam disponíveis para a memória institucional, enquanto toda chamada
            externa permanece owner-scoped e fail-closed.
            """
            return bool(self.client_address and self.client_address[0] in _LOOPBACK
                        and self._bearer_ok()
                        and self.headers.get("X-LogicaOS-Company-Mind", "") == "1")

        def _cors(self):
            # the server binds loopback only, so a permissive ACAO is safe and lets
            # a same-host dashboard (e.g. http://localhost:3001) fetch /api/* and
            # embed the UI without cross-origin breakage.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

        def _send(self, code, body: bytes, ctype):
            # a client that hangs up mid-response (closed tab, timed-out caller)
            # must not raise out of the handler — swallow the dropped-connection
            # errors so one disconnect can never crash the worker.
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                # never let the browser serve a STALE /api response, nor a stale app
                # shell (index.html) that would reference an old JS bundle — both must
                # always be fresh. The hashed JS/CSS assets can cache forever (their
                # name changes on rebuild), so only /api and HTML get no-store.
                if self.path.startswith("/api/") or "text/html" in ctype:
                    self.send_header("Cache-Control", "no-store")
                if getattr(self, "_audience_ack", None):
                    self.send_header(_audience_gate.ACK_HEADER, self._audience_ack)
                self._cors()
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_OPTIONS(self):
            # CORS preflight — browsers send this before a cross-origin POST/custom
            # request. Answer 204 with the CORS headers so the real call proceeds.
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json")
            # self-measure API ops (request count, latency, errors) for the
            # Analytics view — counted once per request, /api/ only
            t0 = getattr(self, "_t0", None)
            if t0 is not None and self.path.startswith("/api/"):
                import time as _t
                _OPS["requests"] += 1
                _OPS["total_ms"] += (_t.time() - t0) * 1000.0
                if code >= 400:
                    _OPS["errors"] += 1
                self._t0 = None

        def _banco(self, metodo, path, qs, body):
            """Ponte para a camada Banco de dados. Toda a contenção (chave de desligamento,
            semáforo de admissão, pool próprio, prazo no banco) mora lá; aqui só passa
            a identidade e traduz a resposta."""
            if _banco is None:
                return self._json({"ok": False, "erro": {"codigo": 503,
                                   "tipo": "BANCO_UNAVAILABLE",
                                   "msg": "Banco de dados temporariamente indisponível"}}, 503)
            try:
                r = _banco.despacha(metodo, path, qs, body,
                                    self.headers.get("Authorization", ""),
                                    token or "", _PUBLIC_READ,
                                    de_loopback=self.client_address[0] in _LOOPBACK,
                                    inspection_capability=self.headers.get("X-LogicaOS-System-Inspection", ""),
                                    request_target=self.path)
            except Exception as e:   # nunca deixar a camada nova derrubar o worker
                # Driver exceptions may contain DSNs, SQL and personal row values.
                # Never send repr/traceback to the client or unbounded PM2 logs.
                unavailable = _storage_unavailable(e)
                status = 503 if unavailable else 500
                return self._json({"ok": False, "erro": {"codigo": status,
                    "tipo": "BANCO_UNAVAILABLE" if unavailable else "BANCO_INTERNAL_ERROR",
                    "msg": "Banco de dados temporariamente indisponível" if unavailable else "Erro interno no Banco de dados"}}, status)
            if r is None:
                return self._json({"error": "not found"}, 404)
            return self._json(r.corpo, r.codigo)

        def _memory_failure(self, error):
            unavailable = _storage_unavailable(error)
            return self._json({"ok": False,
                "error": "Memory storage temporarily unavailable" if unavailable else "Internal memory service error",
                "code": "MEMORY_UNAVAILABLE" if unavailable else "MEMORY_INTERNAL_ERROR"},
                503 if unavailable else 500)

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length", 0))
                self._request_body_raw = self.rfile.read(n) if n else b""
                raw = self._request_body_raw.decode("utf-8")
                data = json.loads(raw) if raw.strip() else {}
                return _sem_nul(data) if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _personal_handler(self, method, path, values, body=None):
            wants_personal = path.startswith("/api/personal/")
            requested = values.get("memoryScope") or "shared"
            if _personal:
                return False
            if not wants_personal:
                if requested != "shared":
                    self._json({"error": "personal memory requires /api/personal/ endpoint"}, 400)
                    return True
                return False
            target_path = path.replace("/api/personal/", "/api/", 1)
            allowed = _PERSONAL_GET if method == "GET" else _PERSONAL_POST
            if (target_path not in allowed or not token or not self._bearer_ok()
                    or not hasattr(raw_mind, "store")):
                self._json({"error": "personal memory requires scoped service access"}, 403)
                return True
            owner = str(values.get("ownerId") or values.get("owner") or "").strip()
            actor = str(values.get("actorId") or "").strip()
            if (requested != "personal" or not owner or not actor
                    or len(owner) > 160 or len(actor) > 160
                    or any(ord(ch) < 32 for ch in owner + actor)
                    or values.get("project") or values.get("projectId")
                    or actor.startswith(("system:", "sistema:"))):
                self._json({"error": "invalid personal memory scope"}, 400)
                return True
            scope = {"ownerId": owner, "actorId": actor, "memoryScope": "personal"}
            try:
                # The appliance wraps exported make_handler with ApiOnlyHandler.
                # Re-enter the base factory, not that outer HTTP subclass: its
                # zero-argument super() cannot run on the original instance.
                delegate = _scoped_handler_factory(raw_mind, allow_writes, token, _personal=scope)
            except ValueError:
                self._json({"error": "personal memory primary unavailable"}, 503)
                return True
            original_path, original_body, original_dispatch = self.path, self._body, self._personal_handler
            try:
                self.path = self.path.replace("/api/personal/", "/api/", 1)
                if body is not None:
                    self._body = lambda: body
                self._personal_handler = lambda *args, **kwargs: False
                getattr(delegate, "do_" + method)(self)
            finally:
                self.path, self._body, self._personal_handler = original_path, original_body, original_dispatch
            return True

        def _audience_handler(self, method, path, body=None):
            """A request with an audience is answered by the same routes over a view of the store
            that only has the rows of that person. True when the request was answered here."""
            claim = (getattr(self, "headers", None) or {}).get(_audience_gate.HEADER)
            if _audience or claim is None:
                return False
            audience = _audience_gate.open_claim(
                claim, token or "", method, self.path,
                getattr(self, "_request_body_raw", b"")) if self._company_gateway() else None
            if audience is None:
                # A person was announced and could not be confirmed: never the unrestricted view.
                self._json(_audience_gate.INVALID, 403)
                return True
            original_body = self._body
            self._audience_ack = _audience_gate.acknowledgement(token, claim)
            try:
                if path not in (_audience_gate.READS if method == "GET" else _audience_gate.WRITES):
                    self._json(_audience_gate.DENIED, 403)
                    return True
                try:
                    if body is not None:
                        body = _audience_gate.sign_write(audience, body)
                    # Re-enter the base factory for the same reason as the personal view below.
                    delegate = _scoped_handler_factory(raw_mind, allow_writes, token, _audience=audience)
                except SharedDrawer:
                    self._json(_audience_gate.SHARED, 403)
                    return True
                except OutsideAudience:
                    self._json(_audience_gate.FOREIGN, 403)
                    return True
                except (AttributeError, ValueError):   # no canonical store able to apply the rule
                    self._json(_audience_gate.INVALID, 503)
                    return True
                if body is not None:
                    self._body = lambda: body
                self._audience_handler = lambda *args, **kwargs: False
                getattr(delegate, "do_" + method)(self)
            finally:
                self._body = original_body
                self._audience_ack = None
                self.__dict__.pop("_audience_handler", None)
            return True

        def do_POST(self):
            import time as _t
            self._t0 = _t.time()
            parsed = urlparse(self.path)
            path = parsed.path
            if not allow_writes:
                return self._json({"error": "writes disabled"}, 403)
            # O Banco possui um portão próprio que, além do token global legado,
            # reconhece a credencial curta `life-v1.<owner>...` emitida pela Life.
            # Passar essa rota pelo portão genérico `_can_write()` antes de `_banco`
            # descartava o owner delegado: GET funcionava, POST voltava 401 e a UI
            # parecia salvar até recarregar. Não abrimos escrita aqui; apenas deixamos
            # o autenticador mais estrito e owner-scoped do Banco decidir.
            is_banco = path.startswith("/api/banco/")
            if _PUBLIC_READ and not is_banco:
                # public demo: reads are open but writes must carry an explicit
                # bearer token — loopback is NOT trusted here, because a reverse
                # proxy (HF Spaces, nginx…) forwards traffic and can appear as a
                # loopback/local peer. Without LOGICA_MIND_TOKEN set, no one writes.
                auth = self.headers.get("Authorization", "")
                if not (token and auth.startswith("Bearer ")
                        and hmac.compare_digest(auth[7:], token)):
                    return self._json({"error": "read-only public deployment"}, 403)
            elif not is_banco and not self._can_write():
                # WRITE gate: when LOGICA_MIND_TOKEN is set, a valid bearer token is
                # required even from loopback (a same-host process without the token
                # can't mutate memory). Token-less deployments keep loopback trust.
                return self._json({"error": "unauthorized"}, 401)
            body = self._body()
            if self._audience_handler("POST", path, body):
                return
            if isinstance(body.get("metadata"), dict) and not self._company_gateway():
                # Who wrote a row, and that it was meant for the whole company, are said by the
                # gateway alone: they decide who reads it later.
                body["metadata"] = {k: v for k, v in body["metadata"].items() if k not in (AUTHOR_MARK, COMPANY_MARK)}
            if self._personal_handler("POST", path, body, body):
                return
            if path == "/api/journal/log":
                if not body.get("idempotencyKey"):
                    return self._json({"error": "journal requires idempotencyKey"}, 400)
                path = "/api/log"
            # REGISTRO antes da validação de namespace: o Banco de dados não tem namespace e
            # seria recusado com "invalid namespace" logo abaixo. Depois do portão de
            # escrita, porque escrita é escrita nas duas camadas.
            if is_banco:
                return self._banco(self.command, path, {}, body)
            if (_multiuser() and not self._company_gateway()
                    and path.startswith("/api/") and path not in _MULTIUSER_SAFE_POST):
                return self._json({"error": "endpoint is not owner-scoped in multiuser mode"}, 403)
            try:
                ns = _namespace(body.get("namespace"))
            except _Http400 as exc:
                return self._json({"error": str(exc)}, 400)
            # the caller is already authorized (loopback or bearer token); the known
            # set just catches cross-tenant typos. A well-formed NEW namespace is
            # allowed so a first write can bootstrap a fresh agent; junk is rejected.
            try:
                known = {n["namespace"] for n in mind.list_namespaces()} | {mind.namespace}
                if ns not in known and not _personal and not _NS_RE.match(ns):
                    return self._json({"error": "invalid namespace"}, 400)
                target = mind.for_namespace(ns)
                if path == "/api/remember":
                    scope = _write_scope(body)
                    created = target.remember(str(body.get("text", "")), session=body.get("session"),
                                              metadata=_write_metadata(body) or None)
                    self._json({"stored": [c.content for c in created], "count": len(created)})
                elif path == "/api/self-model":
                    # continuity substrate: merge a patch into the agent's self-model.
                    # IDENTITY GUARD on the data plane: an identity drift (filled -> different)
                    # is the red zone and is BLOCKED here too, not only on the heartbeat path.
                    # Initial empty -> filled still passes normally. Identity correction
                    # is an explicit signed human-admin override, never a body role/flag.
                    from ..continuity import SelfModel, zone_guard
                    from ..continuity.guard import SelfRewriteBlocked
                    from ..banco.system_inspection import seed_authorized
                    if "seed" in body and not isinstance(body["seed"], bool):
                        return self._json({"error": "seed must be a boolean"}, 400)
                    seed = body.get("seed") is True
                    if seed and not seed_authorized(
                            self.headers.get("X-LogicaOS-Identity-Seed", ""), token or "",
                            self.command, self.path, str(os.environ.get("LOGICAOS_OWNER_ID") or "dono").strip(),
                            self.headers.get("Authorization", ""), self.client_address[0] in _LOOPBACK,
                            getattr(self, "_request_body_raw", b"")):
                        return self._json({"error": "identity correction requires authenticated human administrator"}, 403)
                    scope = _write_scope(body)
                    _guard = None if seed else zone_guard(block_zones=("red",))
                    try:
                        saved = SelfModel(target.store, ns, guard=_guard,
                                          metadata_scope=scope).save(body.get("patch") or {})
                        self._json({"namespace": ns, "version": saved["version"], "self_model": saved})
                    except SelfRewriteBlocked as exc:
                        self._json({"namespace": ns, "blocked": True, "zone": "red", "reason": str(exc)}, code=403)
                elif path == "/api/debate":
                    # continuity substrate: resolve a debate with epistemic consequence
                    from ..continuity import Debate
                    self._json(Debate(target.store).resolve(
                        body.get("question", ""), body.get("positions") or [],
                        winner=body.get("winner"), skeptic_passed=bool(body.get("skeptic_passed", True)),
                        dept=body.get("dept")))
                elif path == "/api/heartbeat/beat":
                    # continuity substrate: run one cognitive beat for this agent
                    from ..continuity import Heartbeat, zone_guard
                    scope = _write_scope(body)
                    beat_mind = target  # `target` is a fresh for_namespace() view
                    if not getattr(target.llm, "available", False):
                        # give the beat an LLM (auto-detected from env) so it can
                        # hypothesize — WITHOUT making the keyless serving mind pay an
                        # LLM call on every write. Isolated to this per-namespace view.
                        try:
                            from ..providers import auto_llm
                            _bllm = auto_llm()
                            if _bllm and getattr(_bllm, "available", False):
                                beat_mind = target.with_llm(_bllm)
                        except Exception:
                            pass
                    # protect identity: block re-identification (red zone) for every
                    # agent AND clone — a clone evolves beliefs/skills but stays its mentor.
                    self._json(Heartbeat(beat_mind, guard=zone_guard(block_zones=("red",)),
                                         metadata_scope=scope).beat())
                elif path == "/api/mcp/dispatch":
                    # CLUSTER MODE: a remote `logica-mind mcp` (LOGICA_MIND_URL set)
                    # forwards memory tools here — full 32-tool parity from one
                    # endpoint, because it reuses the MCP server's own dispatch
                    # against THIS process's mind (right store, right embedder).
                    from ..mcp_server import LOCAL_TOOLS, MCPServer
                    tool = str(body.get("name") or "")
                    if not tool:
                        return self._json({"error": "name required"}, 400)
                    if tool in LOCAL_TOOLS:
                        return self._json({"error": f"{tool} runs on the client machine, not the brain"}, 400)
                    scope = _write_scope(body)
                    srv = MCPServer(target, remote_url="", metadata_scope=scope, protect_internal=True)   # never re-forward (no recursion)
                    srv.source = str(body.get("source") or "remote-mcp")
                    payload = srv._dispatch(tool, body.get("args") or {})
                    self._json({"result": payload})
                elif path == "/api/add":
                    # rich "learning" add — runs extraction + dedup + (with an LLM)
                    # graph linking, then returns exactly what the engine learned so
                    # the UI can animate it: each created fact (new vs updated), any
                    # belief it superseded, new graph edges, and dedup/no-op.
                    text = str(body.get("text", "")).strip()
                    kind = str(body.get("kind") or "memory")
                    if not text:
                        return self._json({"error": "text required"}, 400)
                    scope = _write_scope(body)
                    has_llm = bool(getattr(target.llm, "available", False))
                    if kind == "observation":
                        # O dialectic user model é namespace-global. Em multiuser,
                        # uma observação vira memória USER owner-scoped, não perfil compartilhado.
                        if scope:
                            created = target.remember(text, layer=MemoryLayer.USER, extract=False,
                                                     metadata=_write_metadata(body))
                            mem = created[0] if created else None
                        else:
                            mem = target.observe_user(text)
                        items = ([{"content": mem.content, "layer": "user", "op": "new",
                                   "superseded": None, "category": None}] if mem else [])
                        self._json({"ok": True, "namespace": ns, "kind": kind, "llm": has_llm,
                                    "created": items, "graph_edges": 0,
                                    "user_updated": bool(mem), "deduped": not bool(mem)})
                    else:
                        # O grafo ainda é namespace-global; memória escopada não o muta.
                        build_graph = has_llm and not bool(scope)
                        before = len(target.graph.edges()) if build_graph else 0
                        created = target.remember(text, build_graph=build_graph, session=body.get("session"),
                                                 metadata=_write_metadata(body) or None)
                        after = len(target.graph.edges()) if build_graph else 0
                        items = []
                        for mm in created:
                            layer = str(getattr(mm.layer, "value", mm.layer))
                            if layer == "graph":
                                continue
                            md = mm.metadata or {}
                            items.append({
                                "content": mm.content, "layer": layer,
                                "op": "updated" if md.get("supersedes") else "new",
                                "superseded": (md.get("superseded_belief") or {}).get("content"),
                                "category": md.get("category"),
                                "dimension": md.get("dimension"),
                            })
                        self._json({"ok": True, "namespace": ns, "kind": kind, "llm": has_llm,
                                    "created": items, "graph_edges": max(0, after - before),
                                    "user_updated": False, "deduped": len(items) == 0})
                elif path == "/api/log":
                    # carry the originating CHANNEL (telegram/whatsapp/voice/dashboard/
                    # claude-code/synapses…) as structured metadata so memories know
                    # where they came from, not just a text prefix.
                    _md = _write_metadata(body)
                    if body.get("channel"):
                        _md["channel"] = body.get("channel")
                    from ..core import InvalidLogIdempotencyKey, LogIdempotencyConflict
                    try:
                        m = target.log(str(body.get("text", "")), role=body.get("role"),
                                       session=body.get("session"), metadata=_md or None,
                                       idempotency_key=body.get("idempotencyKey"))
                    except LogIdempotencyConflict:
                        # Contrato do cliente, não falha do serviço: a chave já guarda
                        # outro conteúdo e nada foi gravado. Sem eco de id, chave ou texto.
                        return self._json({"ok": False, "code": "MEMORY_IDEMPOTENCY_CONFLICT",
                                           "error": "idempotency key already used with different content"}, 409)
                    except InvalidLogIdempotencyKey:
                        return self._json({"ok": False, "code": "MEMORY_IDEMPOTENCY_KEY_INVALID",
                                           "error": "invalid idempotency key"}, 400)
                    self._json({"ok": bool(m), "id": m.id if m else None})
                elif path == "/api/forget":
                    scope = _write_scope(body)
                    self._json({"deleted": target.forget(
                        memory_id=body.get("id"), query=body.get("query"),
                        contains=body.get("contains"),
                        metadata_filter=scope or None,
                        protect_internal=True,
                    )})
                elif path == "/api/entity/alias":
                    # rename/merge an entity (non-destructive): variant resolves to
                    # canonical from now on, and edges() canonicalizes at read time —
                    # the graph collapses the nodes everywhere without rewriting rows.
                    variant = str(body.get("variant", "")).strip()
                    canonical = str(body.get("canonical", "")).strip()
                    if not variant or not canonical:
                        return self._json({"error": "variant and canonical required"}, 400)
                    base_ns = ns if ns not in _ALL else mind.namespace
                    mind.for_namespace(base_ns).graph.add_alias(variant, canonical)
                    return self._json({"ok": True, "variant": variant, "canonical": canonical})

                elif path == "/api/forget_about":
                    entity = str(body.get("entity", "")).strip()
                    if not entity:
                        return self._json({"error": "entity required"}, 400)
                    scope = _write_scope(body)
                    # GDPR erase must cover EVERY agent when the dashboard is on the
                    # aggregate (__all__) view — otherwise the call resolves to the
                    # never-persisted '__all__' namespace and silently deletes nothing
                    # while the UI reports success. Loop across all real namespaces.
                    if ns in _ALL:
                        deleted = sum(mind.for_namespace(nm).forget_about(entity, metadata_filter=scope or None, protect_internal=True)
                                      for nm in mind.store.namespaces())
                    else:
                        deleted = target.forget_about(entity, metadata_filter=scope or None, protect_internal=True)
                    self._json({"deleted": deleted, "entity": entity})
                elif path == "/api/observe_user":
                    if _audience:
                        # The profile of the user is one text for the company; what this person
                        # observes is a note signed by them, as "/api/add" already does.
                        created = target.remember(str(body.get("text", "")), layer=MemoryLayer.USER, extract=False,
                                                  metadata=_write_metadata(body))
                        mem = created[0] if created else None
                    else:
                        mem = target.observe_user(str(body.get("text", "")))
                    self._json({"ok": bool(mem), "id": mem.id if mem else None})
                elif path == "/api/observe_peer":
                    observer, observed, text = (str(body.get(k) or "").strip() for k in ("observer", "observed", "text"))
                    if not observer or not observed or not text or len(observer) > 120 or len(observed) > 120 or len(text) > 6000:
                        return self._json({"error": "observer, observed and text are required within size limits"}, 400)
                    mem = target.observe_peer(observer, observed, text, metadata=_write_metadata(body))
                    self._json({"ok": bool(mem), "id": mem.id if mem else None})
                elif path == "/api/ingest":
                    scope = _write_scope(body)
                    self._json(target.ingest_conversation(body.get("messages") or [], session=body.get("session"),
                                                          source=body.get("source"), channel=body.get("channel"),
                                                          metadata=_write_metadata(body) or None, derive=not bool(scope)))
                elif path == "/api/dream":
                    # run a sleep-time consolidation cycle for this namespace (inductive
                    # graph inference + distillation). Returns the dream report. Meant to
                    # be called on a schedule (cron) against the live service.
                    try:
                        dmind = target
                        # consolidation (the distill step) needs an LLM. If the serving
                        # mind is keyless (fast writes), give the DREAM an auto-detected
                        # LLM — a local model / gateway / CLI / hosted key — on the SAME
                        # store, so facts get distilled without the LLM on the write path.
                        if not getattr(target.llm, "available", False):
                            try:
                                from ..providers import auto_llm
                                _dl = auto_llm()
                                if _dl is not None and getattr(_dl, "available", False):
                                    dmind = target.with_llm(_dl)
                            except Exception:
                                pass
                        rep = dmind.dream(**(body.get("opts") or {}))
                        out = rep.asdict() if hasattr(rep, "asdict") else (
                            rep.__dict__ if hasattr(rep, "__dict__") else rep)
                        self._json({"ok": True, "report": out, "llm": getattr(dmind.llm, "name", "null")})
                    except _Http400 as e:
                        self._json({"error": str(e)}, 400)
                    except Exception as e:
                        self._memory_failure(e)
                elif path == "/api/reinforce":
                    # CAUSAL: calibra a confiança de uma aresta causal com a REALIDADE — o efeito
                    # previsto aconteceu (correct=true) → sobe; não aconteceu → desce. Auto-correção.
                    from ..causal import CausalModel
                    _cause = str(body.get("cause", "")).strip()
                    _effect = str(body.get("effect", "")).strip()
                    if not _cause or not _effect:
                        return self._json({"error": "cause e effect são obrigatórios"}, 400)
                    _correct = bool(body.get("correct", True))
                    updated = CausalModel(target.graph).reinforce(_cause, _effect, correct=_correct)
                    self._json({"ok": True, "updated": updated})
                elif path == "/api/calibrate":
                    # CAUSAL: calibração AUTOMÁTICA — pra cada aresta causal, se causa+efeito co-ocorrem
                    # na memória recente (confirmação da realidade), reforça leve. Sem humano no loop.
                    from ..causal import CausalModel
                    calibrated = CausalModel(target.graph).calibrate_from_memory()
                    self._json({"ok": True, "calibrated": len(calibrated), "edges": calibrated[:20]})
                elif path == "/api/integrations":
                    # LLM picker: choose which model serves the whole mind. Applies
                    # live (set_llm → extractor/graph/user) and persists across restart.
                    from ..providers import build_llm_by_id
                    pid = str(body.get("llm", "")).strip().lower()
                    st = _load_settings(mind.store)
                    if pid in ("", "none", "null", "keyless"):
                        mind.set_llm(None); st["llm"] = ""; _save_settings(mind.store, st)
                        return self._json({"ok": True, "llm": {"id": "null", "available": False}})
                    chosen = build_llm_by_id(pid)
                    if not chosen or not getattr(chosen, "available", False):
                        return self._json({"ok": False, "error": f"'{pid}' is not available on this machine"}, 400)
                    mind.set_llm(chosen); st["llm"] = pid; _save_settings(mind.store, st)
                    self._json({"ok": True, "llm": {"id": getattr(chosen, "name", pid),
                                                    "model": getattr(chosen, "model", None), "available": True}})
                elif path == "/api/dream/config":
                    # the Dreams page picks the cadence: how often it runs + how many
                    # turns it distills per cycle (+ auto on/off). Persisted; the
                    # scheduler reads this file.
                    st = _load_settings(mind.store)
                    d = dict(DREAM_DEFAULTS); d.update(st.get("dream") or {})
                    if body.get("interval_hours") is not None:
                        try: d["interval_hours"] = max(0.0, round(float(body["interval_hours"]), 3))
                        except Exception: pass
                    if body.get("batch") is not None:
                        try: d["batch"] = max(1, min(2000, int(body["batch"])))
                        except Exception: pass
                    if body.get("auto") is not None:
                        d["auto"] = bool(body["auto"])
                    st["dream"] = d; _save_settings(mind.store, st)
                    self._json({"ok": True, "dream": d})
                elif path == "/api/record":
                    title = str(body.get("title", "")).strip()
                    if not title:
                        return self._json({"error": "title required"}, 400)
                    scope = _write_scope(body)
                    rec = target.record_session(
                        title=title,
                        session_id=body.get("session_id") or body.get("session"),
                        participants=body.get("participants") or [],
                        status=str(body.get("status", "completed")),
                        metrics=body.get("metrics") or {},
                        links=body.get("links") or {},
                        tags=body.get("tags") or [],
                        summary=body.get("summary"),
                        store_contributions=bool(body.get("store_contributions", True)),
                        metadata=_write_metadata(body) or None,
                    )
                    md = rec.metadata or {}
                    self._json({"ok": True, "id": rec.id, "session": md.get("session")})
                elif path == "/api/import-bundle":
                    scope = _write_scope(body)
                    if not scope.get("ownerId") and (_multiuser() or self._company_gateway()):
                        return self._json({"error": "owner scope required for bundle import"}, 400)
                    try:
                        n = target.import_bundle(body.get("bundle") or {}, secret=body.get("secret"),
                                                 verify=bool(body.get("secret")), metadata_scope=scope, protect_internal=True)
                    except ValueError:
                        return self._json({"error": "bundle rejected: signature, reserved records or scope mismatch"}, 403)
                    self._json({"imported": n})
                elif path == "/api/sessions/rename":
                    sid = str(body.get("session_id", "")).strip()
                    new_name = str(body.get("name", "")).strip()
                    if not sid or not new_name:
                        return self._json({"error": "session_id and name required"}, 400)
                    # locked load→modify→save so a concurrent /api/sessions auto-capture
                    # can't overwrite this manual rename with a stale snapshot
                    with _SNAMES_LOCK:
                        snames = _load_session_names(mind.store)
                        snames[sid] = {"name": new_name[:80], "source": "manual", "auto": False}
                        _save_session_names(mind.store, snames)
                    self._json({"ok": True, "session_id": sid, "name": new_name[:80]})
                elif path == "/api/clear":
                    # danger-zone: clear memories by layer / age / full namespace reset
                    layer_str = body.get("layer")
                    older_than_days = body.get("older_than_days")
                    if "purge_all" in body and not isinstance(body["purge_all"], bool):
                        return self._json({"error": "purge_all must be a boolean"}, 400)
                    purge_all = body.get("purge_all") is True
                    scope = _write_scope(body)
                    if not scope.get("ownerId") and (_multiuser() or self._company_gateway()):
                        return self._json({"error": "owner scope required for clearing memories"}, 400)
                    tgt_ns = ns
                    # validate the layer up front (clean 400, not a 500 from MemoryLayer())
                    if layer_str and layer_str not in {l.value for l in MemoryLayer}:
                        return self._json({"error": f"invalid layer '{layer_str}'"}, 400)
                    from ..core import _mutable_in_scope
                    deleted = 0
                    cutoff_ts = None
                    if older_than_days is not None and not purge_all:
                        import time as _time
                        import math
                        try:
                            days = float(older_than_days)
                            if not math.isfinite(days) or days < 0:
                                raise ValueError()
                            cutoff_ts = _time.time() - days * 86400
                        except (ValueError, TypeError):
                            return self._json({"error": "older_than_days must be a number"}, 400)
                    if not purge_all and cutoff_ts is None and not layer_str:
                        return self._json({"error": "specify layer, older_than_days, or purge_all"}, 400)
                    layers = [MemoryLayer(layer_str)] if layer_str and not purge_all else None
                    for memory in mind.store.all(tgt_ns, layers, with_embeddings=False):
                        if not _mutable_in_scope(memory, scope, protect_internal=True):
                            continue
                        if cutoff_ts is not None:
                            try:
                                from datetime import datetime, timezone
                                created_at = datetime.fromisoformat(str(memory.created_at).replace("Z", "+00:00"))
                                if created_at.tzinfo is None:
                                    created_at = created_at.replace(tzinfo=timezone.utc)
                                created = created_at.timestamp()
                            except (ValueError, TypeError):
                                continue
                            if created >= cutoff_ts:
                                continue
                        deleted += int(mind.store.delete(tgt_ns, memory.id))
                    self._json({"ok": True, "deleted": deleted, "namespace": tgt_ns})
                elif path == "/api/demo/seed":
                    from .. import demo as _demo
                    n = _demo.seed(mind)
                    self._json({"ok": True, "seeded": n})
                elif path == "/api/demo/clear":
                    from .. import demo as _demo
                    scope = _write_scope(body)
                    from ..core import _mutable_in_scope
                    deleted = 0
                    for namespace in mind.store.namespaces():
                        for memory in mind.store.all(namespace, with_embeddings=False):
                            if (_mutable_in_scope(memory, scope, protect_internal=True) and
                                    ((memory.metadata or {}).get(_demo.DEMO_FLAG) or _demo.DEMO_FLAG in (memory.tags or []))):
                                deleted += int(mind.store.delete(namespace, memory.id))
                    self._json({"ok": True, "deleted": deleted})
                else:
                    self._json({"error": "not found"}, 404)
            except _Http400 as e:
                self._json({"error": str(e)}, 400)
            except IdInUse:
                # The same answer as for a key of theirs: it does not say whose the other row is.
                self._json({"ok": False, "code": "MEMORY_IDEMPOTENCY_CONFLICT",
                            "error": "idempotency key already used with different content"}, 409)
            except SharedDrawer:
                self._json(_audience_gate.SHARED, 403)
            except OutsideAudience:
                self._json(_audience_gate.FOREIGN, 403)
            except Exception as e:
                self._memory_failure(e)

        def do_GET(self):
            import time as _t
            self._t0 = _t.time()
            parsed = urlparse(self.path)
            path, qs = parsed.path, parse_qs(parsed.query)
            if self._audience_handler("GET", path):
                return
            if self._personal_handler("GET", path, {k: first(qs, k) for k in qs}):
                return
            try:
                ns = _namespace(first(qs, "namespace")) if first(qs, "namespace") else "__all__"
            except _Http400 as exc:
                return self._json({"error": str(exc)}, 400)
            is_all = ns in _ALL
            # any /api read that can return memory content requires auth on a
            # non-loopback caller (loopback trusted); namespace list is the only
            # anonymous /api endpoint
            is_public_get = path in _PUBLIC_GET and not (_multiuser() and path == "/api/namespaces")
            public_read_allowed = _PUBLIC_READ and not _multiuser()
            if (path.startswith("/api/") and not is_public_get
                    and not public_read_allowed and not self._authed()):
                return self._json({"error": "unauthorized"}, 401)
            # REGISTRO: exige Bearer PRÓPRIO, inclusive sob LOGICA_MIND_PUBLIC=1 e
            # inclusive de loopback. O modo demo abre todo GET /api do Mind, e ali
            # dentro moram finanças pessoais e diário — não entram nesse acordo.
            if path.startswith("/api/banco/"):
                return self._banco("GET", path, qs, {})
            try:
                if (_multiuser() and not self._company_gateway()
                        and path.startswith("/api/") and path not in _MULTIUSER_SAFE_GET):
                    return self._json({"error": "endpoint is not owner-scoped in multiuser mode"}, 403)
                if path in ("/", "/index.html"):
                    self._send(200, _dist_index().encode("utf-8"), "text/html; charset=utf-8")

                elif not path.startswith("/api/"):
                    # static asset from the built SPA (js/css/fonts/icons)
                    f = _safe_static(path)
                    if f:
                        import mimetypes
                        ext = os.path.splitext(f)[1].lower()
                        ctype = _MIME.get(ext) or mimetypes.guess_type(f)[0] or "application/octet-stream"
                        with open(f, "rb") as fh:
                            self._send(200, fh.read(), ctype)
                    else:
                        # SPA fallback: unknown non-API route → serve the app shell
                        self._send(200, _dist_index().encode("utf-8"), "text/html; charset=utf-8")

                elif path == "/api/namespaces":
                    # O gateway corporativo do Deck ja autenticou a pessoa e
                    # autorizou o modulo Mind. Ele representa a memoria
                    # institucional inteira do appliance, portanto precisa da
                    # mesma contagem integral usada por /api/stats. Sem esta
                    # excecao caimos no ramo owner-scoped abaixo, que materializa
                    # no maximo 10.000 linhas por namespace e transforma o total
                    # da navegacao numa soma truncada.
                    if not _multiuser() or self._company_gateway():
                        self._json({"namespaces": mind.list_namespaces()})
                    else:
                        scope = _read_scope(qs)
                        ff = getattr(mind.store, "filter_memories", None)
                        out = []
                        if callable(ff):
                            for item in mind.list_namespaces():
                                rows = ff(item["namespace"], None, None, None, None,
                                          10000, 0, False, scope)
                                if not rows:
                                    continue
                                stats = {layer.value: 0 for layer in MemoryLayer}
                                for mem in rows:
                                    stats[mem.layer.value] = stats.get(mem.layer.value, 0) + 1
                                out.append({"namespace": item["namespace"], "total": len(rows), "stats": stats})
                        self._json({"namespaces": out})

                elif path == "/api/stats":
                    if is_all:
                        agg = {l.value: 0 for l in MemoryLayer}
                        agg["total"] = 0
                        for item in mind.list_namespaces():
                            for k, v in item["stats"].items():
                                agg[k] += v
                            agg["total"] += item["total"]
                        self._json({"namespace": "__all__", "stats": agg})
                    else:
                        self._json({"namespace": ns, "stats": mind.for_namespace(ns).stats()})

                elif path == "/api/self-model":
                    # continuity substrate: the agent's evolving, versioned identity
                    from ..continuity import SelfModel
                    sm = SelfModel(mind.for_namespace(ns).store, ns)
                    if first(qs, "history"):
                        self._json({"namespace": ns, "versions": sm.versions()})
                    elif first(qs, "verify"):
                        ok, n, why = sm.verify_chain()
                        self._json({"namespace": ns, "ok": ok, "versions": n, "reason": why})
                    else:
                        self._json(sm.load())

                elif path == "/api/world-insights":
                    # continuity substrate: the shared cortex — what OTHER agents learned
                    from ..continuity import WorldInsights
                    w = WorldInsights(mind.store)
                    dept = first(qs, "dept") or None
                    limit = _int(qs, "limit", 5)
                    if first(qs, "format"):
                        self._json({"namespace": ns, "block": w.format_for_prompt(ns, dept, limit)})
                    else:
                        items = w.top_for(ns, dept, limit=limit)
                        self._json({"namespace": ns, "insights": [
                            {"agent": (m.metadata or {}).get("agent"), "text": m.content,
                             "confidence": (m.metadata or {}).get("confidence")} for m in items]})

                elif path == "/api/metacog":
                    # continuity substrate: does this agent know the domain? who does?
                    from ..continuity import Metacog
                    self._json(Metacog(mind.store).route(ns, first(qs, "domain") or ""))

                elif path == "/api/recall":
                    q = first(qs, "q")
                    limit = _int(qs, "limit", 12)
                    layers = layers_of(qs)
                    scope = _read_scope(qs)
                    session = first(qs, "session") or first(qs, "sessionId")
                    if session:
                        if len(session) > 300 or any(ord(ch) < 32 for ch in session):
                            raise _Http400("invalid session scope")
                        scope["session"] = session
                    if not q:
                        results = []
                    elif is_all:
                        results = mind.recall_across(q, layers=layers, limit=limit,
                                                     metadata_filter=scope or None)
                    else:
                        results = mind.for_namespace(ns).recall(q, layers=layers, limit=limit,
                                                                metadata_filter=scope or None)
                    self._json({"query": q, "results": [
                        {"score": round(r.score, 4), "components": r.components,
                         "memory": _strip(r.memory.to_dict())}
                        for r in results
                    ]})

                elif path == "/api/search":
                    # global Spotlight: memories (recall across all), entities
                    # (graph node names) and namespaces — for the ⌘K palette.
                    q = (first(qs, "q") or "").strip()
                    limit = max(1, min(50, _int(qs, "limit", 6)))
                    if not q:
                        self._json({"memories": [], "entities": [], "namespaces": [], "categories": []})
                    else:
                        ql = q.lower()
                        mems = _spotlight_memories(mind, q, limit, _read_scope(qs))
                        ents, seen = [], set()
                        for nm in mind.store.namespaces():
                            try:
                                for node in mind.for_namespace(nm).graph_nodes():
                                    name = node.get("name") or ""
                                    k = name.lower()
                                    if name and ql in k and k not in seen:
                                        seen.add(k)
                                        ents.append({"name": name, "namespace": nm,
                                                     "degree": node.get("degree", 0), "type": node.get("type", "")})
                            except Exception:
                                continue
                        ents.sort(key=lambda e: -e["degree"])
                        nss = [n for n in mind.store.namespaces() if ql in n.lower()]
                        # categories: distinct fact categories matching the query —
                        # aggregate in SQL (dimension_counts) instead of loading every
                        # memory in every namespace, so the ⌘K palette stays snappy.
                        catc = {}
                        dcf = getattr(mind.store, "dimension_counts", None)
                        if callable(dcf):
                            agg, _unc = dcf(None if is_all else ns)
                            for _dim, info in (agg or {}).items():
                                for c, n in (info.get("cats") or {}).items():
                                    if c and ql in c.lower():
                                        catc[c] = catc.get(c, 0) + n
                        else:
                            for nm in mind.store.namespaces():
                                for m in mind.store.all(nm, with_embeddings=False):
                                    c = (m.metadata or {}).get("category")
                                    if c and ql in c.lower():
                                        catc[c] = catc.get(c, 0) + 1
                        cats = sorted(catc.items(), key=lambda x: -x[1])[:limit]
                        self._json({
                            "memories": [{"score": round(r.score, 3), "memory": _strip(r.memory.to_dict())} for r in mems],
                            "entities": ents[:limit],
                            "namespaces": nss[:limit],
                            "categories": [{"name": c, "count": n} for c, n in cats],
                        })

                elif path == "/api/context":
                    # Smart context assembly: rank candidates for `q`, then fit the
                    # most relevant into a token budget and return BOTH — the ranked
                    # pool (with which ones made the cut) and the assembled block.
                    q = first(qs, "q") or ""
                    budget = _int(qs, "budget", 1200)
                    profile = first(qs, "profile") or "balanced"
                    scope = _read_scope(qs)
                    if is_all:
                        # context() is per-namespace; show the busiest one so the
                        # block is populated, and let the UI switch namespaces.
                        counts = {n["namespace"]: n.get("total", 0) for n in mind.list_namespaces()}
                        tgt = max(counts, key=counts.get) if counts else mind.namespace
                    else:
                        tgt = ns
                    sub = mind.for_namespace(tgt)
                    block = sub.context(
                        q, token_budget=budget, profile=profile,
                        metadata_filter=scope or None,
                    ) if q.strip() else ""
                    # the candidate pool is only for the dashboard's ranked-list UI;
                    # skip that second recall on the speed path (hook injection)
                    cands = sub.recall(
                        q, limit=20, metadata_filter=scope or None,
                    ) if (q.strip() and profile != "speed") else []
                    tokens = mind._approx_tokens(block) if block else 0
                    items = []
                    for r in cands:
                        c = r.memory.content or ""
                        items.append({
                            "score": round(r.score, 4),
                            "components": r.components,
                            "included": bool(block) and c[:60] in block,
                            "memory": _strip(r.memory.to_dict()),
                        })
                    self._json({"namespace": tgt, "query": q, "budget": budget,
                                "tokens": tokens, "block": block, "candidates": items})

                elif path == "/api/observations":
                    # structural patterns over the temporal graph (hubs +
                    # co-occurrences) — recurrences that no single fact holds.
                    limit = max(1, _int(qs, "limit", 12))
                    if is_all:
                        seen, merged = set(), []
                        for nm in mind.store.namespaces():
                            for o in mind.for_namespace(nm).observations(limit=limit):
                                key = (o["kind"], tuple(o["entities"]))
                                if key in seen:
                                    continue
                                seen.add(key)
                                merged.append({**o, "namespace": nm})
                        merged.sort(key=lambda x: x["count"], reverse=True)
                        self._json({"observations": merged[:limit]})
                    else:
                        obs = mind.for_namespace(ns).observations(limit=limit)
                        self._json({"observations": [{**o, "namespace": ns} for o in obs]})

                elif path == "/api/dimensions":
                    # the life-dimension profile: every categorized fact grouped by
                    # dimension and Maslow tier — powers the Profile view + filters.
                    from ..extract.taxonomy import DIMENSIONS, MASLOW
                    # aggregate in SQL (not the 5000-capped store.all()) so the WHOLE
                    # categorized corpus is counted — the grid was near-empty otherwise.
                    dcf = getattr(mind.store, "dimension_counts", None)
                    if callable(dcf):
                        agg, uncategorized = dcf(None if is_all else ns)
                    else:
                        names = mind.store.namespaces() if is_all else [ns]
                        agg, uncategorized = {}, 0
                        for nm in names:
                            for m in mind.store.all(nm, with_embeddings=False):
                                if _is_internal(m):
                                    continue
                                md = m.metadata or {}
                                dim = md.get("dimension")
                                if not dim:
                                    uncategorized += 1
                                    continue
                                e = agg.setdefault(dim, {"count": 0, "cats": {}})
                                e["count"] += 1
                                cat = md.get("category")
                                if cat:
                                    e["cats"][cat] = e["cats"].get(cat, 0) + 1
                    out = []
                    for d in DIMENSIONS:
                        info = agg.get(d["id"], {"count": 0, "cats": {}})
                        cats = sorted(info["cats"].items(), key=lambda x: -x[1])
                        out.append({"id": d["id"], "label": d["label"], "group": d["group"],
                                    "maslow": d["maslow"], "count": info["count"],
                                    "categories": [{"name": c, "count": n} for c, n in cats]})
                    self._json({"dimensions": out, "uncategorized": uncategorized, "maslow": MASLOW})

                elif path == "/api/integrations":
                    # the live stack (store + redundancy, embedder, llm, reranker)
                    # plus the catalog of what's available to enable — drives the
                    # Settings → Integrations panel.
                    from ..providers import detect
                    emb, st = mind.embedder, mind.store
                    if getattr(st, "name", "") == "multi":
                        store_info = {"id": "multi", "backends": [getattr(s, "name", "?") for s in getattr(st, "stores", [])]}
                    else:
                        store_info = {"id": getattr(st, "name", "store"), "backends": []}
                    dims = getattr(emb, "dim", None) or getattr(emb, "_dim", None) or getattr(emb, "dimension", None)
                    active = {
                        "store": store_info,
                        "embedder": {"id": getattr(emb, "name", "?"), "model": getattr(emb, "model", None), "dims": dims},
                        "llm": {"id": getattr(mind.llm, "name", "null"), "model": getattr(mind.llm, "model", None),
                                "available": bool(getattr(mind.llm, "available", False))},
                        "reranker": (getattr(mind.reranker, "name", None) if getattr(mind, "reranker", None) else None),
                    }
                    self._json({"active": active, "available": detect()})

                elif path == "/api/dream/config":
                    st = _load_settings(mind.store)
                    d = dict(DREAM_DEFAULTS); d.update(st.get("dream") or {})
                    self._json({"dream": d, "defaults": DREAM_DEFAULTS})

                elif path == '/api/dream/status':
                    from ..dreaming import _journal_path
                    journal = _journal_path(mind.store)
                    status = {'state': 'unknown'}
                    if journal:
                        try:
                            with open(journal.replace('_dream_journal.json', '_scheduler.json')) as f:
                                status = json.load(f)
                        except (OSError, ValueError):
                            pass
                    self._json({'scheduler': status})

                elif path == "/api/library":
                    from ..library import COLLECTIONS, present
                    collection = first(qs, 'collection', 'knowledge')
                    if collection not in (*COLLECTIONS, 'all'):
                        raise _Http400('invalid memory collection')
                    limit = max(1, min(100, _int(qs, 'limit', 20)))
                    offset = max(0, _int(qs, 'offset', 0))
                    query = first(qs, 'q') or ''
                    if len(query) > 300:
                        raise _Http400('library query is too long')
                    layer = first(qs, 'layer') or None
                    if layer and layer not in ('semantic', 'episodic', 'graph', 'user'):
                        raise _Http400('invalid memory layer')
                    counts, rows = mind.store.library(namespace=None if is_all else ns,
                        metadata_filter=_read_scope(qs), collection=collection, query=query,
                        dimension=first(qs, 'dimension'), category=first(qs, 'category'),
                        layer=layer, memory_id=first(qs, 'id'), limit=limit, offset=offset)
                    total = sum(counts.values()) if collection == 'all' else counts[collection]
                    self._json({'memories': [present(m) for m in rows], 'counts': counts,
                                'total': total, 'limit': limit, 'offset': offset,
                                'hasMore': offset + len(rows) < total})

                elif path == "/api/memories":
                    layers = layers_of(qs)
                    session = first(qs, "session")     # optional: scope to one session
                    dim = first(qs, "dimension")       # optional: a life-dimension filter
                    category = first(qs, "category")   # optional: an exact-category filter
                    scope = _read_scope(qs)
                    lim = int(first(qs, "limit", "200") or 200)
                    off = int(first(qs, "offset", "0") or 0)
                    pager = getattr(mind.store, "page", None)
                    # Fast path: no metadata filters → SQL LIMIT/OFFSET (newest first),
                    # materializing ~200 rows instead of every row in every namespace.
                    if callable(pager) and not (session or dim or category or scope):
                        mems = [m for m in pager(None if is_all else ns, layers, lim, off)
                                if not _is_internal(m)]
                        self._json({"memories": [_strip(m.to_dict()) for m in mems]})
                    else:
                        # metadata filter (dimension/category/session) pushed into SQL —
                        # NOT capped by the 5000 window, so clicking a dimension finds its
                        # older categorized memories instead of returning [].
                        ff = getattr(mind.store, "filter_memories", None)
                        if callable(ff):
                            mems = [m for m in ff(None if is_all else ns, layers, dim, category,
                                                  session, lim, off, False, scope or None)
                                    if not _is_internal(m)]
                        else:
                            names = mind.store.namespaces() if is_all else [ns]
                            mems = []
                            for name in names:
                                for m in mind.store.all(name, layers, with_embeddings=False):
                                    if _is_internal(m):
                                        continue
                                    md = m.metadata or {}
                                    if session and md.get("session") != session:
                                        continue
                                    if dim and md.get("dimension") != dim:
                                        continue
                                    if category and md.get("category") != category:
                                        continue
                                    if any(md.get(key) != value for key, value in scope.items()):
                                        continue
                                    mems.append(m)
                            mems.sort(key=lambda m: m.created_at or "", reverse=True)
                            mems = mems[off:off + lim]
                        self._json({"memories": [_strip(m.to_dict()) for m in mems]})

                elif path == "/api/sessions":
                    # distinct sessions with counts + time span + names, aggregated IN SQL
                    # (indexed GROUP BY) — NEVER materialize the whole store in Python, which
                    # is what stalled the process and tripped the health-probe restart loop.
                    # Optional ?limit=&offset= paginate; default (no limit) returns all.
                    try:
                        _lim = int(first(qs, "limit")) if first(qs, "limit") else None
                    except (TypeError, ValueError):
                        _lim = None
                    try:
                        _off = int(first(qs, "offset") or 0)
                    except (TypeError, ValueError):
                        _off = 0
                    stats = mind.store.session_stats(None if is_all else ns, _lim, _off)
                    # names come straight from the persisted file (instant); the Claude-title
                    # refresh runs in the BACKGROUND so the list never blocks on a cold scan.
                    # The file of names has no owner nor project: a person reads the rows' own title.
                    session_names = {} if _audience else _load_session_names(mind.store)
                    if not _audience:
                        _kick_claude_capture(mind.store, {e["id"] for e in stats})
                    out = []
                    for e in stats:
                        sid = e["id"]
                        rec = e.get("record")
                        stored = session_names.get(sid, {})
                        if stored.get("name"):
                            name = stored["name"]
                        elif rec and rec.get("title"):
                            name = rec["title"]              # record title wins as the name
                        else:
                            name = e.get("first_content") or sid[:16]
                        out.append({"id": sid, "namespace": e["namespace"], "count": e["count"],
                                    "first": e["first"], "last": e["last"], "source": e.get("source"),
                                    "record": rec, "name": name})
                    self._json({"sessions": out})

                elif path == "/api/session":
                    # the full structured record for one session id + its contributions
                    sid = first(qs, "id")
                    tgt = ns if not is_all else mind.namespace
                    rec = None
                    for nm in _names(ns, is_all):
                        rec = mind.for_namespace(nm).session_record(sid)
                        if rec:
                            tgt = nm
                            break
                    self._json({"namespace": tgt, "id": sid, "record": rec})

                elif path == "/api/export":
                    # full dump of a namespace (or all) — for the download button
                    names = mind.store.namespaces() if is_all else [ns]
                    mems = []
                    for name in names:
                        mems.extend(mind.store.all(name, with_embeddings=False))
                    mems.sort(key=lambda m: m.created_at or "")
                    self._json({"namespace": "__all__" if is_all else ns,
                                "count": len(mems), "memories": [m.to_dict() for m in mems]})

                elif path == "/api/graph":
                    # O owner corporativo é obrigatório em multiusuário. O grafo é
                    # compartilhado pela empresa; actor/session servem à auditoria,
                    # não criam grafos paralelos para cada pessoa.
                    _read_scope(qs)
                    # graph_viz does not yet enforce owner/project filtering in edges,
                    # facets, aliases or its cache. Never expose it as a scoped read.
                    if _multiuser() and not self._company_gateway():
                        return self._json({"error": "grafo indisponível para acesso com escopo de usuário ou projeto"}, 403)
                    hist = first(qs, "history", "1") == "1"
                    at = first(qs, "at") or None     # point-in-time view
                    lyr = first(qs, "layers")        # csv: relation,co_mention,semantic
                    layers = [s for s in lyr.split(",") if s] if lyr else None
                    foc = first(qs, "focus") or None
                    dep = int(first(qs, "depth", "1") or 1)
                    # cap the rendered graph to the most-central nodes (0 = no cap).
                    # The client uses a d3-force layout with an LOD renderer (batched
                    # edges + viewport-culled labels + idle-suspend), so a few thousand
                    # nodes stay smooth on the 2D canvas. Default high enough to show the
                    # whole graph; ?limit= overrides. Truly huge graphs want WebGL.
                    lim = int(first(qs, "limit", "4000") or 4000)
                    # orphans=1 (default for the UI) RETURNS link-less / cap-stranded
                    # nodes so the client's "Órfãos" toggle can show/hide them with no
                    # refetch. Other callers (MCP) default to a clean connected graph.
                    orph = first(qs, "orphans", "1") == "1"
                    self._json(mind.graph_viz(namespace=None if is_all else ns,
                                              include_history=hist, at=at,
                                              layers=layers, focus=foc, depth=dep, limit=lim,
                                              orphans=orph, summary=first(qs, "summary") == "1"))

                elif path == "/api/predict":
                    # MODELO CAUSAL: o salto "lembra fatos" → "prevê e age". Lê as arestas causais do
                    # grafo temporal (predicados 'causa'/'leva_a'/'previne'/...) e responde:
                    #   ?entity=X            → predict (o que X causa) + causes (o que causou X) + chain (2ª ordem)
                    #   (sem entity)         → summary (quantas arestas causais existem)
                    # Read-only, aditivo, reusa o TemporalGraph (anti-redundância).
                    from ..causal import CausalModel
                    _read_scope(qs)  # multiuser: owner explícito é obrigatório também neste read
                    # CausalModel reads the same unscoped graph as graph_viz.
                    if _multiuser() and not self._company_gateway():
                        return self._json({"error": "previsões indisponíveis para acesso com escopo de usuário ou projeto"}, 403)
                    cm = CausalModel(mind.for_namespace(ns).graph)
                    _ent = (first(qs, "entity") or first(qs, "cause") or "").strip()
                    _at = first(qs, "at") or None
                    _depth = int(first(qs, "depth", "2") or 2)
                    if not _ent:
                        # sem entidade → panorama: quantas relações causais + os RISCOS previstos
                        # (caminhos de alta confiança que levam a mal — o 'prevê e age').
                        self._json({"namespace": ns, "summary": cm.summary(at=_at), "risks": cm.risks(at=_at)})
                    else:
                        self._json({
                            "namespace": ns, "entity": _ent,
                            "predict": cm.predict(_ent, at=_at),
                            "causes": cm.causes(_ent, at=_at),
                            "chain": cm.chain(_ent, depth=_depth, at=_at),
                            "summary": cm.summary(at=_at),
                        })

                elif path == "/api/timerange":
                    # true min/max created_at via a cheap data-layer MIN/MAX (no row
                    # materialization, not bounded by the candidate window). Use the
                    # lightweight namespaces() list, not list_namespaces() (which does
                    # per-layer counts) — for the scrubber.
                    names = mind.store.namespaces() if is_all else [ns]
                    lo, hi = None, None
                    for name in names:
                        a, b = mind.store.timerange(name)
                        if a and (lo is None or a < lo):
                            lo = a
                        if b and (hi is None or b > hi):
                            hi = b
                    self._json({"min": lo, "max": hi})

                elif path == "/api/communities":
                    # Aggregate every authorized namespace, never silently pick the first agent.
                    # Typed relations let clients localize system predicates without rewriting facts.
                    communities = []
                    for nm in _names(ns, is_all):
                        for c in mind.for_namespace(nm).graph_communities(include_history=False):
                            communities.append({
                                "namespace": nm, "nodes": c["nodes"], "size": len(c["nodes"]),
                                "facts": [e.label() for e in c["edges"][:12]],
                                "relations": [{"subject": e.subject, "predicate": e.predicate, "object": e.object}
                                              for e in c["edges"][:12]],
                            })
                    communities.sort(key=lambda c: (-c["size"], c["namespace"], tuple(c["nodes"])))
                    self._json({"namespace": "__all__" if is_all else ns, "communities": communities})

                elif path == "/api/entity":
                    name = first(qs, "name")
                    depth = _int(qs, "depth", 2)
                    tgt = ns if not is_all else mind.namespace
                    g = mind.for_namespace(tgt).graph
                    bfs = g.bfs(name, depth=depth) if name else {"nodes": [], "edges": [], "levels": {}}
                    self._json({
                        "center": name,
                        "nodes": [{"id": n, "level": bfs["levels"].get(n.lower(), 0)} for n in bfs["nodes"]],
                        "links": [{"source": e.subject, "target": e.object, "label": e.predicate,
                                   "confidence": e.confidence, "valid": e.is_valid} for e in bfs["edges"]],
                    })

                elif path == "/api/reflect":
                    tgt = ns if not is_all else "__all__"
                    self._json(_reflection(mind.for_namespace(tgt), _read_scope(qs)))

                elif path == "/api/user":
                    target = _user_ns(ns, is_all)
                    self._json({"namespace": target, "profile": mind.for_namespace(target).user_profile()})

                elif path == "/api/ask_user":
                    # dialectic query is about ONE user; in __all__ mode resolve to the
                    # SAME namespace the profile is shown from (the richest one)
                    tgt = _user_ns(ns, is_all)
                    q = first(qs, "q")
                    if not q:
                        return self._json({"error": "q required"}, 400)
                    answer = mind.for_namespace(tgt).ask_about_user(q)
                    self._json({"namespace": tgt, "question": q, "answer": answer})

                elif path == "/api/calendar":
                    # per-day memory counts (+ per layer) for the Obsidian-style heatmap.
                    # Fast path: one GROUP BY via store.day_counts() (no row materialization).
                    # GRAPH excluded — its created_at is the extraction time, not a real
                    # event, so it'd pile onto a single day and swamp the heatmap.
                    dc = getattr(mind.store, "day_counts", None)
                    if callable(dc):
                        days = dc(None if is_all else ns, exclude_layers=["graph"])
                    else:
                        names = mind.store.namespaces() if is_all else [ns]
                        days = {}
                        for name in names:
                            for m in mind.store.all(name, with_embeddings=False):
                                if _is_internal(m) or m.layer == MemoryLayer.GRAPH:
                                    continue
                                d = (m.created_at or "")[:10]
                                if not d:
                                    continue
                                e = days.setdefault(d, {"total": 0, "episodic": 0,
                                                        "semantic": 0, "graph": 0, "user": 0})
                                e["total"] += 1
                                e[m.layer.value] = e.get(m.layer.value, 0) + 1
                    self._json({"days": days})

                elif path == "/api/day":
                    date = first(qs, "date")            # YYYY-MM-DD
                    layers = layers_of(qs)
                    # use store.day() — the date filter runs in SQL (substr(created_at)),
                    # so it is NOT capped by the 5000 _candidates window (the old all()
                    # path only saw the newest 5000 rows → old days showed empty).
                    mems = [m for m in mind.store.day(None if is_all else ns, date, layers,
                                                      with_embeddings=False)
                            if not _is_internal(m)]
                    self._json({"date": date, "memories": [_strip(m.to_dict()) for m in mems]})

                elif path == "/api/node":
                    # entity detail (Obsidian-style): `connected` = counterparty
                    # entity chips pulled from the GRAPH edges that mention this name;
                    # `memories` = EVERY memory (episodic/semantic/user/graph) that
                    # mentions it, all openable. Both aggregate across namespaces in
                    # __all__ (so a cross-agent entity shared across agents shows all its edges).
                    # Graph edges intentionally appear in BOTH sections — as a chip in
                    # `connected` and as an openable note in `memories`.
                    name = first(qs, "name")
                    etoks = _tokset(name or "")
                    nlow = (name or "").lower()
                    scan = mind.store.namespaces() if is_all else [ns]
                    # &unlinked=1: the dashboard fetches the EXPENSIVE unlinked-mentions
                    # section LAZILY, after the detail panel already opened — so a click is
                    # instant and this multi-second graph scan never blocks it.
                    if first(qs, "unlinked"):
                        base = ns if not is_all else mind.namespace
                        self._json({"unlinked": mind.for_namespace(base).entity_unlinked(name, namespaces=scan)})
                    else:
                        # preview=1 (hover): just the entity's most-recent mentioning memories.
                        preview = bool(first(qs, "preview"))
                        cand_cap = 120 if preview else 400      # bound deserialization for busy entities
                        mems, connected, etype = [], {}, ""
                        for nm in scan:
                            # fast SQL LIKE pre-filter (candidates), not a whole-namespace scan
                            for m in mind.store.mentions(nm, name, limit=cand_cap, with_embeddings=False):
                                if _is_internal(m):
                                    continue
                                md = m.metadata or {}
                                mentions = ((etoks and etoks <= _tokset(m.content))
                                            or str(md.get("subject", "")).lower() == nlow
                                            or str(md.get("object", "")).lower() == nlow
                                            or str(md.get("observed", "")).lower() == nlow)
                                if not mentions:
                                    continue
                                mems.append(m)   # graph edges + notes, all openable
                                if not preview and m.layer == MemoryLayer.GRAPH and md.get("subject"):
                                    s, o = str(md.get("subject")), str(md.get("object"))
                                    other = o if s.lower() == nlow else s
                                    if other and other.lower() != nlow:
                                        connected.setdefault(other.lower(), other)
                                    # the entity's own type, straight off the edge — avoids the
                                    # multi-second entity() graph build just to label one node
                                    if not etype:
                                        if s.lower() == nlow and md.get("subject_type"): etype = md.get("subject_type")
                                        elif o.lower() == nlow and md.get("object_type"): etype = md.get("object_type")
                        mems.sort(key=lambda m: m.created_at or "", reverse=True)
                        if preview:
                            self._json({"name": name, "type": "", "aliases": [], "connected": [],
                                        "unlinked": [], "memories": [_strip(m.to_dict()) for m in mems[:6]]})
                        else:
                            # unlinked is fetched lazily via &unlinked=1; aliases dropped from the
                            # hot path (entity() was a multi-second graph build for one label)
                            self._json({"name": name, "type": etype, "aliases": [],
                                        "connected": list(connected.values()),
                                        "unlinked": [],
                                        "memories": [_strip(m.to_dict()) for m in mems[:60]]})

                elif path == "/api/contradictions":
                    # aggregate across namespaces in __all__ mode (parity with
                    # /api/diff and /api/peers, which the same Changes view renders)
                    names = mind.store.namespaces() if is_all else [ns]
                    items = []
                    for nm in names:
                        for c in mind.for_namespace(nm).contradictions():
                            c["namespace"] = nm
                            items.append(c)
                    self._json({"namespace": "__all__" if is_all else ns, "contradictions": items})

                elif path == "/api/diff":
                    since = first(qs, "since") or "1970-01-01T00:00:00Z"
                    until = first(qs, "until") or None
                    names = mind.store.namespaces() if is_all else [ns]
                    items = []
                    for nm in names:
                        for d in mind.for_namespace(nm).diff(since, until=until):
                            d["namespace"] = nm
                            items.append(d)
                    items.sort(key=lambda d: d.get("created_at", ""), reverse=True)
                    self._json({"since": since, "until": until, "diff": items[:300]})

                elif path == "/api/peers":
                    pairs = mind.store.peer_pairs(None if is_all else ns)
                    self._json({"peers": sorted(pairs, key=lambda p: (-p["count"], p["namespace"], p["observer"], p["observed"]))})

                elif path == "/api/peer_card":
                    tgt = ns if not is_all else mind.namespace
                    obr, obd = first(qs, "observer"), first(qs, "observed")
                    self._json({"observer": obr, "observed": obd,
                                "card": mind.for_namespace(tgt).peer_card(obr, obd)})

                # ---- moats ----
                elif path == "/api/provenance":      # why do I believe this?
                    tgt = ns if not is_all else mind.namespace
                    self._json(mind.for_namespace(tgt).provenance(first(qs, "id")))

                elif path == "/api/connected":        # backlinks for a memory id, OR neighbours for an entity
                    tgt = ns if not is_all else mind.namespace
                    ent = first(qs, "entity")
                    if ent:                            # entity name → its graph neighbours
                        self._json({"entity": ent, "connected": mind.for_namespace(tgt).graph.neighbors(ent)})
                    else:                              # memory id → derived backlinks
                        self._json(mind.for_namespace(tgt).connections(first(qs, "id")))

                elif path == "/api/path":             # "how is A related to B?"
                    frm, to = first(qs, "from"), first(qs, "to")
                    if not frm or not to:
                        return self._json({"error": "from & to required"}, 400)
                    nss = mind.store.namespaces() if is_all else [ns]
                    base = nss[0] if nss else mind.namespace
                    self._json(mind.for_namespace(base).how_related(frm, to, namespaces=nss))

                elif path == "/api/bridges":          # load-bearing connectors
                    nss = mind.store.namespaces() if is_all else [ns]
                    base = nss[0] if nss else mind.namespace
                    self._json({"bridges": mind.for_namespace(base).bridges(namespaces=nss)})

                elif path == "/api/suggested":        # predict the missing edge
                    nss = mind.store.namespaces() if is_all else [ns]
                    base = nss[0] if nss else mind.namespace
                    self._json({"suggested": mind.for_namespace(base).suggested_links(namespaces=nss)})

                elif path == "/api/stale":           # epistemic self-doubt
                    min_age = _float(qs, "min_age_days", 30)
                    items = []
                    for nm in _names(ns, is_all):
                        for s in mind.for_namespace(nm).stale_beliefs(min_age_days=min_age):
                            s["namespace"] = nm
                            items.append(s)
                    items.sort(key=lambda x: x.get("confidence", 0))
                    self._json({"namespace": "__all__" if is_all else ns, "stale": items})

                elif path == "/api/gap":             # what `other` knows that ns doesn't
                    tgt = ns if not is_all else mind.namespace
                    other = first(qs, "other")
                    self._json({"namespace": tgt, "other": other,
                                "gap": mind.for_namespace(tgt).knowledge_gap(other) if other else []})

                elif path == "/api/bundle":          # portable signed memory bundle
                    tgt = ns if not is_all else mind.namespace
                    self._json(mind.for_namespace(tgt).export_bundle(secret=first(qs, "secret") or None))

                # ---- new moats ----
                elif path == "/api/dreams":
                    from ..dreaming import load_dreams, dream_summary
                    tgt_ns = ns if not is_all else None
                    self._json({"dreams": load_dreams(mind.store, tgt_ns, limit=_int(qs, "limit", 50)),
                                "summary": dream_summary(mind.store, tgt_ns)})

                elif path == "/api/contested":
                    thresh = _float(qs, "threshold", 0.65)
                    items = []
                    for nm in _names(ns, is_all):
                        for c in mind.for_namespace(nm).contested_beliefs(thresh):
                            c["namespace"] = nm
                            items.append(c)
                    items.sort(key=lambda x: x.get("surprise_score", 0), reverse=True)
                    self._json({"namespace": "__all__" if is_all else ns, "contested": items})

                elif path == "/api/surprises":
                    since = first(qs, "since") or None
                    items = []
                    for nm in _names(ns, is_all):
                        for s in mind.for_namespace(nm).surprise_events(since):
                            s["namespace"] = nm
                            items.append(s)
                    items.sort(key=lambda x: x.get("surprise_score", 0), reverse=True)
                    self._json({"namespace": "__all__" if is_all else ns, "surprises": items})

                elif path == "/api/forget_curve":
                    halflife = _float(qs, "halflife", 30)
                    items = []
                    for nm in _names(ns, is_all):
                        for e in mind.for_namespace(nm).forget_curve(halflife):
                            e["namespace"] = nm
                            items.append(e)
                    items.sort(key=lambda x: x.get("projected_strength_7d", 0))
                    self._json({"namespace": "__all__" if is_all else ns, "curve": items})

                elif path == "/api/sessions/claude-import":
                    # explicit refresh: force a fresh scan (ttl=0), scoped to the sessions
                    # that actually exist in this store (naming invisible sessions is bloat)
                    known = set()
                    for nm in (mind.store.namespaces() if is_all else [ns]):
                        for m in mind.store.all(nm, with_embeddings=False):
                            s = (m.metadata or {}).get("session")
                            if s:
                                known.add(s)
                    with _SNAMES_LOCK:
                        session_names = _load_session_names(mind.store)
                        added = _try_import_claude_sessions(session_names, known, ttl=0)
                        if added:
                            _save_session_names(mind.store, session_names)
                    self._json({"imported": added})

                # ---- workspace / Project DNA (codebase understanding) ----
                elif path == "/api/scan":
                    from .. import devtools
                    self._json(devtools.scan(first(qs, "path") or None))

                elif path == "/api/demo":
                    # whether the fictional demo dataset is currently loaded
                    from .. import demo as _demo
                    demo_count = _demo.count(mind)
                    self._json({"present": demo_count > 0, "count": demo_count})

                # ---- observability ----
                elif path == "/api/health":
                    # LIVENESS O(1): NÃO chamar namespaces() — é @_locked no _conn de ESCRITA e trava
                    # atrás do dream (all()/add()); aí o probe do client estoura → healthy()=false →
                    # o LogicaOS pula o LM e cai no vault. Contagem foi pra /api/namespaces. (fix Camada 0)
                    try:
                        private_supported = bool(token) and bool(personal_primary(raw_mind.store))
                    except ValueError:
                        private_supported = False
                    _h = {"ok": True, "store": getattr(mind.store, "name", "?"),
                          "memoryScopes": ["shared"] + (["personal"] if private_supported else [])}
                    if private_supported:   # the same canonical store that can apply the audience rule
                        _h["audience"] = _audience_gate.VERSION
                    # Também prova o backend efetivo sem consultar o banco. Em
                    # appliance novo, uma dependência Postgres ausente fazia o
                    # launcher cair para SQLite e ainda devolver health 200; o
                    # instalador não tinha como distinguir memória oficial de
                    # um fallback silencioso.
                    if _h["store"] == "multi":
                        _h["backends"] = [getattr(s, "name", "?") for s in getattr(mind.store, "stores", [])]
                    else:
                        _h["backends"] = [_h["store"]]
                    _lr = getattr(mind.store, "_last_read_at", None)
                    if _lr is not None:
                        import time as _t
                        _h["read_age_s"] = round(_t.monotonic() - _lr, 1)
                    self._json(_h)

                elif path == "/api/analytics":
                    # everything the Analytics view needs, in one call (all real data)
                    import datetime as _dt
                    names = mind.store.namespaces() if is_all else [ns]
                    by_layer = {l.value: 0 for l in MemoryLayer}
                    by_source, by_day, sessions, ns_rows = {}, {}, set(), {}
                    entities_total = relations_total = contradictions_total = 0
                    _bc = getattr(mind.store, "bucket_counts", None)
                    _gcounts = _bc() if callable(_bc) else {}
                    for nm in names:
                        ent = facts = rel = 0
                        last = None
                        day_spark = {}
                        total_ns = 0
                        for m in mind.store.all(nm, with_embeddings=False):
                            if _is_internal(m):
                                continue
                            total_ns += 1
                            md = m.metadata or {}
                            lv = m.layer.value
                            by_layer[lv] = by_layer.get(lv, 0) + 1
                            src = md.get("source")
                            if src:
                                by_source[src] = by_source.get(src, 0) + 1
                            d = (m.created_at or "")[:10]
                            if d:
                                by_day[d] = by_day.get(d, 0) + 1
                                day_spark[d] = day_spark.get(d, 0) + 1
                            if md.get("session"):
                                sessions.add((nm, md["session"]))
                            c = m.created_at or ""
                            if c and (last is None or c > last):
                                last = c
                            if m.layer == MemoryLayer.GRAPH and md.get("subject"):
                                rel += 1
                            elif lv in ("semantic", "user"):
                                facts += 1
                        # entities + contradictions via the graph — only for namespaces
                        # that actually HAVE a graph (skip the empty ones; most are).
                        if _gcounts.get(nm, {}).get("graph", 0) > 0:
                            try:
                                sub = mind.for_namespace(nm)
                                ent = len(sub.graph_nodes())
                                relations_total += rel
                                entities_total += ent
                                contradictions_total += len(sub.contradictions())
                            except Exception:
                                pass
                        # last-7-day sparkline for the Context-Lake-style row
                        spark = []
                        base = _dt.datetime.now(_dt.timezone.utc)
                        for i in range(13, -1, -1):
                            dd = (base - _dt.timedelta(days=i)).strftime("%Y-%m-%d")
                            spark.append(day_spark.get(dd, 0))
                        ns_rows[nm] = {"namespace": nm, "total": total_ns, "entities": ent,
                                       "facts": facts, "relations": rel, "last": last, "spark": spark}
                    # timeseries over the requested window (range<=0 → all-time
                    # from the earliest recorded day), gaps filled with 0
                    range_days = _int(qs, "range", 30)
                    base = _dt.datetime.now(_dt.timezone.utc)
                    if range_days and range_days > 0:
                        span = range_days
                    elif by_day:
                        try:
                            ed = _dt.datetime.strptime(min(by_day), "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc)
                            span = (base - ed).days + 1
                        except Exception:
                            span = 30
                    else:
                        span = 30
                    span = max(1, min(span, 366))
                    series = []
                    for i in range(span - 1, -1, -1):
                        dd = (base - _dt.timedelta(days=i)).strftime("%Y-%m-%d")
                        series.append({"date": dd, "count": by_day.get(dd, 0)})
                    reqs = _OPS["requests"]
                    self._json({
                        "totals": {
                            "memories": sum(by_layer.values()),
                            **by_layer,
                            "namespaces": len(names),
                            "entities": entities_total,
                            "relations": relations_total,
                            "sessions": len(sessions),
                            "contradictions": contradictions_total,
                        },
                        "timeseries": series,
                        "by_source": sorted(({"source": k, "count": v} for k, v in by_source.items()),
                                            key=lambda x: x["count"], reverse=True),
                        "by_namespace": sorted(ns_rows.values(), key=lambda x: x["total"], reverse=True),
                        "ops": {
                            "requests": reqs,
                            "avg_latency_ms": round(_OPS["total_ms"] / reqs, 1) if reqs else 0,
                            "error_rate": round(_OPS["errors"] / reqs * 100, 2) if reqs else 0,
                        },
                    })

                elif path == "/api/metrics":
                    agg = {l.value: 0 for l in MemoryLayer}
                    agg["total"] = 0
                    nss = mind.list_namespaces()
                    for item in nss:
                        for k, v in item["stats"].items():
                            agg[k] += v
                        agg["total"] += item["total"]
                    self._json({"namespaces": len(nss), "memories": agg["total"], "by_layer": agg})

                else:
                    self._json({"error": "not found"}, 404)
            except _Http400 as e:
                self._json({"error": str(e)}, 400)
            except Exception as e:
                self._memory_failure(e)

    return Handler


_scoped_handler_factory = make_handler


def serve(mind, host: str = "127.0.0.1", port: int = 8420, open_browser: bool = True,
          allow_writes=None):
    global _ponte_thread
    is_local = host in ("127.0.0.1", "::1", "localhost")
    token = os.environ.get("LOGICA_MIND_TOKEN")
    if allow_writes is None:
        # per-request auth is what actually restricts writers: loopback callers are
        # trusted, anyone else needs the bearer token (_authed). So write endpoints
        # stay on by default — a 0.0.0.0 bind without a token still only accepts
        # writes from the machine itself (remote callers get 401), instead of the
        # old bind-level gate 403ing the local memory pipeline too.
        allow_writes = True
    if not is_local and not token:
        # remote calls (reads and writes) are auth-gated per request; loopback
        # callers keep working either way
        print("⚠️  non-loopback host without LOGICA_MIND_TOKEN — remote /api calls "
              "will return 401 (loopback callers keep working). Set LOGICA_MIND_TOKEN "
              "to use the dashboard remotely.")
    httpd = _BoundedHTTPServer((host, port), make_handler(mind, allow_writes=allow_writes, token=token))
    # A ponte é assíncrona e fail-soft: indexa o conteúdo do Life sem colocar
    # embedding/LLM no caminho de nenhuma requisição do editor. Antes ela existia,
    # mas nunca era iniciada por servidor algum.
    if _banco is not None and _ponte is not None and _ponte_thread is None:
        try:
            _ponte_thread = _ponte.iniciar_daemon(mind, _banco.pool())
        except Exception as e:
            print(f"[ponte] não iniciou; o Mind segue disponível: {e}", file=sys.stderr)
    url = f"http://{host}:{port}"
    n = len(mind.store.namespaces())
    print(f"🧠 Logica Mind dashboard → {url}  ({n} namespace{'s' if n != 1 else ''})")
    print("   Ctrl+C to stop.")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 dashboard stopped")
    finally:
        httpd.server_close()
